"""Tests for safe defaults and distributable project metadata."""

from __future__ import annotations

import tomllib
import unittest
from pathlib import Path

from config.settings import OrionSettings


ROOT = Path(__file__).resolve().parents[1]


class ConfigurationAndPackagingTests(unittest.TestCase):
    def test_observer_features_are_opt_in_by_default(self) -> None:
        observer = OrionSettings().observer
        self.assertFalse(observer.enable_ocr)
        self.assertFalse(observer.enable_process_monitoring)
        self.assertFalse(observer.enable_filesystem_watching)
        self.assertEqual(observer.watched_paths, [])

    def test_pyproject_declares_a_supported_build_backend_and_packages(self) -> None:
        metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(metadata["build-system"]["build-backend"], "setuptools.build_meta")
        self.assertIn("packages", metadata["tool"]["setuptools"])
        self.assertEqual(metadata["project"]["version"], "0.3.0")
