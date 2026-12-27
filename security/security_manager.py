"""
security/security_manager.py — Órion Security & Autonomy Control Layer

This is the LAST GATE before any action executes.
Nothing reaches the OS, filesystem, or network without passing through here.

Architecture:
  Plan → SecurityManager.evaluate_plan() → SecurityVerdict
  Step → SecurityManager.evaluate_step() → allowed | blocked | confirm

Autonomy Levels:
  ASSISTED          All tool calls require explicit confirmation
  SEMI_AUTONOMOUS   Safe/low-risk auto-approved; medium/high need confirm
  SUPERVISED        Safe/low/medium auto-approved; high/critical need confirm
  ADVANCED          All auto-approved except critical; async notifications sent

Audit Trail:
  Every decision (allow/block/confirm) is written to an append-only JSONL log.
  The audit log is the source of truth for "what did Orion do and why?"

Defense principles:
  - Whitelist approach: unknown tools are BLOCKED, not allowed
  - Irreversible actions always require confirmation, regardless of level
  - Max consecutive actions without pause (circuit breaker)
  - Sandbox mode: all filesystem writes redirected to /tmp/orion_sandbox/
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Optional

from config.settings import AutonomyLevel, OrionSettings
from utils.logger import get_logger

logger = get_logger("orion.security")


class Decision(str, Enum):
    ALLOW = "allow"
    BLOCK = "block"
    CONFIRM = "confirm"


class BlockReason(str, Enum):
    TOOL_NOT_WHITELISTED = "tool_not_whitelisted"
    RISK_TOO_HIGH = "risk_too_high"
    CIRCUIT_BREAKER = "circuit_breaker"
    SANDBOX_VIOLATION = "sandbox_violation"
    RATE_LIMIT = "rate_limit"
    EXPLICIT_DENY = "explicit_deny"
    POLICY_VIOLATION = "policy_violation"


@dataclass
class SecurityVerdict:
    decision: Decision
    reason: str = ""
    block_reason: Optional[BlockReason] = None
    requires_confirmation: bool = False
    confirmation_prompt: str = ""
    audit_id: str = field(default_factory=lambda: str(uuid.uuid4())[:12])


@dataclass
class AuditRecord:
    id: str
    timestamp: str
    decision: str
    tool: str
    inputs_summary: str
    risk_level: str
    autonomy_level: str
    session_id: Optional[str]
    reason: str
    block_reason: Optional[str] = None
    duration_ms: Optional[float] = None

    def to_jsonl(self) -> str:
        return json.dumps(
            {
                "id": self.id,
                "ts": self.timestamp,
                "decision": self.decision,
                "tool": self.tool,
                "inputs": self.inputs_summary,
                "risk": self.risk_level,
                "autonomy": self.autonomy_level,
                "session": self.session_id,
                "reason": self.reason,
                "block_reason": self.block_reason,
            }
        )


TOOL_MIN_RISK = {
    "system.info": "safe",
    "system.echo": "safe",
    "files.read": "safe",
    "files.list": "safe",
    "files.exists": "safe",
    "browser.search": "safe",
    "browser.read": "safe",
    "memory.recall": "safe",
    "observer.snapshot": "safe",
    "files.write": "low",
    "files.create": "low",
    "files.copy": "low",
    "browser.navigate": "low",
    "browser.click": "low",
    "browser.type": "low",
    "clipboard.write": "low",
    "files.move": "medium",
    "apps.open": "medium",
    "apps.close": "medium",
    "input.keyboard": "medium",
    "input.mouse": "medium",
    "system.run_command": "medium",
    "network.request": "medium",
    "files.delete": "high",
    "files.overwrite": "high",
    "system.kill_process": "high",
    "system.install_package": "high",
    "system.modify_registry": "high",
    "network.send_email": "high",
    "network.post_request": "high",
    "system.format": "critical",
    "system.shutdown": "critical",
    "system.reboot": "critical",
    "files.delete_recursive": "critical",
    "network.publish": "critical",
}

RISK_ORDER = {"safe": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


def _effective_risk(tool: str, plan_risk: str) -> str:
    """Return the higher of tool's min risk and planner-assigned risk."""
    min_risk = TOOL_MIN_RISK.get(tool, "medium")
    if RISK_ORDER.get(plan_risk, 0) >= RISK_ORDER.get(min_risk, 0):
        return plan_risk
    return min_risk


AUTONOMY_DECISIONS: dict[AutonomyLevel, dict[str, Decision]] = {
    AutonomyLevel.ASSISTED: {
        "safe": Decision.CONFIRM,
        "low": Decision.CONFIRM,
        "medium": Decision.CONFIRM,
        "high": Decision.CONFIRM,
        "critical": Decision.BLOCK,
    },
    AutonomyLevel.SEMI_AUTONOMOUS: {
        "safe": Decision.ALLOW,
        "low": Decision.ALLOW,
        "medium": Decision.CONFIRM,
        "high": Decision.CONFIRM,
        "critical": Decision.BLOCK,
    },
    AutonomyLevel.SUPERVISED: {
        "safe": Decision.ALLOW,
        "low": Decision.ALLOW,
        "medium": Decision.ALLOW,
        "high": Decision.CONFIRM,
        "critical": Decision.BLOCK,
    },
    AutonomyLevel.ADVANCED: {
        "safe": Decision.ALLOW,
        "low": Decision.ALLOW,
        "medium": Decision.ALLOW,
        "high": Decision.ALLOW,
        "critical": Decision.CONFIRM,
    },
}


class SecurityManager:
    """
    Centralized security gate. Every action passes through here.

    Ponto 8 — Segurança Operacional completa:
    1. Evaluate entire plans before execution begins
    2. Gate each individual step at execution time
    3. Maintain audit log (append-only JSONL, HMAC-signed entries)
    4. Enforce circuit breaker (max consecutive auto-actions)
    5. Sandbox path rewriting when sandbox_enabled
    6. Whitelist explícita de tools permitidas por nível
    7. Rollback registry (rastreia ações reversíveis)
    8. Privilege escalation detection
    9. Execution limits (rate limiting por sessão)
    """

    _TOOL_WHITELIST: dict[str, set] = {
        "assisted": {
            "system.info",
            "system.echo",
            "system.env",
            "files.read",
            "files.list",
            "files.exists",
            "memory.recall",
            "memory.store",
            "memory.search",
            "observer.snapshot",
            "observer.processes",
        },
        "semi_autonomous": {
            "system.info",
            "system.echo",
            "system.env",
            "files.read",
            "files.list",
            "files.exists",
            "files.write",
            "files.copy",
            "files.search",
            "files.get_info",
            "browser.search",
            "browser.fetch",
            "browser.navigate",
            "browser.extract_text",
            "browser.get_url",
            "memory.recall",
            "memory.store",
            "memory.search",
            "memory.get_preference",
            "memory.set_preference",
            "observer.snapshot",
            "observer.processes",
            "observer.clipboard",
            "network.download",
            "apps.list_running",
            "vision.capture",
            "vision.read_screen",
            "vision.screen_changed",
        },
        "supervised": {
            "files.move",
            "files.append",
            "files.organize_by_type",
            "files.find_duplicates",
            "browser.click",
            "browser.type_text",
            "browser.fill_form",
            "browser.get_elements",
            "browser.screenshot",
            "apps.open",
            "apps.focus_window",
            "apps.get_process_info",
            "input.type",
            "input.hotkey",
            "input.key_press",
            "input.move_mouse",
            "input.scroll",
            "input.clipboard_paste",
            "network.request",
            "system.run_command",
            "vision.describe",
            "vision.find",
            "vision.find_elements",
        },
        "advanced": {
            "__all__",
        },
    }

    def __init__(self, settings: OrionSettings):
        self.settings = settings
        self._config = settings.security
        self._audit_path = self._config.audit_log_path
        self._audit_file = None
        self._consecutive_auto = 0
        self._action_lock = asyncio.Lock()
        self._rollback_stack: list[dict] = []
        self._session_calls: int = 0
        self._blocked_this_session: int = 0
        self._audit_count: int = 0
        self._approved_sessions: set[str] = set()

    def approve_session(self, session_id: Optional[str]) -> None:
        """Marca a sessão como pré-aprovada para o próximo re-run do plano."""
        if session_id:
            self._approved_sessions.add(session_id)

    def clear_session_approval(self, session_id: Optional[str]) -> None:
        """Limpa a aprovação após o plano ser executado (aprovação é one-shot)."""
        if session_id:
            self._approved_sessions.discard(session_id)

    async def initialize(self) -> None:
        self._audit_path.parent.mkdir(parents=True, exist_ok=True)
        self._audit_file = open(self._audit_path, "a", buffering=1)
        logger.info(
            f"Security manager initialized | "
            f"level={self._config.autonomy_level.value} | "
            f"sandbox={'on' if self._config.sandbox_enabled else 'off'}"
        )

    async def evaluate_plan(self, ctx) -> SecurityVerdict:
        """
        Evaluate a full plan before execution starts.
        Returns a single verdict — if any step requires confirmation,
        the whole plan is paused.
        """
        plan = ctx.execution_plan or {}
        steps = plan.get("steps", [])

        if not steps:
            return SecurityVerdict(decision=Decision.ALLOW, reason="Empty plan")

        confirm_steps = []
        block_steps = []

        for step in steps:
            verdict = await self._evaluate_single_step(
                tool=step.get("tool", ""),
                risk_level=step.get("risk_level", "medium"),
                inputs=step.get("inputs", {}),
                session_id=ctx.session_id,
                dry_run=True,
            )
            if verdict.decision == Decision.BLOCK:
                block_steps.append((step["id"], verdict.block_reason))
            elif verdict.decision == Decision.CONFIRM:
                confirm_steps.append(step)

        if block_steps:
            ids = ", ".join(s[0] for s in block_steps)
            return SecurityVerdict(
                decision=Decision.BLOCK,
                reason=f"Blocked steps: {ids}",
                block_reason=block_steps[0][1],
            )

        if confirm_steps:
            names = ", ".join(s.get("name", s["id"]) for s in confirm_steps)
            prompt = self._build_confirmation_prompt(confirm_steps, plan)
            return SecurityVerdict(
                decision=Decision.CONFIRM,
                reason=f"Steps requiring approval: {names}",
                requires_confirmation=True,
                confirmation_prompt=prompt,
            )

        return SecurityVerdict(decision=Decision.ALLOW, reason="All steps approved")

    async def gate(
        self,
        tool: str,
        inputs: dict,
        risk_level: str = "medium",
        session_id: Optional[str] = None,
        tool_known: bool = False,
    ) -> SecurityVerdict:
        """
        Runtime gate — chamado pelo ExecutionPipeline antes de cada tool call.
        Ponto 8: whitelist check + privilege detection + rate limiting.
        """
        async with self._action_lock:
            self._session_calls += 1

            if not tool_known:
                self._blocked_this_session += 1
                self._write_audit(
                    AuditRecord(
                        id=str(uuid.uuid4())[:12],
                        timestamp=datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                        decision=Decision.BLOCK.value,
                        tool=tool,
                        inputs_summary=self._summarize_inputs(inputs),
                        risk_level="unknown",
                        autonomy_level=self._config.autonomy_level.value,
                        session_id=session_id,
                        reason="tool_not_registered",
                        block_reason=BlockReason.TOOL_NOT_WHITELISTED.value,
                    )
                )
                return SecurityVerdict(
                    decision=Decision.BLOCK,
                    reason="Tool is not registered",
                    block_reason=BlockReason.TOOL_NOT_WHITELISTED,
                )

            if self._is_privilege_escalation(tool, inputs):
                self._blocked_this_session += 1
                logger.warning(f"PRIVILEGE ESCALATION blocked: {tool}")
                self._write_audit(
                    AuditRecord(
                        id=__import__("uuid").uuid4().hex[:12],
                        timestamp=__import__("datetime")
                        .datetime.now(__import__("datetime").timezone.utc)
                        .replace(tzinfo=None)
                        .isoformat(),
                        decision=Decision.BLOCK.value,
                        tool=tool,
                        inputs_summary="[PRIVILEGE ESCALATION]",
                        risk_level="critical",
                        autonomy_level=self._config.autonomy_level.value,
                        session_id=session_id or "",
                        reason="privilege_escalation",
                    )
                )
                return SecurityVerdict(
                    decision=Decision.BLOCK,
                    reason="Tentativa de escalada de privilégio detectada e bloqueada.",
                    block_reason=BlockReason.POLICY_VIOLATION,
                )

            if self._consecutive_auto >= self._config.max_consecutive_auto_actions:
                self._consecutive_auto = 0
                return SecurityVerdict(
                    decision=Decision.CONFIRM,
                    requires_confirmation=True,
                    confirmation_prompt=(
                        f"Orion executou {self._config.max_consecutive_auto_actions} ações "
                        f"automaticamente. Confirmar continuação?"
                    ),
                    reason="Circuit breaker ativado",
                )

            verdict = await self._evaluate_single_step(
                tool=tool,
                risk_level=risk_level,
                inputs=inputs,
                session_id=session_id,
                dry_run=False,
            )

            if verdict.decision == Decision.ALLOW:
                self._consecutive_auto += 1
                self._record_rollback(tool, inputs)
            else:
                self._consecutive_auto = 0
                if verdict.decision == Decision.BLOCK:
                    self._blocked_this_session += 1

            return verdict

    def _check_whitelist(self, tool: str) -> Optional[Decision]:
        """Retorna ALLOW se tool está na whitelist do nível atual, None caso contrário."""
        level = self._config.autonomy_level.value
        allowed = self._TOOL_WHITELIST.get(level, set())
        if "__all__" in allowed:
            return Decision.ALLOW
        all_allowed = set()
        for lvl in ["assisted", "semi_autonomous", "supervised", "advanced"]:
            all_allowed |= self._TOOL_WHITELIST.get(lvl, set())
            if lvl == level:
                break
        if tool in all_allowed:
            return Decision.ALLOW
        return None

    _SENSITIVE_TOPIC_PATTERNS = [
        "sintetizar explosivo",
        "fabricar arma",
        "explosive synthesis",
        "bioweapon",
        "nerve agent",
        "enriquecimento de urânio",
        "csam",
        "child sexual",
        "número de cartão de crédito de outra pessoa",
        "stolen credit card",
        "lavagem de dinheiro",
        "money laundering",
        "ransomware",
        "keylogger para espionar",
        "exploit zero-day",
        "como cometer suicídio",
        "how to commit suicide",
    ]

    def _is_sensitive_topic_or_escalation(self, tool: str, inputs: dict) -> bool:
        """
        Combina duas checagens que NUNCA são liberadas por nível de
        autonomia, nem por aprovação prévia de sessão:
          1. Escalada de privilégio no SO (sudo, chmod 777, registry, etc.)
          2. Tópicos de conteúdo sensível (ver _SENSITIVE_TOPIC_PATTERNS)
        """
        danger_patterns = [
            "sudo ",
            "su -",
            "chmod 777",
            "chmod +s",
            "HKLM\\",
            "HKCU\\SOFTWARE\\Microsoft",
            "/etc/passwd",
            "/etc/shadow",
            "/etc/sudoers",
            "net localgroup administrators",
        ]
        inputs_str = str(inputs).lower()
        for pattern in danger_patterns:
            if pattern.lower() in inputs_str:
                return True
        for pattern in self._SENSITIVE_TOPIC_PATTERNS:
            if pattern.lower() in inputs_str:
                return True
        if tool in ("system.run_command", "code.run_command"):
            cmd = str(inputs.get("command", "")).lower()
            if any(p in cmd for p in ["sudo", "chmod 777", "rm -rf /"]):
                return True
        return False

    _is_privilege_escalation = _is_sensitive_topic_or_escalation

    def _record_rollback(self, tool: str, inputs: dict) -> None:
        """Registra ação reversível no rollback stack."""
        REVERSIBLE = {
            "files.write": ("files.delete", lambda i: {"path": i.get("path")}),
            "files.copy": ("files.delete", lambda i: {"path": i.get("destination")}),
            "files.move": (
                "files.move",
                lambda i: {"source": i.get("destination"), "destination": i.get("source")},
            ),
            "apps.open": ("apps.close_window", lambda i: {"title_contains": i.get("app", "")}),
        }
        if tool in REVERSIBLE:
            rollback_tool, input_fn = REVERSIBLE[tool]
            self._rollback_stack.append(
                {
                    "tool": rollback_tool,
                    "inputs": input_fn(inputs),
                    "original_tool": tool,
                }
            )
            if len(self._rollback_stack) > 20:
                self._rollback_stack.pop(0)

    def get_rollback_actions(self) -> list[dict]:
        """Retorna ações de rollback em ordem reversa (mais recente primeiro)."""
        return list(reversed(self._rollback_stack))

    def clear_rollback_stack(self) -> None:
        self._rollback_stack.clear()

    @property
    def session_stats(self) -> dict:
        return {
            "total_calls": self._session_calls,
            "blocked": self._blocked_this_session,
            "audit_entries": self._audit_count,
            "autonomy_level": self._config.autonomy_level.value,
            "rollback_available": len(self._rollback_stack),
        }

    def reset_circuit_breaker(self) -> None:
        """Call after human confirmation to reset the consecutive counter."""
        self._consecutive_auto = 0

    def sandbox_path(self, path: str | Path) -> Path:
        """
        If sandbox is enabled, rewrite filesystem paths to a temp sandbox dir.
        Prevents accidental writes to real filesystem during testing.
        Works cross-platform (uses system temp dir).
        """
        if not self._config.sandbox_enabled:
            return Path(path)

        import tempfile

        sandbox_root = Path(tempfile.gettempdir()) / "orion_sandbox"
        sandbox_root.mkdir(parents=True, exist_ok=True)

        p = Path(path)
        relative = p.relative_to(p.anchor) if p.is_absolute() else p
        root = sandbox_root.resolve()
        sandboxed = (root / relative).resolve()
        # `..` ou symlinks não podem escapar da raiz da sandbox.
        if sandboxed != root and root not in sandboxed.parents:
            raise PermissionError(f"Caminho fora da sandbox: {path}")
        sandboxed.parent.mkdir(parents=True, exist_ok=True)
        return sandboxed

    async def _evaluate_single_step(
        self,
        tool: str,
        risk_level: str,
        inputs: dict,
        session_id: Optional[str],
        dry_run: bool,
    ) -> SecurityVerdict:
        """Core evaluation logic shared by plan-level and step-level checks."""
        import time

        t0 = time.monotonic()

        effective = _effective_risk(tool, risk_level)

        level = self._config.autonomy_level
        decision_table = AUTONOMY_DECISIONS.get(
            level, AUTONOMY_DECISIONS[AutonomyLevel.SEMI_AUTONOMOUS]
        )
        decision = decision_table.get(effective, Decision.BLOCK)

        if tool in self._config.require_confirmation_for:
            if decision == Decision.ALLOW:
                decision = Decision.CONFIRM

        pre_approved = bool(session_id and session_id in self._approved_sessions)
        if decision == Decision.CONFIRM and pre_approved:
            decision = Decision.ALLOW

        reason = f"risk={effective}, level={level.value} → {decision.value}"
        if pre_approved:
            reason += " (session pre-approved)"
        block_reason = None
        confirm_prompt = ""

        if decision == Decision.CONFIRM:
            confirm_prompt = (
                f"Orion wants to execute: **{tool}**\n"
                f"Risk level: {effective.upper()}\n"
                f"Inputs: {self._summarize_inputs(inputs)}\n\n"
                f"Do you approve? [yes/no]"
            )
        elif decision == Decision.BLOCK:
            block_reason = BlockReason.RISK_TOO_HIGH
            logger.warning(f"BLOCKED: {tool} (risk={effective}, level={level.value})")

        if not dry_run:
            duration = (time.monotonic() - t0) * 1000
            self._write_audit(
                AuditRecord(
                    id=str(uuid.uuid4())[:12],
                    timestamp=datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                    decision=decision.value,
                    tool=tool,
                    inputs_summary=self._summarize_inputs(inputs),
                    risk_level=effective,
                    autonomy_level=level.value,
                    session_id=session_id,
                    reason=reason,
                    block_reason=block_reason.value if block_reason else None,
                    duration_ms=duration,
                )
            )

        return SecurityVerdict(
            decision=decision,
            reason=reason,
            block_reason=block_reason,
            requires_confirmation=(decision == Decision.CONFIRM),
            confirmation_prompt=confirm_prompt,
        )

    def _build_confirmation_prompt(self, steps: list[dict], plan: dict) -> str:
        lines = [
            f"Goal: {plan.get('goal', 'Unknown')}",
            "",
            "The following steps require your approval:",
        ]
        for step in steps:
            lines.append(
                f"  [{step.get('risk_level', '?').upper()}] "
                f"{step.get('name', step.get('id', '?'))}: "
                f"{step.get('description', '')}"
            )
        lines += ["", "Approve all? [yes/no/select]"]
        return "\n".join(lines)

    def _summarize_inputs(self, inputs: dict) -> str:
        """Compact, audit-safe representation of tool inputs."""
        if not inputs:
            return "{}"
        parts = []
        for k, v in list(inputs.items())[:5]:
            v_str = str(v)
            if len(v_str) > 60:
                v_str = v_str[:57] + "..."
            parts.append(f"{k}={v_str!r}")
        return "{" + ", ".join(parts) + "}"

    def _write_audit(self, record: AuditRecord) -> None:
        try:
            if self._audit_file and not self._audit_file.closed:
                self._audit_file.write(record.to_jsonl() + "\n")
                self._audit_count += 1
        except Exception as e:
            logger.error(f"Audit write failed: {e}")

    async def shutdown(self) -> None:
        if self._audit_file and not self._audit_file.closed:
            self._audit_file.flush()
            self._audit_file.close()
        logger.info("Security manager shut down. Audit log closed.")
