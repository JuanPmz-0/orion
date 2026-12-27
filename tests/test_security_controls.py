"""Regression tests for the execution security boundary."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from config.settings import AutonomyLevel, OrionSettings
from security.security_manager import Decision, SecurityManager


class SecurityGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        settings = OrionSettings()
        settings.security.autonomy_level = AutonomyLevel.ADVANCED
        settings.security.audit_log_path = Path(self.temp_dir.name) / "audit.jsonl"
        self.security = SecurityManager(settings)
        await self.security.initialize()

    async def asyncTearDown(self) -> None:
        await self.security.shutdown()
        self.temp_dir.cleanup()

    async def test_unregistered_tool_is_blocked(self) -> None:
        verdict = await self.security.gate(
            "plugin.unreviewed", {}, risk_level="safe", tool_known=False
        )
        self.assertEqual(verdict.decision, Decision.BLOCK)

    async def test_explicit_confirmation_is_not_bypassed_by_advanced_mode(self) -> None:
        verdict = await self.security.gate(
            "sales.send_batch",
            {},
            risk_level="medium",
            tool_known=True,
        )
        self.assertEqual(verdict.decision, Decision.CONFIRM)

    async def test_privilege_escalation_is_blocked_before_risk_decision(self) -> None:
        verdict = await self.security.gate(
            "system.run_command",
            {"command": "sudo whoami"},
            risk_level="high",
            tool_known=True,
        )
        self.assertEqual(verdict.decision, Decision.BLOCK)

    async def test_circuit_breaker_requires_confirmation_after_limit(self) -> None:
        self.security._config.max_consecutive_auto_actions = 1
        first = await self.security.gate(
            "system.echo", {"message": "one"}, risk_level="safe", tool_known=True
        )
        second = await self.security.gate(
            "system.echo", {"message": "two"}, risk_level="safe", tool_known=True
        )
        self.assertEqual(first.decision, Decision.ALLOW)
        self.assertEqual(second.decision, Decision.CONFIRM)

    async def test_blocked_action_is_recorded_in_audit_log(self) -> None:
        await self.security.gate("plugin.unreviewed", {}, tool_known=False)
        audit_text = self.security._config.audit_log_path.read_text(encoding="utf-8")
        self.assertIn('"decision": "block"', audit_text)
        self.assertIn('"reason": "tool_not_registered"', audit_text)
