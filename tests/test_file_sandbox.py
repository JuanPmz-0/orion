"""Regression tests for sandboxed file mutations."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from tools.tool_registry import ToolRegistry


class _SandboxSecurity:
    def __init__(self, root: Path) -> None:
        self.root = root

    def sandbox_path(self, path: Path) -> Path:
        return self.root / path.name


class FileSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        ToolRegistry._instance = None
        self.registry = ToolRegistry.instance()
        asyncio.run(self.registry.initialize())
        self.temp_dir = tempfile.TemporaryDirectory()
        self.registry.inject(security=_SandboxSecurity(Path(self.temp_dir.name)))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()
        ToolRegistry._instance = None

    def test_write_is_redirected_to_sandbox(self) -> None:
        requested = Path(self.temp_dir.name).parent / "outside.txt"
        result = asyncio.run(
            self.registry.call("files.write", {"path": str(requested), "content": "safe"})
        )
        self.assertFalse(requested.exists())
        self.assertEqual((Path(self.temp_dir.name) / "outside.txt").read_text(), "safe")
        self.assertEqual(Path(result["path"]).parent, Path(self.temp_dir.name))

    def test_append_is_redirected_to_sandbox(self) -> None:
        requested = Path(self.temp_dir.name).parent / "outside.log"
        asyncio.run(self.registry.call("files.write", {"path": str(requested), "content": "a"}))
        asyncio.run(self.registry.call("files.append", {"path": str(requested), "content": "b"}))
        self.assertFalse(requested.exists())
        self.assertEqual((Path(self.temp_dir.name) / "outside.log").read_text(), "ab")

    def test_delete_cannot_remove_file_outside_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as outside_dir:
            requested = Path(outside_dir) / "important.txt"
            requested.write_text("keep", encoding="utf-8")
            sandbox_file = Path(self.temp_dir.name) / "important.txt"
            sandbox_file.write_text("remove", encoding="utf-8")
            asyncio.run(self.registry.call("files.delete", {"path": str(requested)}))
            self.assertTrue(requested.exists())
            self.assertFalse(sandbox_file.exists())
