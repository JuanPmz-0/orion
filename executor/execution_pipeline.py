"""
executor/execution_pipeline.py — Órion Execution Pipeline

Transforms a validated plan into real-world actions.

Architecture:
  Plan → Step Queue → SecurityGate → ToolDispatch → ResultCapture → OutputBinding

Features:
  - Dependency-aware parallel execution (independent steps run concurrently)
  - Per-step timeout enforcement
  - Exponential backoff retry with jitter
  - Rollback tracking (records compensating actions for reversible steps)
  - Output binding: step outputs can be referenced by downstream steps
  - Full per-step timing and result capture
  - Adaptive re-planning on persistent failure
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from config.settings import OrionSettings
from planner.goal_planner import PlanStep, RiskLevel, StepStatus
from utils.logger import get_logger

logger = get_logger("orion.executor")


@dataclass
class StepResult:
    step_id: str
    tool: str
    success: bool
    output: Any = None
    error: Optional[str] = None
    duration_ms: float = 0.0
    retries: int = 0
    rolled_back: bool = False
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )

    def to_dict(self) -> dict:
        return {
            "step_id": self.step_id,
            "tool": self.tool,
            "success": self.success,
            "output": str(self.output)[:500] if self.output else None,
            "error": self.error,
            "duration_ms": round(self.duration_ms, 2),
            "retries": self.retries,
            "action": self.tool,
            "result": str(self.output)[:200] if self.output else self.error,
        }


class OutputBindingContext:
    """
    Tracks step outputs so downstream steps can reference them.
    Syntax: inputs contain "${step_id.output}" strings → resolved at execution time.
    """

    def __init__(self):
        self._outputs: dict[str, Any] = {}

    def register(self, step_id: str, output: Any) -> None:
        self._outputs[step_id] = output

    def resolve(self, value: Any) -> Any:
        """Recursively resolve ${step_id.output} references in inputs."""
        if isinstance(value, str):
            return self._resolve_string(value)
        if isinstance(value, dict):
            return {k: self.resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.resolve(item) for item in value]
        return value

    def _resolve_string(self, s: str) -> Any:
        import re

        pattern = r"\$\{(\w+)\.output\}"
        matches = re.findall(pattern, s)
        if not matches:
            return s
        if len(matches) == 1 and s == f"${{{matches[0]}.output}}":
            return self._outputs.get(matches[0], s)
        for match in matches:
            replacement = str(self._outputs.get(match, f"<{match}: no output>"))
            s = s.replace(f"${{{match}.output}}", replacement)
        return s


class RollbackTracker:
    """
    Records compensating actions for executed steps.
    On failure, attempt to undo completed steps in reverse order.
    """

    # Só tools que EXISTEM no ToolRegistry. Escritas são desfeitas via snapshot
    # (ver snapshot()), nunca apagando um arquivo que já existia antes.
    ROLLBACK_MAP = {
        "files.write": ("files.write", lambda inp: {"path": inp.get("path")}),
        "files.append": ("files.write", lambda inp: {"path": inp.get("path")}),
        "files.copy": ("files.delete", lambda inp: {"path": inp.get("destination")}),
        "files.move": (
            "files.move",
            lambda inp: {"source": inp.get("destination"), "destination": inp.get("source")},
        ),
        "apps.open": ("apps.close_window", lambda inp: {"title_contains": inp.get("app", "")}),
    }
    SNAPSHOT_MAX_BYTES = 1_000_000

    def __init__(self):
        self._history: list[tuple[str, str, dict, Optional[dict]]] = []

    @classmethod
    def snapshot(cls, tool: str, inputs: dict, path_resolver=None) -> Optional[dict]:
        """Estado anterior do arquivo, capturado ANTES de escrever/anexar."""
        if tool not in ("files.write", "files.append"):
            return None
        raw = inputs.get("path")
        if not raw:
            return None
        from pathlib import Path

        p = Path(path_resolver(raw) if path_resolver else raw)
        try:
            if not p.exists():
                return {"existed": False}
            if p.stat().st_size > cls.SNAPSHOT_MAX_BYTES:
                return {"existed": True, "content": None}
            return {"existed": True, "content": p.read_text(encoding="utf-8")}
        except (OSError, UnicodeDecodeError):
            return {"existed": True, "content": None}

    def record(
        self, step_id: str, tool: str, inputs: dict, snapshot: Optional[dict] = None
    ) -> None:
        if tool in self.ROLLBACK_MAP:
            self._history.append((step_id, tool, inputs, snapshot))

    def get_rollback_steps(self) -> list[tuple[str, dict]]:
        """Returns (tool, inputs) pairs in reverse order for rollback."""
        result = []
        for _step_id, tool, inputs, snap in reversed(self._history):
            rollback_tool, input_fn = self.ROLLBACK_MAP[tool]
            args = input_fn(inputs)
            if tool in ("files.write", "files.append"):
                if snap is None:
                    continue  # sem estado anterior: não dá para desfazer com segurança
                if not snap["existed"]:
                    result.append(("files.delete", {"path": args["path"]}))
                elif snap["content"] is not None:
                    result.append(
                        ("files.write", {"path": args["path"], "content": snap["content"]})
                    )
                continue
            result.append((rollback_tool, args))
        return result

    def clear(self) -> None:
        self._history.clear()


class ExecutionPipeline:
    """
    The execution engine — turns plans into reality.

    Execution model:
    1. Sort steps topologically (respects dependencies)
    2. Group independent steps into parallel batches
    3. For each batch: gate → dispatch → capture → bind outputs
    4. On failure: retry → fallback → partial replan → rollback
    """

    def __init__(self, settings: OrionSettings, memory, security, planner, learning=None):
        self.settings = settings
        self.memory = memory
        self.security = security
        self.planner = planner
        self.learning = learning
        self._registry = None

    async def initialize(self) -> None:
        from tools.tool_registry import ToolRegistry

        self._registry = ToolRegistry.instance()
        await self._registry.initialize()
        logger.info("Execution pipeline initialized.")

    async def execute(self, ctx) -> list[dict]:
        """
        Execute all steps in a plan. Returns list of StepResult dicts.
        ctx.execution_plan must be populated by the planner.
        """
        plan = ctx.execution_plan or {}
        steps_data = plan.get("steps", [])

        if not steps_data:
            logger.warning("Execution called with empty plan.")
            return []

        steps = [self._dict_to_step(s) for s in steps_data]

        bindings = OutputBindingContext()
        rollback = RollbackTracker()
        results: list[StepResult] = []

        batches = self._build_execution_batches(steps)
        logger.info(
            f"Executing {len(steps)} step(s) in {len(batches)} batch(es) | "
            f"session={ctx.session_id[:8]}"
        )

        for batch_idx, batch in enumerate(batches):
            logger.info(f"Batch {batch_idx + 1}/{len(batches)}: {[s.id for s in batch]}")

            if len(batch) == 1:
                result = await self._execute_step(batch[0], bindings, rollback, ctx.session_id)
                results.append(result)
            else:
                batch_results = await asyncio.gather(
                    *[
                        self._execute_step(step, bindings, rollback, ctx.session_id)
                        for step in batch
                    ],
                    return_exceptions=True,
                )
                for r in batch_results:
                    if isinstance(r, Exception):
                        results.append(
                            StepResult(
                                step_id="unknown",
                                tool="unknown",
                                success=False,
                                error=str(r),
                            )
                        )
                    else:
                        results.append(r)

            batch_failures = [r for r in results[-len(batch) :] if not r.success]
            if batch_failures and self._is_blocking_failure(batch_failures, batch):
                logger.error(f"Blocking failure in batch {batch_idx + 1}. Attempting rollback...")
                await self._rollback(rollback)
                break

        logger.info(
            f"Execution complete: {sum(1 for r in results if r.success)}/{len(results)} succeeded"
        )

        result_dicts = [r.to_dict() for r in results]

        if self.learning:
            try:
                await self.learning.record_execution(ctx, result_dicts)
            except Exception as e:
                logger.debug(f"Learning record (non-critical): {e}")

        return result_dicts

    async def _execute_step(
        self,
        step: PlanStep,
        bindings: OutputBindingContext,
        rollback: RollbackTracker,
        session_id: str,
    ) -> StepResult:
        """Execute a single step with security gate, retry, and output capture."""
        step.status = StepStatus.RUNNING
        t0 = time.monotonic()
        retries = 0

        resolved_inputs = bindings.resolve(step.inputs)

        tool_definition = self._registry.get(step.tool) if self._registry else None
        if tool_definition is None:
            step.status = StepStatus.FAILED
            return StepResult(
                step_id=step.id,
                tool=step.tool,
                success=False,
                error="Unknown tool; execution blocked",
                duration_ms=(time.monotonic() - t0) * 1000,
            )

        verdict = await self.security.gate(
            tool=step.tool,
            inputs=resolved_inputs,
            risk_level=tool_definition.risk_level,
            session_id=session_id,
            tool_known=True,
        )

        if verdict.decision.value == "block":
            step.status = StepStatus.FAILED
            return StepResult(
                step_id=step.id,
                tool=step.tool,
                success=False,
                error=f"Blocked by security: {verdict.reason}",
                duration_ms=(time.monotonic() - t0) * 1000,
            )

        if verdict.decision.value == "confirm":
            step.status = StepStatus.WAITING
            return StepResult(
                step_id=step.id,
                tool=step.tool,
                success=False,
                error="Awaiting confirmation",
                duration_ms=(time.monotonic() - t0) * 1000,
            )

        last_error = None
        for attempt in range(step.retry_count + 1):
            retries = attempt
            try:
                snap = RollbackTracker.snapshot(
                    step.tool, resolved_inputs, self._sandbox_resolver()
                )
                output = await asyncio.wait_for(
                    self._dispatch(step.tool, resolved_inputs),
                    timeout=step.timeout_seconds,
                )

                step.status = StepStatus.COMPLETED
                step.result = output
                bindings.register(step.id, output)
                rollback.record(step.id, step.tool, resolved_inputs, snap)

                result = StepResult(
                    step_id=step.id,
                    tool=step.tool,
                    success=True,
                    output=output,
                    duration_ms=(time.monotonic() - t0) * 1000,
                    retries=retries,
                )
                logger.info(
                    f"  ✓ [{step.id}] {step.tool} "
                    f"({result.duration_ms:.0f}ms)" + (f" [retry {retries}]" if retries else "")
                )
                return result

            except asyncio.TimeoutError:
                last_error = f"Timeout after {step.timeout_seconds}s"
                logger.warning(f"  ⏱ [{step.id}] Timeout (attempt {attempt + 1})")

            except Exception as e:
                last_error = str(e)
                logger.warning(f"  ✗ [{step.id}] {e} (attempt {attempt + 1})")

                if attempt < step.retry_count:
                    await asyncio.sleep(min(2**attempt, 8))

        if step.fallback:
            logger.info(f"  ↩ [{step.id}] Attempting fallback: {step.fallback}")
            try:
                fallback_definition = self._registry.get(step.fallback) if self._registry else None
                if fallback_definition is None:
                    raise RuntimeError("Unknown fallback tool; execution blocked")
                fallback_verdict = await self.security.gate(
                    tool=step.fallback,
                    inputs=resolved_inputs,
                    risk_level=fallback_definition.risk_level,
                    session_id=session_id,
                    tool_known=True,
                )
                if fallback_verdict.decision.value != "allow":
                    raise PermissionError(f"Fallback not authorized: {fallback_verdict.reason}")
                output = await asyncio.wait_for(
                    self._dispatch(step.fallback, resolved_inputs),
                    timeout=step.timeout_seconds,
                )
                step.status = StepStatus.COMPLETED
                step.result = output
                bindings.register(step.id, output)
                return StepResult(
                    step_id=step.id,
                    tool=step.fallback,
                    success=True,
                    output=output,
                    duration_ms=(time.monotonic() - t0) * 1000,
                    retries=retries,
                )
            except Exception as fallback_err:
                last_error = f"Fallback also failed: {fallback_err}"

        step.status = StepStatus.FAILED
        step.error = last_error
        logger.error(f"  ✗✗ [{step.id}] All attempts failed: {last_error}")

        return StepResult(
            step_id=step.id,
            tool=step.tool,
            success=False,
            error=last_error,
            duration_ms=(time.monotonic() - t0) * 1000,
            retries=retries,
        )

    async def _dispatch(self, tool: str, inputs: dict) -> Any:
        """Look up and call the tool from the registry."""
        if not self._registry:
            raise RuntimeError("Tool registry not initialized")
        return await self._registry.call(tool, inputs)

    def _build_execution_batches(self, steps: list[PlanStep]) -> list[list[PlanStep]]:
        """
        Group steps into batches where all steps in a batch can execute concurrently.
        A step enters a batch only after all its dependencies are in prior batches.
        """
        completed_ids: set[str] = set()
        remaining = list(steps)
        batches = []

        while remaining:
            ready = [s for s in remaining if all(dep in completed_ids for dep in s.depends_on)]
            if not ready:
                logger.error("Dependency deadlock detected. Forcing sequential execution.")
                ready = [remaining[0]]

            batches.append(ready)
            for s in ready:
                completed_ids.add(s.id)
                remaining.remove(s)

        return batches

    def _is_blocking_failure(
        self,
        failures: list[StepResult],
        batch: list[PlanStep],
    ) -> bool:
        """
        Determine if failures in this batch should stop the entire plan.
        High/critical risk failures always stop. Safe/low failures may continue.
        """
        step_map = {s.id: s for s in batch}
        for failure in failures:
            step = step_map.get(failure.step_id)
            if step and step.risk_level in (RiskLevel.HIGH, RiskLevel.CRITICAL):
                return True
        return False

    def _sandbox_resolver(self):
        """Mesmo mapeamento de caminhos que as tools de arquivo usam (sandbox)."""
        sec = getattr(self._registry, "_security", None) if self._registry else None
        return sec.sandbox_path if sec is not None else None

    async def _rollback(self, rollback: RollbackTracker) -> None:
        """Attempt to undo completed steps in reverse order."""
        approve = getattr(self.security, "approve_session", None)
        clear = getattr(self.security, "clear_session_approval", None)
        if approve:
            approve("rollback")  # desfazer o que este plano fez não deve pedir confirmação
        try:
            await self._rollback_inner(rollback)
        finally:
            if clear:
                clear("rollback")

    async def _rollback_inner(self, rollback: RollbackTracker) -> None:
        rollback_steps = rollback.get_rollback_steps()
        if not rollback_steps:
            logger.info("No rollback actions registered.")
            return

        logger.info(f"Rolling back {len(rollback_steps)} action(s)...")
        for tool, inputs in rollback_steps:
            try:
                definition = self._registry.get(tool) if self._registry else None
                if definition is None:
                    raise RuntimeError(f"Unknown rollback tool: {tool}")
                verdict = await self.security.gate(
                    tool=tool,
                    inputs=inputs,
                    risk_level=definition.risk_level,
                    session_id="rollback",
                    tool_known=True,
                )
                if verdict.decision.value != "allow":
                    raise PermissionError(f"Rollback not authorized: {verdict.reason}")
                await asyncio.wait_for(self._dispatch(tool, inputs), timeout=15)
                logger.info(f"  ↩ Rolled back: {tool}")
            except Exception as e:
                logger.error(f"  ✗ Rollback failed for {tool}: {e}")

    def _dict_to_step(self, d: dict) -> PlanStep:
        """Reconstruct a PlanStep from its dict representation."""
        risk = d.get("risk_level", "safe")
        try:
            risk_enum = RiskLevel(risk)
        except ValueError:
            risk_enum = RiskLevel.MEDIUM

        return PlanStep(
            id=d.get("id", str(uuid.uuid4())[:8]),
            name=d.get("name", ""),
            description=d.get("description", ""),
            tool=d.get("tool", "system.echo"),
            inputs=d.get("inputs", {}),
            expected_output=d.get("expected_output", ""),
            depends_on=d.get("depends_on", []),
            risk_level=risk_enum,
            fallback=d.get("fallback"),
            timeout_seconds=d.get("timeout_seconds", 30),
            retry_count=d.get("retry_count", 2),
        )

    async def shutdown(self) -> None:
        logger.info("Execution pipeline shut down.")
