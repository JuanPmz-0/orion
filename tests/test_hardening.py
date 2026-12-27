"""Testes das correções de segurança e empacotamento da auditoria."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from api.net_guard import ensure_safe_bind, is_loopback, tokens_match
from api.ws.server import _extract_token
from config.settings import ApiConfig, OrionSettings
from security.security_manager import SecurityManager
from utils.logger import strip_code_fence

ROOT = Path(__file__).resolve().parents[1]


class SandboxPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.security = SecurityManager(OrionSettings())

    def test_dotdot_cannot_escape_sandbox(self) -> None:
        with self.assertRaises(PermissionError):
            self.security.sandbox_path("../../etc/passwd")

    def test_absolute_dotdot_cannot_escape_sandbox(self) -> None:
        with self.assertRaises(PermissionError):
            self.security.sandbox_path("/tmp/../../etc/shadow")

    def test_normal_path_stays_inside_sandbox(self) -> None:
        result = self.security.sandbox_path("/home/user/notas.txt")
        self.assertIn("orion_sandbox", result.parts)

    def test_symlink_cannot_escape_sandbox(self) -> None:
        root = Path(tempfile.gettempdir()) / "orion_sandbox"
        root.mkdir(exist_ok=True)
        link = root / "link_para_fora"
        if link.is_symlink():
            link.unlink()
        link.symlink_to(tempfile.gettempdir())
        try:
            with self.assertRaises(PermissionError):
                self.security.sandbox_path("link_para_fora/../fora.txt")
            with self.assertRaises(PermissionError):
                self.security.sandbox_path("link_para_fora/arquivo.txt")
        finally:
            link.unlink()


class ApiExposureTests(unittest.TestCase):
    def test_default_host_is_loopback(self) -> None:
        self.assertTrue(is_loopback(ApiConfig().host))

    def test_public_bind_without_token_is_refused(self) -> None:
        with self.assertRaises(RuntimeError):
            ensure_safe_bind("0.0.0.0", None)

    def test_public_bind_with_token_is_allowed(self) -> None:
        ensure_safe_bind("0.0.0.0", "segredo")

    def test_loopback_without_token_is_allowed(self) -> None:
        ensure_safe_bind("127.0.0.1", None)

    def test_token_comparison(self) -> None:
        self.assertTrue(tokens_match("abc", "abc"))
        self.assertFalse(tokens_match("abc", "abd"))
        self.assertFalse(tokens_match("abc", None))
        self.assertTrue(tokens_match(None, None))

    def test_ws_token_only_accepted_from_header_or_query(self) -> None:
        header = "GET /ws HTTP/1.1\r\nX-Orion-Token: abc\r\n\r\n"
        query = "GET /ws?token=abc HTTP/1.1\r\nHost: x\r\n\r\n"
        spoofed = "GET /ws HTTP/1.1\r\nUser-Agent: abc\r\n\r\n"
        self.assertEqual(_extract_token(header), "abc")
        self.assertEqual(_extract_token(query), "abc")
        self.assertEqual(_extract_token(spoofed), "")


class CodeFenceTests(unittest.TestCase):
    def test_strips_json_fence(self) -> None:
        self.assertEqual(strip_code_fence('```json\n{"a": 1}\n```'), '{"a": 1}')

    def test_does_not_eat_leading_characters(self) -> None:
        # O antigo lstrip("```json") removia "j", "s", "o", "n" do começo do texto.
        self.assertEqual(strip_code_fence("sonho de verão"), "sonho de verão")

    def test_plain_text_untouched(self) -> None:
        self.assertEqual(strip_code_fence("  {} "), "{}")


class PackagingTests(unittest.TestCase):
    def test_every_package_dir_has_init(self) -> None:
        skip = {"tests", "data", "logs", ".pytest_cache", ".ruff_cache", "__pycache__"}
        missing = []
        for py in ROOT.rglob("*.py"):
            rel = py.relative_to(ROOT)
            if rel.parts[0] in skip or len(rel.parts) == 1:
                continue
            d = py.parent
            if not (d / "__init__.py").exists():
                missing.append(str(d.relative_to(ROOT)))
        self.assertEqual(sorted(set(missing)), [])


if __name__ == "__main__":
    unittest.main()
