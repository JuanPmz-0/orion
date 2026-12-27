"""
planner/goal_planner.py — Órion Goal Decomposition & Planning Engine

Converts high-level human intent into concrete, ordered, executable plans.

Architecture:
  Intent → Goal Tree → Execution Steps → Dependency Graph → Ordered Plan

Design principles:
- Plans are data structures, not code — fully serializable/auditable
- Every step declares: action, inputs, expected_output, fallback, risk_level
- Dependency-aware ordering (topological sort)
- Adaptive re-planning on partial failure
- Never assumes context — always queries memory for prior outcomes
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from config.settings import OrionSettings
from utils.logger import get_logger

logger = get_logger("orion.planner")


class RiskLevel(str, Enum):
    SAFE = "safe"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    WAITING = "waiting"


@dataclass
class PlanStep:
    """
    Atomic unit of a plan. Fully self-describing — the executor
    needs no external context to run a step.
    """

    id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str = ""
    description: str = ""
    tool: str = ""
    inputs: dict[str, Any] = field(default_factory=dict)
    expected_output: str = ""
    depends_on: list[str] = field(default_factory=list)
    risk_level: RiskLevel = RiskLevel.SAFE
    requires_confirmation: bool = False
    fallback: Optional[str] = None
    timeout_seconds: int = 30
    retry_count: int = 2
    status: StepStatus = StepStatus.PENDING
    result: Optional[Any] = None
    error: Optional[str] = None
    output_binding: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "tool": self.tool,
            "inputs": self.inputs,
            "risk_level": self.risk_level.value,
            "depends_on": self.depends_on,
            "status": self.status.value,
        }


@dataclass
class ExecutionPlan:
    """
    A complete, ordered execution plan for a user goal.
    Contains the full goal tree, ordered steps, and metadata
    for auditing and re-planning.
    """

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    goal: str = ""
    intent_type: str = "task"
    steps: list[PlanStep] = field(default_factory=list)
    max_risk: RiskLevel = RiskLevel.SAFE
    estimated_duration_seconds: float = 0.0
    requires_internet: bool = False
    requires_filesystem: bool = False
    requires_ui_control: bool = False
    created_at: str = ""
    context: dict = field(default_factory=dict)

    @property
    def step_count(self) -> int:
        return len(self.steps)

    @property
    def ordered_steps(self) -> list[PlanStep]:
        """Topologically sorted steps respecting dependencies."""
        return _topological_sort(self.steps)

    def get_step(self, step_id: str) -> Optional[PlanStep]:
        return next((s for s in self.steps if s.id == step_id), None)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "goal": self.goal,
            "step_count": self.step_count,
            "max_risk": self.max_risk.value,
            "steps": [s.to_dict() for s in self.ordered_steps],
        }


def _safe_risk(value) -> "RiskLevel":
    """Valor de risco vindo do LLM; desconhecido vira HIGH (conservador), não exceção."""
    try:
        return RiskLevel(str(value).lower())
    except ValueError:
        return RiskLevel.HIGH


def _topological_sort(steps: list[PlanStep]) -> list[PlanStep]:
    """
    Kahn's algorithm for dependency-ordered execution.
    Raises ValueError on circular dependencies.
    """
    step_map = {s.id: s for s in steps}
    in_degree = {s.id: 0 for s in steps}
    for step in steps:
        for dep in set(step.depends_on):
            if dep in in_degree:
                in_degree[step.id] += 1

    queue = [s for s in steps if in_degree[s.id] == 0]
    result = []

    while queue:
        step = queue.pop(0)
        result.append(step)
        for candidate in steps:
            if step.id in candidate.depends_on:
                in_degree[candidate.id] -= 1
                if in_degree[candidate.id] == 0:
                    queue.append(candidate)

    if len(result) != len(steps):
        raise ValueError("Circular dependency detected in execution plan")

    return result


class PlanningStrategy(str, Enum):
    """
    Different strategies for building plans depending on intent type.
    """

    DIRECT = "direct"
    SEQUENTIAL = "sequential"
    PARALLEL = "parallel"
    ADAPTIVE = "adaptive"
    RESEARCH = "research"


class GoalPlanner:
    """
    The Goal Planner transforms interpreted intent into structured plans.

    Pipeline:
    1. Intent classification → choose planning strategy
    2. Goal decomposition via LLM (structured JSON output)
    3. Tool resolution → map abstract actions to concrete tools
    4. Risk assessment → assign risk_level to each step
    5. Dependency resolution → topological sort
    6. Plan validation → catch impossible/contradictory plans
    """

    STRATEGY_MAP = {
        "task": PlanningStrategy.SEQUENTIAL,
        "query": PlanningStrategy.DIRECT,
        "research": PlanningStrategy.RESEARCH,
        "automation": PlanningStrategy.PARALLEL,
        "conversation": PlanningStrategy.DIRECT,
        "system": PlanningStrategy.SEQUENTIAL,
    }

    def __init__(self, settings: OrionSettings, memory, observer, security, learning=None):
        self.settings = settings
        self.memory = memory
        self.observer = observer
        self.security = security
        self.learning = learning
        self._llm = None
        self._goal_queue: list[dict] = []
        self._goal_progress: dict[str, dict] = {}
        self._goals_path = settings.planning.goals_db_path

    async def initialize(self) -> None:
        from core.cognition.llm_adapter import LLMAdapter

        self._llm = LLMAdapter(self.settings.llm, learning=self.learning)
        await self._llm.initialize()
        await self._load_persisted_goals()
        logger.info("Goal planner initialized.")

    async def plan(self, ctx) -> dict:
        """
        Main planning entry point.

        Lookup order (Ponto 4 + 7):
        1. Skill aprendida confiável → executa direto, sem LLM
        2. Decomposição via LLM com contexto de skills e falhas anteriores
        3. Registra goal na fila com prioridade dinâmica
        """
        intent = ctx.interpreted_intent or {}
        intent_type = intent.get("intent_type", "task")
        goal = intent.get("primary_goal", ctx.raw_input)
        goal_id = getattr(ctx, "goal_id", None) or str(__import__("uuid").uuid4())[:8]

        logger.info(f"Planning [{intent_type}]: {goal[:80]}")

        if self.learning and intent_type in ("task", "automation"):
            try:
                skill = await self.learning.find_skill(goal)
                if skill and skill.is_reliable:
                    steps = self.learning.skill_to_plan_steps(skill)
                    logger.info(f"Skill '{skill.name}' ({skill.confidence:.0%}) — skip LLM")
                    plan_dict = {
                        "id": goal_id,
                        "goal": goal,
                        "strategy": "skill",
                        "skill_id": skill.id,
                        "steps": steps,
                        "max_risk": "safe",
                        "requires_internet": False,
                        "requires_filesystem": any("files" in s.get("tool", "") for s in steps),
                        "requires_ui": False,
                    }
                    self._init_progress(goal_id, len(steps))
                    return plan_dict
            except Exception as e:
                logger.debug(f"Skill lookup: {e}")

        priority = self._compute_priority(intent)
        self._enqueue_goal(goal_id, goal, priority, ctx)

        prior_plans = await self.memory.search_relevant(f"plan {goal}", k=3)
        strategy = self.STRATEGY_MAP.get(intent_type, PlanningStrategy.SEQUENTIAL)

        failure_hints = ""
        if self.learning:
            try:
                failure_hints = self._format_failure_hints(goal)
            except Exception:
                pass

        plan = await self._decompose(
            goal, intent, strategy, prior_plans, ctx, failure_hints=failure_hints
        )
        await self._resolve_tools(plan)

        await self._assess_risk(plan)

        warnings = await self._validate(plan)
        if warnings:
            logger.warning(f"Plan validation warnings: {warnings}")

        logger.info(
            f"Plan built: {plan.step_count} steps, "
            f"max_risk={plan.max_risk.value}, "
            f"strategy={strategy.value}"
        )

        return plan.to_dict()

    async def _decompose(
        self,
        goal: str,
        intent: dict,
        strategy: PlanningStrategy,
        prior_plans: list[dict],
        ctx,
        failure_hints: str = "",
    ) -> ExecutionPlan:
        """Use LLM to decompose a goal into structured steps."""

        available_tools = await self._get_available_tools_summary()
        env_summary = ctx.metadata.get("env", {}).get("summary", "")
        prior_context = (
            "\n".join([f"- Prior: {p.get('content', '')[:100]}" for p in prior_plans])
            or "No prior plans found."
        )

        system_prompt = f"""You are Órion's Planning Engine. Decompose goals into precise execution steps.

AVAILABLE TOOLS:
{available_tools}

RULES:
- Use ONLY tools from the available list
- Each step must have a unique id (short slug, e.g. "read_file_1")
- depends_on: list of step ids that must complete before this step runs
- risk_level: safe|low|medium|high|critical
- inputs: concrete parameters, use ${{step_id.output}} to reference previous step outputs
- Return ONLY valid JSON, no explanation

JSON FORMAT:
{{
  "goal": "string",
  "strategy": "{strategy.value}",
  "steps": [
    {{
      "id": "step_slug",
      "name": "Human-readable name",
      "description": "What this step does",
      "tool": "category.tool_name",
      "inputs": {{}},
      "expected_output": "description",
      "depends_on": [],
      "risk_level": "safe",
      "fallback": null,
      "timeout_seconds": 30
    }}
  ],
  "requires_internet": false,
  "requires_filesystem": false,
  "requires_ui_control": false
}}"""

        skills_context = ""
        if self.learning:
            try:
                skills_context = self.learning.get_all_skills_summary()
            except Exception:
                pass

        user_prompt = f"""Goal: {goal}
Entities: {json.dumps(intent.get("entities", []))}
Environment: {env_summary}
Prior plans:
{prior_context}
{f"Known failure patterns to avoid:{chr(10)}{failure_hints}" if failure_hints else ""}
{f"Learned skills (prefer when applicable):{chr(10)}{skills_context}" if skills_context and "Nenhuma" not in skills_context else ""}

Decompose this goal into executable steps."""

        raw = await self._llm.complete(
            system=system_prompt,
            user=user_prompt,
            model=self.settings.llm.reasoning_model,
            json_mode=True,
            temperature=0.1,
        )

        return self._parse_plan(raw, goal)

    def _parse_plan(self, raw: dict, goal: str) -> ExecutionPlan:
        """Convert LLM JSON output into a typed ExecutionPlan."""
        steps = []
        for s in raw.get("steps", []):
            step = PlanStep(
                id=s.get("id", str(uuid.uuid4())[:8]),
                name=s.get("name", ""),
                description=s.get("description", ""),
                tool=s.get("tool", ""),
                inputs=s.get("inputs", {}),
                expected_output=s.get("expected_output", ""),
                depends_on=s.get("depends_on", []),
                risk_level=_safe_risk(s.get("risk_level", "safe")),
                fallback=s.get("fallback"),
                timeout_seconds=s.get("timeout_seconds", 30),
            )
            steps.append(step)

        max_risk = max(
            (s.risk_level for s in steps),
            key=lambda r: list(RiskLevel).index(r),
            default=RiskLevel.SAFE,
        )

        return ExecutionPlan(
            id=str(uuid.uuid4()),
            goal=raw.get("goal", goal),
            intent_type=raw.get("strategy", "sequential"),
            steps=steps,
            max_risk=max_risk,
            requires_internet=raw.get("requires_internet", False),
            requires_filesystem=raw.get("requires_filesystem", False),
            requires_ui_control=raw.get("requires_ui_control", False),
        )

    async def _resolve_tools(self, plan: ExecutionPlan) -> None:
        """
        Verify every step references a real tool.
        Replaces unknown tools with best-match alternatives.
        """
        from tools.tool_registry import ToolRegistry

        registry = ToolRegistry.instance()

        for step in plan.steps:
            if not registry.has(step.tool):
                alternatives = registry.suggest(step.tool)
                if alternatives:
                    old = step.tool
                    step.tool = alternatives[0]
                    logger.warning(f"Tool '{old}' not found → using '{step.tool}'")
                else:
                    logger.error(f"No tool found for: {step.tool}")
                    step.tool = "system.echo"

    async def _assess_risk(self, plan: ExecutionPlan) -> None:
        """
        Elevate risk_level for steps that require confirmation
        based on current autonomy settings.
        """
        confirm_tools = set(self.settings.security.require_confirmation_for)

        for step in plan.steps:
            if step.tool in confirm_tools or step.risk_level in (
                RiskLevel.HIGH,
                RiskLevel.CRITICAL,
            ):
                step.requires_confirmation = True

        if plan.steps:
            plan.max_risk = max(
                (s.risk_level for s in plan.steps),
                key=lambda r: list(RiskLevel).index(r),
            )

    async def _validate(self, plan: ExecutionPlan) -> list[str]:
        """
        Static validation of the plan. Returns list of warnings.
        Does NOT mutate the plan.
        """
        warnings = []

        if not plan.steps:
            warnings.append("Plan has no steps.")
            return warnings

        step_ids = {s.id for s in plan.steps}

        for step in plan.steps:
            for dep in step.depends_on:
                if dep not in step_ids:
                    warnings.append(f"Step '{step.id}' depends on unknown step '{dep}'")

            try:
                _topological_sort(plan.steps)
            except ValueError as e:
                warnings.append(str(e))

            if step.timeout_seconds > 300:
                warnings.append(f"Step '{step.id}' has timeout > 5min ({step.timeout_seconds}s)")

        return warnings

    async def replan(
        self,
        original_plan: dict,
        failed_step_id: str,
        error: str,
    ) -> dict:
        """
        Adaptive re-planning after a step failure.
        Preserves completed steps, replans from failure point.
        """
        logger.info(f"Re-planning from failed step: {failed_step_id}")

        completed = [
            s
            for s in original_plan.get("steps", [])
            if s.get("status") == StepStatus.COMPLETED.value
        ]
        completed_ids = {s["id"] for s in completed}

        success_context = "\n".join([f"- Completed: {s['name']}" for s in completed])

        system_prompt = """You are Órion's Re-Planning Engine.
A plan partially failed. Given completed steps and a failure, produce a revised plan for remaining steps only.
Return the same JSON format as the original plan, but only include steps not yet completed."""

        user_prompt = f"""Original goal: {original_plan.get("goal", "")}

Completed steps:
{success_context}

Failed step: {failed_step_id}
Error: {error}

Produce a revised plan for the remaining work."""

        raw = await self._llm.complete(
            system=system_prompt,
            user=user_prompt,
            model=self.settings.llm.reasoning_model,
            json_mode=True,
            temperature=0.1,
        )

        revised = self._parse_plan(raw, original_plan.get("goal", ""))
        await self._resolve_tools(revised)
        await self._assess_risk(revised)

        logger.info(f"Re-plan produced: {revised.step_count} remaining steps")
        return revised.to_dict()

    async def _get_available_tools_summary(self) -> str:
        """Return a compact string listing all registered tools."""
        try:
            from tools.tool_registry import ToolRegistry

            registry = ToolRegistry.instance()
            return registry.summary()
        except Exception:
            return "system.execute, files.read, files.write, browser.navigate, browser.search"

    def _compute_priority(self, intent: dict) -> int:
        """
        Prioridade dinâmica baseada em intent.
        1 = urgente, 5 = baixa prioridade.
        """
        intent_type = intent.get("intent_type", "task")
        urgency = intent.get("urgency", 0.5)
        if intent_type == "emergency" or urgency >= 0.9:
            return 1
        if urgency >= 0.7:
            return 2
        if intent_type in ("task", "automation"):
            return 3
        if intent_type == "research":
            return 4
        return 5

    def _enqueue_goal(self, goal_id: str, goal: str, priority: int, ctx) -> None:
        """Adiciona goal à fila ordenada por prioridade."""
        from datetime import datetime

        entry = {
            "goal_id": goal_id,
            "goal": goal,
            "priority": priority,
            "session_id": getattr(ctx, "session_id", ""),
            "status": "active",
            "created_at": datetime.datetime.now(datetime.timezone.utc)
            .replace(tzinfo=None)
            .isoformat(),
        }
        self._goal_queue.append(entry)
        self._goal_queue.sort(key=lambda g: (g["priority"], g["created_at"]))
        logger.debug(f"Goal enqueued: [{priority}] {goal[:50]}")

    def _init_progress(self, goal_id: str, total_steps: int) -> None:
        self._goal_progress[goal_id] = {
            "steps_done": 0,
            "steps_total": total_steps,
            "status": "running",
            "pct": 0,
        }

    def update_progress(self, goal_id: str, steps_done: int) -> None:
        """Chamado pelo pipeline após cada step completar."""
        if goal_id in self._goal_progress:
            p = self._goal_progress[goal_id]
            p["steps_done"] = steps_done
            total = max(p["steps_total"], 1)
            p["pct"] = round(steps_done / total * 100)
            logger.debug(f"Goal {goal_id}: {p['pct']}% ({steps_done}/{total})")

    def complete_goal(self, goal_id: str, success: bool = True) -> None:
        if goal_id in self._goal_progress:
            self._goal_progress[goal_id]["status"] = "done" if success else "failed"
        for g in self._goal_queue:
            if g["goal_id"] == goal_id:
                g["status"] = "done" if success else "failed"
                break

    def get_progress(self, goal_id: str) -> dict:
        return self._goal_progress.get(goal_id, {})

    def get_pending_goals(self) -> list[dict]:
        return [g for g in self._goal_queue if g["status"] == "active"]

    def _format_failure_hints(self, goal: str) -> str:
        """Extrai padrões de falha relevantes do LearningEngine."""
        hints = []
        for tool_name in ["files.delete", "system.run_command", "browser.navigate"]:
            patterns = self.learning.get_failure_patterns(tool_name)
            for p in patterns[:2]:
                hints.append(
                    f"- {p['tool']}: {p['error_message'][:80]} (ocorreu {p['occurrences']}x)"
                )
        return "\n".join(hints) if hints else ""

    async def _load_persisted_goals(self) -> None:
        """Carrega goals pendentes de sessão anterior."""
        import json

        path = self._goals_path
        if path and path.exists():
            try:
                data = json.loads(path.read_text())
                pending = [g for g in data if g.get("status") == "active"]
                if pending:
                    self._goal_queue = pending + self._goal_queue
                    logger.info(
                        f"{len(pending)} goal(s) pendente(s) carregado(s) de sessão anterior"
                    )
            except Exception as e:
                logger.debug(f"Goals persist load: {e}")

    async def _save_goals(self) -> None:
        """Persiste fila de goals em disco."""
        import json

        path = self._goals_path
        if path:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(self._goal_queue, indent=2, default=str))
            except Exception as e:
                logger.debug(f"Goals persist save: {e}")

    async def shutdown(self) -> None:
        await self._save_goals()
        if self._llm:
            await self._llm.close()
