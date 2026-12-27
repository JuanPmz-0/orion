"""
core/cognition/cognitive_engine.py — Órion Cognitive Engine v0.2

Correções e evoluções sem quebrar API pública:
  - BUG FIX: 'return' inside async generator → separado em process() e process_stream()
  - Goal persistence (objetivos inacabados sobrevivem a reinícios)
  - Confidence scoring com threshold configurável
  - Retry reasoning em baixa confiança
  - Failure recovery com re-planning
  - Internal reasoning trace estruturado
  - ctx.metadata garantido (era referenciado mas não declarado no dataclass)
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, AsyncIterator, Optional

from config.settings import OrionSettings
from utils.logger import get_logger

logger = get_logger("orion.cognitive_engine")


class ThoughtType(str, Enum):
    PERCEPTION = "perception"
    INTERPRETATION = "interpretation"
    PLANNING = "planning"
    EXECUTION = "execution"
    REFLECTION = "reflection"
    CONSOLIDATION = "consolidation"
    UNCERTAINTY = "uncertainty"
    RETRY = "retry"
    RECOVERY = "recovery"
    GOAL_PERSIST = "goal_persist"


@dataclass
class Thought:
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    type: ThoughtType = ThoughtType.PERCEPTION
    content: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None)
    )
    parent_id: Optional[str] = None
    confidence: float = 1.0


@dataclass
class CognitiveContext:
    """
    Shared context flowing through the reasoning pipeline.
    v0.2: metadata field guaranteed + confidence + goal_id + retry tracking.
    """

    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    raw_input: str = ""
    interpreted_intent: Optional[dict] = None
    execution_plan: Optional[dict] = None
    execution_results: list[dict] = field(default_factory=list)
    thoughts: list[Thought] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    requires_confirmation: bool = False
    confirmation_prompt: str = ""
    start_time: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None)
    )
    completed: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)
    confidence: float = 1.0
    goal_id: Optional[str] = None
    retry_count: int = 0
    agent_id: str = "orion_omega"

    def add_thought(self, type: ThoughtType, content: str, **meta) -> Thought:
        thought = Thought(type=type, content=content, metadata=meta)
        self.thoughts.append(thought)
        logger.debug(f"[{type.value}] {content[:120]}")
        return thought

    def fail(self, error: str) -> None:
        self.errors.append(error)

    @property
    def elapsed_seconds(self) -> float:
        return (datetime.now(timezone.utc).replace(tzinfo=None) - self.start_time).total_seconds()


class CognitiveEngine:
    """
    Orchestrates the full AGI reasoning loop.

    v0.2 changes:
      process()         → always returns CognitiveContext (bug fix)
      process_stream()  → async generator for streaming UI (separated)
      _interpret()      → retries on low confidence
      _recover()        → attempts replan after execution failure
      goal persistence  → saves/loads incomplete goals to disk
    """

    def __init__(
        self,
        settings: OrionSettings,
        memory,
        observer,
        planner,
        pipeline,
        security,
    ):
        self.settings = settings
        self.memory = memory
        self.observer = observer
        self.planner = planner
        self.pipeline = pipeline
        self.security = security
        self._llm = None
        self._initialized = False
        self._active_goals: dict[str, dict] = {}
        self._session_tool_calls = 0

    async def initialize(self) -> None:
        from core.cognition.llm_adapter import LLMAdapter

        self._llm = LLMAdapter(self.settings.llm)
        await self._llm.initialize()
        await self._load_persisted_goals()
        self._initialized = True
        logger.info("Cognitive engine ready.")

    async def process(self, user_input: str) -> CognitiveContext:
        """
        Run full cognitive cycle. Always returns CognitiveContext.
        For streaming UI use process_stream().
        """
        ctx = CognitiveContext(raw_input=user_input)
        logger.info(f"[{ctx.session_id[:8]}] Input: {user_input[:80]}")

        try:
            await self._run_cycle(ctx)
        except asyncio.CancelledError:
            logger.warning(f"[{ctx.session_id[:8]}] Cancelled")
            ctx.fail("cancelled")
        except Exception as e:
            logger.error(f"[{ctx.session_id[:8]}] Cognitive error: {e}", exc_info=True)
            ctx.fail(str(e))
            await self._handle_cognitive_failure(ctx, e)

        return ctx

    async def process_stream(self, user_input: str) -> AsyncIterator[str]:
        """
        Streaming version: yields status strings during execution.
        Callers use: async for status in engine.process_stream(input): ...
        Final CognitiveContext is NOT returned — use process() for that.
        """
        ctx = CognitiveContext(raw_input=user_input)
        logger.info(f"[{ctx.session_id[:8]}] Stream input: {user_input[:80]}")

        try:
            ctx.add_thought(ThoughtType.PERCEPTION, "Gathering environment")
            env = await self.observer.snapshot()
            ctx.metadata["env"] = (
                env.to_dict() if hasattr(env, "to_dict") else {"summary": str(env)}
            )

            ctx.add_thought(ThoughtType.INTERPRETATION, "Interpreting intent")
            ctx.interpreted_intent = await self._interpret(ctx)
            yield f"💭 Intent: {ctx.interpreted_intent.get('summary', '')}"

            if ctx.interpreted_intent.get("requires_tools", False):
                ctx.add_thought(ThoughtType.PLANNING, "Building plan")
                ctx.execution_plan = await self.planner.plan(ctx)
                steps = ctx.execution_plan.get("steps", [])
                yield f"📋 Plan: {len(steps)} step(s)"

            verdict = await self.security.evaluate_plan(ctx)
            if verdict.requires_confirmation:
                ctx.requires_confirmation = True
                ctx.confirmation_prompt = verdict.confirmation_prompt
                yield f"⚠️  Confirmação necessária: {verdict.confirmation_prompt[:80]}"
                return

            ctx.add_thought(ThoughtType.EXECUTION, "Executing")
            ctx.execution_results = await self.pipeline.execute(ctx)
            self._session_tool_calls += len(ctx.execution_results)
            yield f"⚡ {len(ctx.execution_results)} ação(ões) executada(s)"

            reflection = await self._reflect(ctx)
            yield f"🔍 Reflexão: {reflection.get('summary', 'completo')}"

            await self.memory.consolidate(ctx)
            ctx.completed = True

        except Exception as e:
            ctx.fail(str(e))
            yield f"❌ Erro: {str(e)[:100]}"

    async def _run_cycle(self, ctx: CognitiveContext) -> None:
        """Full cycle without streaming."""
        ctx.add_thought(ThoughtType.PERCEPTION, "Gathering environment")
        try:
            env = await self.observer.snapshot()
            ctx.metadata["env"] = env.to_dict() if hasattr(env, "to_dict") else {}
        except Exception as e:
            logger.warning(f"Observer failed: {e}")
            ctx.metadata["env"] = {}

        ctx.add_thought(ThoughtType.INTERPRETATION, "Interpreting intent")
        ctx.interpreted_intent = await self._interpret(ctx)
        ctx.confidence = ctx.interpreted_intent.get("confidence", 1.0)

        if ctx.confidence < self.settings.reasoning.confidence_threshold:
            ctx.add_thought(ThoughtType.UNCERTAINTY, f"Low confidence: {ctx.confidence:.2f}")
            if self.settings.reasoning.enable_uncertainty_detection:
                ctx.interpreted_intent = await self._interpret(ctx, force_clarify=True)
                ctx.confidence = ctx.interpreted_intent.get("confidence", 1.0)

        if ctx.interpreted_intent.get("requires_tools", False):
            ctx.add_thought(ThoughtType.PLANNING, "Building execution plan")
            ctx.execution_plan = await self.planner.plan(ctx)

        security_verdict = await self.security.evaluate_plan(ctx)
        if security_verdict.requires_confirmation:
            ctx.requires_confirmation = True
            ctx.confirmation_prompt = security_verdict.confirmation_prompt
            await self._persist_goal(ctx)
            return

        ctx.add_thought(ThoughtType.EXECUTION, "Executing plan")
        ctx.execution_results = await self.pipeline.execute(ctx)
        self._session_tool_calls += len(ctx.execution_results)

        failed = [r for r in ctx.execution_results if not r.get("success")]
        if failed and self.settings.planning.replan_on_failure:
            recovered = await self._recover(ctx, failed)
            if recovered:
                ctx.add_thought(ThoughtType.RECOVERY, f"Recovered from {len(failed)} failure(s)")

        ctx.add_thought(ThoughtType.REFLECTION, "Reflecting on outcomes")
        reflection = await self._reflect(ctx)

        ctx.add_thought(ThoughtType.CONSOLIDATION, "Consolidating to memory")
        await self.memory.consolidate(ctx)
        ctx.completed = True

        logger.info(
            f"[{ctx.session_id[:8]}] Cycle complete in {ctx.elapsed_seconds:.2f}s | "
            f"confidence={ctx.confidence:.2f} | "
            f"actions={len(ctx.execution_results)}"
        )

    async def _interpret(
        self,
        ctx: CognitiveContext,
        force_clarify: bool = False,
    ) -> dict:
        relevant_memories = await self.memory.search_relevant(ctx.raw_input, k=5)

        clarify_hint = ""
        if force_clarify:
            clarify_hint = (
                "\nIMPORTANT: The previous parse had low confidence. "
                "If the request is ambiguous, set confidence below 0.4 and explain "
                "in 'clarification_needed' what information is missing."
            )

        system_prompt = (
            "You are Orion's Intent Interpreter. Parse the user's input into structured intent.\n"
            "Return ONLY a JSON object with:\n"
            "  summary (str), primary_goal (str), entities (list[str]),\n"
            "  intent_type (task|query|conversation|system),\n"
            "  requires_tools (bool), confidence (float 0-1),\n"
            "  clarification_needed (str|null)\n"
            "Use memory context to resolve references." + clarify_hint
        )

        env_summary = ctx.metadata.get("env", {}).get("summary", "unknown")
        user_prompt = (
            f"User input: {ctx.raw_input}\n\n"
            f"Relevant memory:\n{self._format_memories(relevant_memories)}\n\n"
            f"Environment: {env_summary}"
        )

        return await self._llm.complete(
            system=system_prompt,
            user=user_prompt,
            model=self.settings.llm.fast_model,
            json_mode=True,
        )

    async def _reflect(self, ctx: CognitiveContext) -> dict:
        cfg = self.settings.reflection

        if (
            not cfg.reflect_on_every_cycle
            and not ctx.errors
            and ctx.confidence >= cfg.min_confidence_to_skip_reflection
        ):
            return {"summary": "skipped — high confidence, no errors"}

        results_summary = "\n".join(
            [
                f"- {r.get('tool', '?')}: {'✓' if r.get('success') else '✗'} {str(r.get('result', ''))[:80]}"
                for r in ctx.execution_results
            ]
        )

        system_prompt = (
            "You are Orion's Reflection Engine. Analyze execution results.\n"
            "Return JSON: {summary, success_rate (0-1), lessons_learned (list[str]), "
            "strategy_updates (list[str]), follow_up_actions (list[str])}"
        )
        goal = (ctx.interpreted_intent or {}).get("primary_goal", ctx.raw_input)
        response = await self._llm.complete(
            system=system_prompt,
            user=f"Goal: {goal}\n\nResults:\n{results_summary}\nErrors: {ctx.errors}",
            model=self.settings.llm.fast_model,
            json_mode=True,
        )

        if lessons := response.get("lessons_learned", []):
            threshold = cfg.lesson_importance_threshold
            if lessons and ctx.confidence >= threshold:
                await self.memory.store_semantic(
                    content="\n".join(lessons),
                    tags=["reflection", "lesson"],
                    session_id=ctx.session_id,
                )

        return response

    async def _recover(
        self,
        ctx: CognitiveContext,
        failed_results: list[dict],
    ) -> bool:
        """Attempt adaptive replan for failed steps."""
        if ctx.retry_count >= self.settings.planning.max_replan_attempts:
            logger.warning(f"Max replan attempts reached ({ctx.retry_count})")
            return False

        ctx.retry_count += 1
        ctx.add_thought(
            ThoughtType.RETRY,
            f"Replanning after {len(failed_results)} failure(s) — attempt {ctx.retry_count}",
        )

        try:
            failed_ids = [r.get("step_id", "?") for r in failed_results]
            error_msgs = [r.get("error", "") for r in failed_results]
            revised = await self.planner.replan(
                original_plan=ctx.execution_plan or {},
                failed_step_id=failed_ids[0],
                error="; ".join(error_msgs[:2]),
            )
            ctx.execution_plan = revised
            extra = await self.pipeline.execute(ctx)
            ctx.execution_results.extend(extra)
            return True
        except Exception as e:
            logger.error(f"Recovery failed: {e}")
            return False

    async def _persist_goal(self, ctx: CognitiveContext) -> None:
        """Save incomplete goal so it can be resumed after restart."""
        if not self.settings.planning.goal_persistence_enabled:
            return
        goal_id = ctx.goal_id or str(uuid.uuid4())[:8]
        ctx.goal_id = goal_id
        self._active_goals[goal_id] = {
            "goal_id": goal_id,
            "session_id": ctx.session_id,
            "raw_input": ctx.raw_input,
            "interpreted_intent": ctx.interpreted_intent,
            "execution_plan": ctx.execution_plan,
            "execution_results": ctx.execution_results,
            "status": "awaiting_confirmation",
            "persisted_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        }
        await self._save_goals_to_disk()
        logger.info(f"Goal {goal_id} persisted (awaiting confirmation)")

    async def _load_persisted_goals(self) -> None:
        """
        Carrega goals do CognitiveEngine (formato dict, keyed by goal_id).
        Usa arquivo separado do scheduler/planner (goal_queue.json é list).
        """
        path = self.settings.planning.goals_db_path.parent / "engine_goals.json"
        if path.exists():
            try:
                data = json.loads(path.read_text())
                if isinstance(data, dict):
                    self._active_goals = data
                else:
                    self._active_goals = {}
                pending = sum(
                    1
                    for g in self._active_goals.values()
                    if g.get("status") == "awaiting_confirmation"
                )
                if pending:
                    logger.info(
                        f"Loaded {len(self._active_goals)} goals ({pending} pending confirmation)"
                    )
            except Exception as e:
                logger.warning(f"Could not load persisted goals: {e}")
                self._active_goals = {}

    async def _save_goals_to_disk(self) -> None:
        path = self.settings.planning.goals_db_path.parent / "engine_goals.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self._active_goals, indent=2, default=str))
        except Exception as e:
            logger.warning(f"Could not persist goals: {e}")

    def get_pending_goals(self) -> list[dict]:
        """Return all goals awaiting confirmation — used by CLI on startup."""
        return [
            g for g in self._active_goals.values() if g.get("status") == "awaiting_confirmation"
        ]

    async def resume_with_confirmation(
        self,
        ctx: CognitiveContext,
        confirmed: bool,
    ) -> CognitiveContext:
        if not confirmed:
            ctx.fail("User declined execution.")
            ctx.completed = True
            if ctx.goal_id:
                self._active_goals.pop(ctx.goal_id, None)
                await self._save_goals_to_disk()
            return ctx

        ctx.requires_confirmation = False
        self.security.reset_circuit_breaker()
        self.security.approve_session(ctx.session_id)
        ctx.add_thought(ThoughtType.EXECUTION, "Resuming after confirmation")
        try:
            ctx.execution_results = await self.pipeline.execute(ctx)
        finally:
            self.security.clear_session_approval(ctx.session_id)
        await self._reflect(ctx)
        await self.memory.consolidate(ctx)
        ctx.completed = True

        if ctx.goal_id:
            if ctx.goal_id in self._active_goals:
                self._active_goals[ctx.goal_id]["status"] = "completed"
            await self._save_goals_to_disk()

        return ctx

    async def _handle_cognitive_failure(
        self,
        ctx: CognitiveContext,
        error: Exception,
    ) -> None:
        logger.error(f"Cognitive failure [{ctx.session_id[:8]}]: {error}")
        try:
            await self.memory.store_episodic(
                event="cognitive_failure",
                content=str(error)[:500],
                session_id=ctx.session_id,
                tags=["failure", "cognitive"],
                importance=0.8,
                success_correlation=-0.5,
            )
        except Exception:
            pass

    def _format_memories(self, memories: list[dict]) -> str:
        if not memories:
            return "No relevant memories."
        return "\n".join([f"[{m.get('type', '?')}] {m.get('content', '')[:120]}" for m in memories])

    async def synthesize_response(self, ctx: CognitiveContext) -> str:
        """
        Gera uma resposta em linguagem natural para o usuário a partir do
        contexto processado (intent, resultados de execução, erros).

        Usado por: CLI, REST API, WebSocket, scheduler, daemon.

        - Conversas simples (sem ferramentas): responde diretamente
          usando o 'summary'/'response' já interpretado, ou pede ao LLM
          uma resposta curta e natural.
        - Tarefas com ferramentas: resume o que foi feito em linguagem
          natural, mencionando sucessos e falhas.
        - Erros / modo offline: retorna mensagem clara sobre o problema.
        """
        intent = ctx.interpreted_intent or {}

        if intent.get("primary_goal") == "unavailable" or intent.get("error"):
            return (
                "Não consegui me conectar ao modelo de linguagem configurado. "
                "Verifique sua chave de API (ANTHROPIC_API_KEY / OPENAI_API_KEY) "
                "ou se o Ollama está rodando em localhost:11434."
            )

        if ctx.errors and not ctx.execution_results:
            return f"Encontrei um problema: {ctx.errors[0]}"

        if not intent.get("requires_tools"):
            direct = intent.get("response")
            if direct:
                return str(direct)
            try:
                return await self._llm.complete(
                    system=(
                        "Você é o Órion, um assistente cognitivo pessoal. "
                        "Responda de forma natural, breve e direta em português. "
                        "Não use markdown nem listas — apenas texto corrido."
                    ),
                    user=ctx.raw_input,
                    model=self.settings.llm.model,
                    json_mode=False,
                    temperature=0.6,
                    max_tokens=400,
                )
            except Exception as e:
                logger.error(f"synthesize_response (conversational): {e}")
                return "Desculpe, não consegui processar isso agora."

        results = ctx.execution_results or []
        success_count = sum(1 for r in results if r.get("success"))
        fail_count = len(results) - success_count

        if not results:
            return intent.get("summary") or "Não havia ações a executar para isso."

        results_summary = "\n".join(
            f"- {r.get('tool', '?')}: "
            f"{'sucesso' if r.get('success') else 'falhou'}"
            + (f" ({r.get('error')})" if r.get("error") else "")
            + (
                f" → {str(r.get('result') or r.get('output') or '')[:150]}"
                if r.get("success") and (r.get("result") or r.get("output"))
                else ""
            )
            for r in results
        )

        try:
            return await self._llm.complete(
                system=(
                    "Você é o Órion. O usuário pediu uma tarefa, você executou "
                    "ferramentas e agora deve relatar o resultado em português, "
                    "de forma natural e breve (2-4 frases), sem listas nem markdown. "
                    "Mencione o que foi feito; se algo falhou, explique brevemente."
                ),
                user=(
                    f"Pedido original: {ctx.raw_input}\n\n"
                    f"Resultados ({success_count}/{len(results)} sucesso):\n"
                    f"{results_summary}"
                ),
                model=self.settings.llm.model,
                json_mode=False,
                temperature=0.4,
                max_tokens=400,
            )
        except Exception as e:
            logger.error(f"synthesize_response (tools): {e}")
            if fail_count == 0:
                return f"Pronto — {success_count} ação(ões) concluída(s) com sucesso."
            return (
                f"Concluí {success_count}/{len(results)} ações. "
                f"{fail_count} falharam: "
                + "; ".join(
                    r.get("error", "erro desconhecido") for r in results if not r.get("success")
                )[:300]
            )

    async def shutdown(self) -> None:
        await self._save_goals_to_disk()
        logger.info("Cognitive engine shut down.")
        if self._llm:
            await self._llm.close()
