"""
tools/tool_registry.py — Órion Tool Registry & Dispatcher

The registry is the bridge between the cognitive layer (which speaks in
abstract tool names like "files.read") and the real world.

Architecture:
  ToolRegistry (singleton) → ToolDefinition → ToolHandler (async callable)

Design:
  - Singleton pattern — one registry, all tools registered at boot
  - Tools are namespaced: "category.action" (e.g. "files.read", "browser.search")
  - Each tool declares: inputs schema, output type, risk level, description
  - Tools are discovered via decorator registration — zero imports in the engine
  - Third-party tools can be registered at runtime (plugin architecture)

Built-in tool categories:
  system.*     — OS-level operations (info, run command, environment)
  files.*      — Filesystem CRUD (read, write, list, search, copy, move, delete)
  browser.*    — Web operations (search, navigate, extract, click, type)
  input.*      — Keyboard/mouse control (type, click, hotkey, drag)
  apps.*       — Application management (open, close, focus, screenshot)
  memory.*     — Memory operations (recall, store, search)
  network.*    — Network operations (HTTP requests, download, check)
  observer.*   — Environment observations (screenshot, processes, clipboard)
"""

from __future__ import annotations

import asyncio
import difflib
import platform
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from utils.logger import get_logger

logger = get_logger("orion.tools")


@dataclass
class ToolDefinition:
    name: str
    description: str
    handler: Callable
    input_schema: dict = field(default_factory=dict)
    output_type: str = "any"
    risk_level: str = "safe"
    requires_confirmation: bool = False
    enabled: bool = True


class ToolRegistry:
    """
    Singleton tool registry. All tools live here.
    Subsystems never import tool handlers directly.
    After initialize(), call inject(memory, observer) to wire real handlers.
    """

    _instance: Optional["ToolRegistry"] = None

    def __init__(self):
        self._tools: dict[str, ToolDefinition] = {}
        self._memory = None
        self._observer = None
        self._security = None

    @classmethod
    def instance(cls) -> "ToolRegistry":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def initialize(self) -> None:
        """Register all built-in tools."""
        self._register_system_tools()
        self._register_file_tools()
        self._register_browser_tools()
        self._register_input_tools()
        self._register_app_tools()
        self._register_network_tools()
        self._register_memory_tools()
        self._register_observer_tools()
        logger.info(f"Tool registry initialized: {len(self._tools)} tools available")

    def inject(self, memory=None, observer=None, security=None) -> None:
        """
        Wire real MemoryManager and SystemObserver into tool handlers.
        Called from bootstrap AFTER all subsystems are initialized.
        Replaces stub handlers with real implementations in-place.
        """
        if memory is not None:
            self._memory = memory
            self._rewire_memory_tools(memory)
            logger.info("Tool registry: memory tools → MemoryManager")

        if observer is not None:
            self._observer = observer
            self._rewire_observer_tools(observer)
            logger.info("Tool registry: observer tools → SystemObserver")

        if security is not None:
            self._security = security
            logger.info("Tool registry: filesystem writes use sandbox policy")

    def _rewire_memory_tools(self, memory) -> None:
        """Replace stub memory handlers with real MemoryManager calls."""

        async def memory_recall(key: str) -> Any:
            val = memory.recall(key)
            if val is not None:
                return val
            results = await memory.search_relevant(key, k=1)
            return results[0].get("content") if results else None

        async def memory_store(key: str, value: Any, ttl: Optional[int] = None) -> dict:
            memory.remember(key, value, ttl)
            return {"stored": True, "key": key}

        async def memory_search(query: str, k: int = 5) -> list:
            results = await memory.search_relevant(query, k=k)
            return [
                {
                    "content": r.get("content", "")[:300],
                    "type": r.get("type", "episodic"),
                    "importance": r.get("importance", 0.5),
                }
                for r in results
            ]

        async def memory_get_preference(key: str) -> Any:
            return memory.get_preference(key)

        async def memory_set_preference(key: str, value: Any) -> dict:
            memory.set_preference(key, value)
            return {"saved": True, "key": key, "value": value}

        self._tools["memory.recall"].handler = memory_recall
        self._tools["memory.store"].handler = memory_store
        self._tools["memory.search"].handler = memory_search
        self.register(
            ToolDefinition(
                "memory.get_preference",
                "Lê preferência do usuário",
                memory_get_preference,
                risk_level="safe",
            )
        )
        self.register(
            ToolDefinition(
                "memory.set_preference",
                "Salva preferência do usuário",
                memory_set_preference,
                risk_level="safe",
            )
        )

    def _rewire_observer_tools(self, observer) -> None:
        """Replace stub observer handlers with real SystemObserver calls."""

        async def observer_snapshot() -> dict:
            snap = await observer.snapshot()
            if hasattr(snap, "to_dict"):
                return snap.to_dict()
            return {
                "os": getattr(snap, "os_name", ""),
                "cpu_percent": getattr(snap, "cpu_percent", None),
                "memory_percent": getattr(snap, "memory_percent", None),
                "active_window": getattr(snap, "active_window", None),
                "network_connected": getattr(snap, "network_connected", False),
                "summary": getattr(snap, "summary", ""),
            }

        async def observer_processes() -> list:
            return await observer.observe_processes()

        async def observer_clipboard() -> Optional[str]:
            return await observer.read_clipboard()

        async def observer_filesystem(path: str, recursive: bool = False) -> dict:
            return await observer.observe_filesystem(path, recursive)

        self._tools["observer.snapshot"].handler = observer_snapshot
        self._tools["observer.processes"].handler = observer_processes
        self.register(
            ToolDefinition(
                "observer.clipboard",
                "Lê conteúdo do clipboard",
                observer_clipboard,
                risk_level="safe",
            )
        )
        self.register(
            ToolDefinition(
                "observer.filesystem",
                "Inspeciona path no filesystem",
                observer_filesystem,
                risk_level="safe",
            )
        )

    def register(self, tool: ToolDefinition) -> None:
        self._tools[tool.name] = tool
        logger.debug(f"Tool registered: {tool.name}")

    def has(self, name: str) -> bool:
        return name in self._tools

    def get(self, name: str) -> Optional[ToolDefinition]:
        return self._tools.get(name)

    def suggest(self, name: str, n: int = 3) -> list[str]:
        """Fuzzy match: suggest closest registered tool names."""
        return difflib.get_close_matches(name, self._tools.keys(), n=n, cutoff=0.4)

    def summary(self) -> str:
        """Compact tool list for LLM prompts."""
        lines = []
        by_category: dict[str, list[str]] = {}
        for name, tool in self._tools.items():
            cat = name.split(".")[0]
            by_category.setdefault(cat, []).append(
                f"  {name}: {tool.description} [risk={tool.risk_level}]"
            )
        for cat, entries in sorted(by_category.items()):
            lines.append(f"\n[{cat.upper()}]")
            lines.extend(entries)
        return "\n".join(lines)

    async def call(self, name: str, inputs: dict) -> Any:
        """
        Dispatch a tool call. Raises ToolNotFoundError or ToolDisabledError.
        All exceptions from handlers propagate — executor handles retry logic.
        """
        tool = self._tools.get(name)
        if not tool:
            raise ToolNotFoundError(f"Tool not found: '{name}'. Available: {self.suggest(name)}")
        if not tool.enabled:
            raise ToolDisabledError(f"Tool disabled: '{name}'")

        logger.debug(f"Dispatching: {name}({list(inputs.keys())})")

        result = await tool.handler(**inputs)
        return result

    def _register_system_tools(self) -> None:

        async def system_info() -> dict:
            """Return comprehensive system information."""
            info = {
                "os": platform.system(),
                "os_version": platform.version(),
                "machine": platform.machine(),
                "python": sys.version,
                "hostname": platform.node(),
                "cwd": str(Path.cwd()),
                "home": str(Path.home()),
            }
            try:
                import psutil

                mem = psutil.virtual_memory()
                disk = psutil.disk_usage("/")
                info["memory_total_gb"] = round(mem.total / 1e9, 2)
                info["memory_used_pct"] = mem.percent
                info["disk_total_gb"] = round(disk.total / 1e9, 2)
                info["disk_free_gb"] = round(disk.free / 1e9, 2)
                info["cpu_cores"] = psutil.cpu_count()
            except ImportError:
                pass
            return info

        async def system_echo(message: str = "") -> str:
            """No-op tool. Returns message as-is. Used as safe fallback."""
            return message

        async def system_run_command(
            command: str,
            cwd: Optional[str] = None,
            timeout: int = 30,
            capture_output: bool = True,
        ) -> dict:
            """
            Execute a shell command. Returns stdout, stderr, returncode.
            WARNING: High-risk. Only allowed at SUPERVISED+ autonomy.
            """
            from security.command_policy import CommandNotAllowed, CommandPolicy

            sec_cfg = getattr(self._security, "_config", None)
            policy = (
                CommandPolicy.from_settings(sec_cfg) if sec_cfg is not None else CommandPolicy()
            )
            try:
                return await policy.run(command, cwd=cwd, timeout=timeout)
            except CommandNotAllowed as exc:
                return {
                    "stdout": "",
                    "stderr": str(exc),
                    "returncode": 126,
                    "success": False,
                    "blocked": True,
                }

        async def system_env(key: Optional[str] = None) -> Any:
            """Read environment variables."""
            import os

            from security.command_policy import is_secret_name

            if key:
                return None if is_secret_name(key) else os.environ.get(key)
            return {k: v for k, v in os.environ.items() if not is_secret_name(k)}

        self.register(
            ToolDefinition("system.info", "Get system info", system_info, risk_level="safe")
        )
        self.register(
            ToolDefinition("system.echo", "No-op / safe fallback", system_echo, risk_level="safe")
        )
        self.register(
            ToolDefinition(
                "system.run_command", "Execute shell command", system_run_command, risk_level="high"
            )
        )
        self.register(
            ToolDefinition(
                "system.env", "Read environment variables", system_env, risk_level="safe"
            )
        )

    def _register_file_tools(self) -> None:

        def writable_path(path: str) -> Path:
            """Resolve every mutation through the configured sandbox policy."""
            expanded = Path(path).expanduser()
            if self._security is not None:
                return self._security.sandbox_path(expanded)
            return expanded

        async def files_read(path: str, encoding: str = "utf-8") -> str:
            p = Path(path).expanduser()
            if not p.exists():
                raise FileNotFoundError(f"File not found: {path}")
            if not p.is_file():
                raise ValueError(f"Not a file: {path}")
            return p.read_text(encoding=encoding)

        async def files_write(path: str, content: str, encoding: str = "utf-8") -> dict:
            p = writable_path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding=encoding)
            return {"path": str(p), "bytes_written": len(content.encode(encoding))}

        async def files_append(path: str, content: str, encoding: str = "utf-8") -> dict:
            p = writable_path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding=encoding) as f:
                f.write(content)
            return {"path": str(p), "bytes_appended": len(content.encode(encoding))}

        async def files_list(
            path: str = ".",
            pattern: str = "*",
            recursive: bool = False,
        ) -> list[dict]:
            p = Path(path).expanduser()
            if not p.exists():
                raise FileNotFoundError(f"Directory not found: {path}")
            glob_fn = p.rglob if recursive else p.glob
            entries = []
            for item in sorted(glob_fn(pattern))[:200]:
                entries.append(
                    {
                        "name": item.name,
                        "path": str(item),
                        "type": "directory" if item.is_dir() else "file",
                        "size_bytes": item.stat().st_size if item.is_file() else None,
                    }
                )
            return entries

        async def files_exists(path: str) -> bool:
            return Path(path).expanduser().exists()

        async def files_delete(path: str) -> dict:
            p = writable_path(path)
            if not p.exists():
                return {"deleted": False, "reason": "not_found"}
            if p.is_dir():
                import shutil as _shutil

                _shutil.rmtree(p)
            else:
                p.unlink()
            return {"deleted": True, "path": str(p)}

        async def files_copy(source: str, destination: str) -> dict:
            import shutil as _shutil

            src = Path(source).expanduser()
            dst = writable_path(destination)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                _shutil.copytree(src, dst)
            else:
                _shutil.copy2(src, dst)
            return {"source": str(src), "destination": str(dst)}

        async def files_move(source: str, destination: str) -> dict:
            import shutil as _shutil

            src = writable_path(source)
            dst = writable_path(destination)
            dst.parent.mkdir(parents=True, exist_ok=True)
            _shutil.move(str(src), str(dst))
            return {"source": str(src), "destination": str(dst)}

        async def files_search(
            path: str,
            query: str,
            file_pattern: str = "*.txt",
            recursive: bool = True,
            max_results: int = 20,
        ) -> list[dict]:
            """Full-text search across files."""
            p = Path(path).expanduser()
            glob_fn = p.rglob if recursive else p.glob
            results = []
            for f in glob_fn(file_pattern):
                if f.is_file():
                    try:
                        content = f.read_text(errors="ignore")
                        if query.lower() in content.lower():
                            lines = [
                                (i + 1, line.strip())
                                for i, line in enumerate(content.splitlines())
                                if query.lower() in line.lower()
                            ]
                            results.append(
                                {
                                    "file": str(f),
                                    "matches": lines[:5],
                                }
                            )
                            if len(results) >= max_results:
                                break
                    except Exception:
                        pass
            return results

        self.register(
            ToolDefinition("files.read", "Read file content", files_read, risk_level="safe")
        )
        self.register(
            ToolDefinition("files.write", "Write content to file", files_write, risk_level="low")
        )
        self.register(
            ToolDefinition("files.append", "Append content to file", files_append, risk_level="low")
        )
        self.register(
            ToolDefinition("files.list", "List directory contents", files_list, risk_level="safe")
        )
        self.register(
            ToolDefinition("files.exists", "Check if path exists", files_exists, risk_level="safe")
        )
        self.register(
            ToolDefinition(
                "files.delete", "Delete file or directory", files_delete, risk_level="high"
            )
        )
        self.register(
            ToolDefinition("files.copy", "Copy file or directory", files_copy, risk_level="low")
        )
        self.register(
            ToolDefinition("files.move", "Move/rename file", files_move, risk_level="medium")
        )
        self.register(
            ToolDefinition(
                "files.search", "Full-text search in files", files_search, risk_level="safe"
            )
        )

    def _register_browser_tools(self) -> None:

        async def browser_search(query: str, engine: str = "duckduckgo") -> list[dict]:
            """Search the web and return results."""
            try:
                import httpx

                url = f"https://api.duckduckgo.com/?q={query}&format=json&no_html=1"
                async with httpx.AsyncClient(timeout=15) as client:
                    resp = await client.get(url)
                    data = resp.json()
                    results = []
                    for item in data.get("RelatedTopics", [])[:10]:
                        if isinstance(item, dict) and "Text" in item:
                            results.append(
                                {
                                    "title": item.get("Text", "")[:120],
                                    "url": item.get("FirstURL", ""),
                                }
                            )
                    return results
            except Exception as e:
                return [{"error": str(e)}]

        async def browser_fetch(url: str, timeout: int = 15) -> dict:
            """Fetch a URL and return page content."""
            try:
                import httpx

                async with httpx.AsyncClient(
                    timeout=timeout,
                    follow_redirects=True,
                    headers={"User-Agent": "Mozilla/5.0 Orion/0.1"},
                ) as client:
                    resp = await client.get(url)
                    return {
                        "url": str(resp.url),
                        "status_code": resp.status_code,
                        "content_type": resp.headers.get("content-type", ""),
                        "text": resp.text[:10_000],
                        "success": resp.is_success,
                    }
            except Exception as e:
                return {"url": url, "error": str(e), "success": False}

        async def browser_open(url: str) -> dict:
            """Open URL in the default browser."""
            import webbrowser

            opened = webbrowser.open(url)
            return {"url": url, "opened": opened}

        self.register(
            ToolDefinition("browser.search", "Search the web", browser_search, risk_level="safe")
        )
        self.register(
            ToolDefinition("browser.fetch", "Fetch a URL", browser_fetch, risk_level="safe")
        )
        self.register(
            ToolDefinition("browser.open", "Open URL in browser", browser_open, risk_level="low")
        )

    def _register_input_tools(self) -> None:

        async def input_type(text: str, interval: float = 0.05) -> dict:
            """Type text using keyboard simulation."""
            try:
                import pyautogui

                pyautogui.write(text, interval=interval)
                return {"typed": True, "chars": len(text)}
            except ImportError:
                return {"typed": False, "error": "pyautogui not installed"}

        async def input_hotkey(*keys: str) -> dict:
            """Press a keyboard hotkey combination."""
            try:
                import pyautogui

                pyautogui.hotkey(*keys)
                return {"pressed": True, "keys": list(keys)}
            except ImportError:
                return {"pressed": False, "error": "pyautogui not installed"}

        async def input_click(x: int, y: int, button: str = "left", clicks: int = 1) -> dict:
            """Click at screen coordinates."""
            try:
                import pyautogui

                pyautogui.click(x, y, button=button, clicks=clicks)
                return {"clicked": True, "x": x, "y": y}
            except ImportError:
                return {"clicked": False, "error": "pyautogui not installed"}

        self.register(
            ToolDefinition("input.type", "Type text via keyboard", input_type, risk_level="medium")
        )
        self.register(
            ToolDefinition(
                "input.hotkey", "Press keyboard hotkey", input_hotkey, risk_level="medium"
            )
        )
        self.register(
            ToolDefinition("input.click", "Click at coordinates", input_click, risk_level="medium")
        )

    def _register_app_tools(self) -> None:

        async def apps_open(app: str, args: list[str] = None) -> dict:
            """Open an application."""
            cmd = [app] + (args or [])
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                return {"opened": True, "app": app, "pid": proc.pid}
            except Exception as e:
                return {"opened": False, "app": app, "error": str(e)}

        async def apps_list_running() -> list[dict]:
            """List running applications."""
            try:
                import psutil

                apps = []
                for proc in psutil.process_iter(["pid", "name", "status"]):
                    try:
                        apps.append(proc.info)
                    except psutil.NoSuchProcess:
                        pass
                return apps[:50]
            except ImportError:
                return []

        self.register(
            ToolDefinition("apps.open", "Open an application", apps_open, risk_level="medium")
        )
        self.register(
            ToolDefinition(
                "apps.list_running", "List running apps", apps_list_running, risk_level="safe"
            )
        )

    def _register_network_tools(self) -> None:

        async def network_request(
            method: str,
            url: str,
            headers: dict = None,
            body: Any = None,
            timeout: int = 30,
        ) -> dict:
            """Make an HTTP request."""
            import httpx

            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.request(
                    method=method.upper(),
                    url=url,
                    headers=headers or {},
                    json=body if isinstance(body, (dict, list)) else None,
                    content=body if isinstance(body, (str, bytes)) else None,
                )
                return {
                    "status_code": resp.status_code,
                    "headers": dict(resp.headers),
                    "text": resp.text[:5_000],
                    "success": resp.is_success,
                }

        async def network_download(url: str, destination: str, timeout: int = 60) -> dict:
            """Download a file from URL."""
            import httpx

            dst = Path(destination).expanduser()
            dst.parent.mkdir(parents=True, exist_ok=True)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                async with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    total = 0
                    with open(dst, "wb") as f:
                        async for chunk in resp.aiter_bytes(chunk_size=8192):
                            f.write(chunk)
                            total += len(chunk)
            return {"url": url, "destination": str(dst), "bytes": total}

        self.register(
            ToolDefinition("network.request", "HTTP request", network_request, risk_level="medium")
        )
        self.register(
            ToolDefinition(
                "network.download", "Download file from URL", network_download, risk_level="low"
            )
        )

    def _register_memory_tools(self) -> None:

        async def memory_recall(key: str) -> Any:
            return f"<memory.recall: {key}>"

        async def memory_store(key: str, value: Any) -> dict:
            return {"stored": True, "key": key}

        async def memory_search(query: str, k: int = 5) -> list[dict]:
            return []

        self.register(
            ToolDefinition("memory.recall", "Recall from memory", memory_recall, risk_level="safe")
        )
        self.register(
            ToolDefinition("memory.store", "Store to memory", memory_store, risk_level="safe")
        )
        self.register(
            ToolDefinition(
                "memory.search", "Semantic search in memory", memory_search, risk_level="safe"
            )
        )

    def _register_observer_tools(self) -> None:

        async def observer_snapshot() -> dict:
            return {"snapshot": "unavailable — observer not injected"}

        async def observer_processes() -> list:
            return []

        self.register(
            ToolDefinition(
                "observer.snapshot", "Get system snapshot", observer_snapshot, risk_level="safe"
            )
        )
        self.register(
            ToolDefinition(
                "observer.processes",
                "List running processes",
                observer_processes,
                risk_level="safe",
            )
        )


class ToolNotFoundError(Exception):
    pass


class ToolDisabledError(Exception):
    pass
