"""Testes da política de execução de comandos."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from config.settings import AutonomyLevel, OrionSettings
from security.command_policy import CommandNotAllowed, CommandPolicy, is_secret_name, scrub_env


def run(coro):
    return asyncio.run(coro)


class ParseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = CommandPolicy()

    def test_allowed_command_parses(self) -> None:
        self.assertEqual(self.policy.parse("git status -s"), ["git", "status", "-s"])

    def test_unknown_executable_is_refused(self) -> None:
        for cmd in ("curl http://x", "rm -rf x", "sudo ls", "bash -c ls", "nc -l 1"):
            with self.assertRaises(CommandNotAllowed, msg=cmd):
                self.policy.parse(cmd)

    def test_shell_metacharacters_are_refused(self) -> None:
        for cmd in (
            "ls; rm x",
            "ls | sh",
            "ls && id",
            "echo $(id)",
            "echo `id`",
            "cat < /etc/hosts",
            "echo hi > f",
            "ls\nid",
        ):
            with self.assertRaises(CommandNotAllowed, msg=cmd):
                self.policy.parse(cmd)

    def test_path_in_executable_is_refused(self) -> None:
        with self.assertRaises(CommandNotAllowed):
            self.policy.parse("/tmp/evil/git status")

    def test_empty_command_is_refused(self) -> None:
        with self.assertRaises(CommandNotAllowed):
            self.policy.parse("   ")


class WorkspaceTests(unittest.TestCase):
    def test_cwd_outside_workspace_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as ws:
            policy = CommandPolicy(workspace=Path(ws))
            with self.assertRaises(CommandNotAllowed):
                policy.check_cwd("/etc")
            with self.assertRaises(CommandNotAllowed):
                policy.check_cwd(Path(ws) / "..")

    def test_cwd_inside_workspace_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as ws:
            sub = Path(ws) / "proj"
            sub.mkdir()
            policy = CommandPolicy(workspace=Path(ws))
            self.assertEqual(policy.check_cwd(sub), sub.resolve())


class EnvScrubTests(unittest.TestCase):
    def test_secret_names_detected(self) -> None:
        for name in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "DB_PASSWORD", "AWS_SECRET_ACCESS_KEY"):
            self.assertTrue(is_secret_name(name), name)
        self.assertFalse(is_secret_name("PATH"))

    def test_scrub_env_removes_secrets(self) -> None:
        cleaned = scrub_env({"PATH": "/bin", "OPENAI_API_KEY": "sk-x", "HOME": "/h"})
        self.assertEqual(cleaned, {"PATH": "/bin", "HOME": "/h"})

    def test_subprocess_does_not_see_secrets(self) -> None:
        os.environ["ORION_TEST_API_KEY"] = "vazou"
        try:
            with tempfile.TemporaryDirectory() as ws:
                (Path(ws) / "e.py").write_text(
                    "import os\nprint(os.environ.get('ORION_TEST_API_KEY'))\n"
                )
                res = run(CommandPolicy(workspace=Path(ws)).run("python3 e.py", cwd=ws))
            self.assertEqual(res["stdout"], "None")
        finally:
            del os.environ["ORION_TEST_API_KEY"]


@unittest.skipUnless(os.name == "posix", "limites POSIX")
class ExecutionTests(unittest.TestCase):
    def test_runs_allowed_command(self) -> None:
        with tempfile.TemporaryDirectory() as ws:
            res = run(CommandPolicy(workspace=Path(ws)).run("echo oi", cwd=ws))
        self.assertTrue(res["success"])
        self.assertEqual(res["stdout"], "oi")

    def test_timeout_kills_process(self) -> None:
        with tempfile.TemporaryDirectory() as ws:
            (Path(ws) / "s.py").write_text("import time\ntime.sleep(30)\n")
            res = run(CommandPolicy(workspace=Path(ws)).run("python3 s.py", cwd=ws, timeout=1))
        self.assertTrue(res.get("timed_out"))

    def test_output_is_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as ws:
            (Path(ws) / "b.py").write_text("print('x' * 5000)\n")
            res = run(
                CommandPolicy(workspace=Path(ws), max_output_bytes=100).run("python3 b.py", cwd=ws)
            )
        self.assertLessEqual(len(res["stdout"]), 100)
        self.assertTrue(res["truncated"])


class DefaultsTests(unittest.TestCase):
    def test_default_autonomy_is_not_advanced(self) -> None:
        self.assertNotEqual(OrionSettings().security.autonomy_level, AutonomyLevel.ADVANCED)

    def test_shell_tools_require_confirmation_by_default(self) -> None:
        required = OrionSettings().security.require_confirmation_for
        for tool in ("system.run_command", "code.run_command", "files.delete"):
            self.assertIn(tool, required)

    def test_example_yaml_keeps_the_safe_defaults(self) -> None:
        root = Path(__file__).resolve().parents[1]
        loaded = OrionSettings.load(root / "config" / "orion.example.yaml").security
        self.assertEqual(loaded.autonomy_level, AutonomyLevel.SUPERVISED)
        self.assertFalse(loaded.allow_unrestricted_shell)
        self.assertIn("system.run_command", loaded.require_confirmation_for)

    def test_unrestricted_shell_is_opt_in(self) -> None:
        self.assertFalse(OrionSettings().security.allow_unrestricted_shell)

    def test_system_env_tool_hides_secrets(self) -> None:
        from tools.tool_registry import ToolRegistry

        os.environ["ORION_TEST_TOKEN"] = "vazou"
        try:
            ToolRegistry._instance = None
            reg = ToolRegistry.instance()
            run(reg.initialize())
            env = run(reg.call("system.env", {}))
            one = run(reg.call("system.env", {"key": "ORION_TEST_TOKEN"}))
        finally:
            del os.environ["ORION_TEST_TOKEN"]
            ToolRegistry._instance = None
        self.assertNotIn("ORION_TEST_TOKEN", env)
        self.assertIsNone(one)


if __name__ == "__main__":
    unittest.main()
