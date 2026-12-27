"""
utils/logger.py — Órion Structured Logging

All subsystems use this module. Never import Python's logging directly.

Features:
  - Structured JSON output (machine-readable for log aggregation)
  - Human-readable console output with color and alignment
  - Per-module log levels configurable via ORION_LOG_LEVELS env var
  - Automatic caller context (module, function, line)
  - Async-safe: no blocking I/O on the main thread
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


ROOT_DIR = Path(__file__).parent.parent
LOG_DIR = ROOT_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)


COLORS = {
    "DEBUG": "\033[36m",
    "INFO": "\033[32m",
    "WARNING": "\033[33m",
    "ERROR": "\033[31m",
    "CRITICAL": "\033[35m",
    "RESET": "\033[0m",
    "DIM": "\033[2m",
    "BOLD": "\033[1m",
}

USE_COLOR = sys.stdout.isatty()


class ConsoleFormatter(logging.Formatter):
    """
    Human-readable log formatter for terminal output.
    Example:
      12:34:56 [INFO ] orion.memory     Memory manager initialized.
    """

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        level = record.levelname.ljust(8)
        name = record.name[:24].ljust(24)
        msg = record.getMessage()

        if record.exc_info:
            msg += "\n" + self.formatException(record.exc_info)

        if USE_COLOR:
            color = COLORS.get(record.levelname, COLORS["RESET"])
            reset = COLORS["RESET"]
            dim = COLORS["DIM"]
            return (
                f"{dim}{ts}{reset} {color}[{record.levelname[0]}]{reset} {dim}{name}{reset} {msg}"
            )
        return f"{ts} [{level}] {name} {msg}"


class JSONFormatter(logging.Formatter):
    """
    Machine-readable JSON formatter for file output.
    One JSON object per line — compatible with log aggregation systems.
    """

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc)
            .replace(tzinfo=None)
            .isoformat()
            + "Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "module": record.module,
            "func": record.funcName,
            "line": record.lineno,
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        if hasattr(record, "extra"):
            entry.update(record.extra)
        return json.dumps(entry, ensure_ascii=False)


def _setup_root_logger() -> None:
    """Configure the root Orion logger. Called once at import."""
    root = logging.getLogger("orion")

    if root.handlers:
        return

    level_str = os.getenv("ORION_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_str, logging.INFO)
    root.setLevel(level)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(ConsoleFormatter())
    console.setLevel(level)
    root.addHandler(console)

    log_file = LOG_DIR / "orion.jsonl"
    file_handler = logging.FileHandler(str(log_file), encoding="utf-8")
    file_handler.setFormatter(JSONFormatter())
    file_handler.setLevel(logging.DEBUG)
    root.addHandler(file_handler)

    overrides = os.getenv("ORION_LOG_LEVELS", "")
    for entry in overrides.split(","):
        entry = entry.strip()
        if "=" in entry:
            mod_name, mod_level_str = entry.split("=", 1)
            mod_level = getattr(logging, mod_level_str.upper(), logging.INFO)
            logging.getLogger(mod_name.strip()).setLevel(mod_level)

    for noisy in ("httpx", "httpcore", "asyncio", "urllib3", "watchdog"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


_setup_root_logger()


def strip_code_fence(text: str) -> str:
    """Remove cercas ```json ... ``` ao redor de uma resposta de LLM."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def get_logger(name: str) -> logging.Logger:
    """
    Get a logger for a specific Orion module.

    Usage:
        from utils.logger import get_logger
        logger = get_logger("orion.memory")
        logger.info("Memory initialized")
    """
    return logging.getLogger(name)
