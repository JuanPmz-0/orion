"""
observer/system_observer.py — Órion Environmental Awareness Module

The Observer gives Orion "eyes" on the digital environment.
Without it, the cognitive engine is blind — it can't know the
current state of the machine before planning or executing.

Capabilities:
  - System snapshot (OS, CPU, memory, disk, network state)
  - Process enumeration (what's running, resource consumption)
  - Active window / focused application detection
  - Filesystem watching (change events via watchdog)
  - Screenshot capture + OCR text extraction
  - Clipboard monitoring
  - Network state monitoring

Design:
  - All observations are timestamped and cached briefly (avoid hammering)
  - Heavy operations (screenshot + OCR) run in thread pool to avoid blocking
  - Observer emits events via asyncio.Queue for reactive subsystems
  - Snapshot always returns a dict (never raises — degrades gracefully)
"""

from __future__ import annotations

import asyncio
import platform
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from config.settings import OrionSettings
from utils.logger import get_logger

logger = get_logger("orion.observer")


@dataclass
class SystemSnapshot:
    """
    Point-in-time capture of the computational environment.
    All fields degrade gracefully — None means unavailable, not error.
    """

    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    os_name: str = ""
    os_version: str = ""
    hostname: str = ""
    cpu_percent: Optional[float] = None
    memory_percent: Optional[float] = None
    memory_available_mb: Optional[float] = None
    disk_free_gb: Optional[float] = None
    active_processes: list[dict] = field(default_factory=list)
    active_window: Optional[str] = None
    active_app: Optional[str] = None
    network_connected: bool = False
    clipboard_text: Optional[str] = None
    screenshot_path: Optional[str] = None
    ocr_text: Optional[str] = None

    @property
    def summary(self) -> str:
        parts = [
            f"OS: {self.os_name} {self.os_version}",
            f"CPU: {self.cpu_percent:.0f}%" if self.cpu_percent else "CPU: unknown",
            f"MEM: {self.memory_percent:.0f}%" if self.memory_percent else "MEM: unknown",
            f"Window: {self.active_window}" if self.active_window else "",
            f"Network: {'online' if self.network_connected else 'offline'}",
        ]
        return " | ".join(p for p in parts if p)

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp,
            "os": f"{self.os_name} {self.os_version}",
            "cpu_percent": self.cpu_percent,
            "memory_percent": self.memory_percent,
            "active_window": self.active_window,
            "network_connected": self.network_connected,
            "summary": self.summary,
        }


@dataclass
class FileSystemEvent:
    path: str
    event_type: str
    is_directory: bool
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    destination: Optional[str] = None


class SystemObserver:
    """
    Environmental awareness engine for Órion.

    Usage:
        observer = SystemObserver(settings, memory)
        await observer.initialize()
        snap = await observer.snapshot()
        print(snap.summary)
    """

    SNAPSHOT_CACHE_TTL = 2.0
    SCREENSHOT_DIR = Path(tempfile.gettempdir()) / "orion_screenshots"

    def __init__(self, settings: OrionSettings, memory):
        self.settings = settings
        self.memory = memory
        self._cache: Optional[SystemSnapshot] = None
        self._cache_time: float = 0.0
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="observer")
        self._event_queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._watch_task: Optional[asyncio.Task] = None
        self._fs_observer = None
        self._psutil = None

    async def initialize(self) -> None:
        self.SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

        try:
            import psutil

            self._psutil = psutil
            logger.debug("psutil available — full system monitoring enabled")
        except ImportError:
            logger.warning(
                "psutil not installed. System metrics will be limited. "
                "Install with: pip install psutil"
            )

        if self.settings.observer.enable_filesystem_watching:
            await self._start_fs_watcher()

        logger.info("System observer initialized.")

    async def snapshot(self, force: bool = False) -> SystemSnapshot:
        """
        Return a fresh or cached system snapshot.
        Heavy ops (screenshot, OCR) are only run if explicitly requested
        or if screenshot_interval has elapsed.
        """
        now = time.monotonic()
        if not force and self._cache and (now - self._cache_time) < self.SNAPSHOT_CACHE_TTL:
            return self._cache

        snap = SystemSnapshot()

        await asyncio.gather(
            self._observe_os(snap),
            self._observe_resources(snap),
            self._observe_network(snap),
            self._observe_active_window(snap),
            return_exceptions=True,
        )

        self._cache = snap
        self._cache_time = now
        return snap

    async def full_snapshot(self) -> SystemSnapshot:
        """
        Extended snapshot including screenshot + OCR.
        Slower — use only when visual context is needed.
        """
        snap = await self.snapshot(force=True)

        if self.settings.observer.screenshot_interval_seconds > 0:
            await asyncio.gather(
                self._capture_screenshot(snap),
                self._observe_clipboard(snap),
                return_exceptions=True,
            )

        return snap

    async def observe_processes(self) -> list[dict]:
        """Return list of running processes with resource stats."""
        if not self._psutil:
            return []
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._get_processes_sync)

    async def observe_filesystem(self, path: str | Path, recursive: bool = False) -> dict:
        """
        Inspect a filesystem path: type, size, permissions, children.
        Returns structured dict, never raises.
        """
        p = Path(path)
        result = {
            "path": str(p),
            "exists": p.exists(),
            "type": None,
            "size_bytes": None,
            "children": [],
            "permissions": None,
        }

        if not p.exists():
            return result

        try:
            stat = p.stat()
            result["type"] = "directory" if p.is_dir() else "file"
            result["size_bytes"] = stat.st_size
            result["permissions"] = oct(stat.st_mode)

            if p.is_dir() and recursive:
                result["children"] = [
                    {"name": child.name, "type": "directory" if child.is_dir() else "file"}
                    for child in sorted(p.iterdir())[:100]
                ]
            elif p.is_dir():
                result["children"] = [
                    {"name": child.name, "type": "directory" if child.is_dir() else "file"}
                    for child in sorted(p.iterdir())[:50]
                ]
        except PermissionError:
            result["error"] = "permission_denied"
        except Exception as e:
            result["error"] = str(e)

        return result

    async def read_clipboard(self) -> Optional[str]:
        """Return clipboard text content if accessible."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._read_clipboard_sync)

    async def capture_screenshot(self, save_path: Optional[Path] = None) -> Optional[Path]:
        """
        Capture a screenshot. Returns path to saved PNG.
        Works on Linux (scrot/gnome-screenshot), macOS (screencapture), Windows (PIL).
        """
        loop = asyncio.get_running_loop()
        path = save_path or (
            self.SCREENSHOT_DIR
            / f"screen_{datetime.now(timezone.utc).replace(tzinfo=None).strftime('%H%M%S')}.png"
        )
        result = await loop.run_in_executor(self._executor, self._screenshot_sync, path)
        return result

    async def ocr_image(self, image_path: Path) -> Optional[str]:
        """Extract text from an image using Tesseract OCR."""
        if not self.settings.observer.enable_ocr:
            return None
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._ocr_sync, image_path)

    @property
    def events(self) -> asyncio.Queue:
        """Access the live event stream (filesystem, process, etc.)."""
        return self._event_queue

    async def _emit_event(self, event: FileSystemEvent) -> None:
        try:
            self._event_queue.put_nowait(event)
        except asyncio.QueueFull:
            pass

    async def _observe_os(self, snap: SystemSnapshot) -> None:
        try:
            snap.os_name = platform.system()
            snap.os_version = platform.release()
            snap.hostname = platform.node()
        except Exception as e:
            logger.debug(f"OS observation error: {e}")

    async def _observe_resources(self, snap: SystemSnapshot) -> None:
        if not self._psutil:
            return
        try:
            loop = asyncio.get_running_loop()

            def _get_resources():
                cpu = self._psutil.cpu_percent(interval=0.1)
                mem = self._psutil.virtual_memory()
                disk = self._psutil.disk_usage("/")
                return cpu, mem, disk

            cpu, mem, disk = await loop.run_in_executor(self._executor, _get_resources)
            snap.cpu_percent = cpu
            snap.memory_percent = mem.percent
            snap.memory_available_mb = mem.available / 1024 / 1024
            snap.disk_free_gb = disk.free / 1024 / 1024 / 1024
        except Exception as e:
            logger.debug(f"Resource observation error: {e}")

    async def _observe_network(self, snap: SystemSnapshot) -> None:
        try:
            loop = asyncio.get_running_loop()

            def _check_network():
                import socket

                try:
                    socket.setdefaulttimeout(1)
                    socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect(("8.8.8.8", 53))
                    return True
                except Exception:
                    return False

            snap.network_connected = await loop.run_in_executor(self._executor, _check_network)
        except Exception as e:
            logger.debug(f"Network observation error: {e}")

    async def _observe_active_window(self, snap: SystemSnapshot) -> None:
        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(self._executor, self._get_active_window_sync)
            if result:
                snap.active_window, snap.active_app = result
        except Exception as e:
            logger.debug(f"Active window observation error: {e}")

    async def _observe_clipboard(self, snap: SystemSnapshot) -> None:
        try:
            snap.clipboard_text = await self.read_clipboard()
        except Exception as e:
            logger.debug(f"Clipboard observation error: {e}")

    async def _capture_screenshot(self, snap: SystemSnapshot) -> None:
        try:
            path = await self.capture_screenshot()
            if path:
                snap.screenshot_path = str(path)
                if self.settings.observer.enable_ocr:
                    snap.ocr_text = await self.ocr_image(path)
        except Exception as e:
            logger.debug(f"Screenshot capture error: {e}")

    def _get_processes_sync(self) -> list[dict]:
        """Synchronous process enumeration — runs in thread pool."""
        try:
            result = []
            for proc in self._psutil.process_iter(
                ["pid", "name", "cpu_percent", "memory_percent", "status"]
            ):
                try:
                    info = proc.info
                    if info["cpu_percent"] > 0.1 or info["memory_percent"] > 0.1:
                        result.append(info)
                except (self._psutil.NoSuchProcess, self._psutil.AccessDenied):
                    pass
            return sorted(result, key=lambda p: p.get("cpu_percent", 0), reverse=True)[:20]
        except Exception as e:
            logger.debug(f"Process enumeration error: {e}")
            return []

    def _get_active_window_sync(self) -> Optional[tuple[str, str]]:
        """Platform-specific active window detection."""
        system = platform.system()
        try:
            if system == "Darwin":
                script = """
tell application "System Events"
    set frontApp to first application process whose frontmost is true
    set appName to name of frontApp
    set windowTitle to name of front window of frontApp
    return appName & "|" & windowTitle
end tell"""
                result = subprocess.run(
                    ["osascript", "-e", script], capture_output=True, text=True, timeout=2
                )
                if result.returncode == 0:
                    parts = result.stdout.strip().split("|")
                    return (parts[1] if len(parts) > 1 else "", parts[0])

            elif system == "Linux":
                if shutil.which("xdotool"):
                    wid = subprocess.run(
                        ["xdotool", "getactivewindow"], capture_output=True, text=True, timeout=2
                    )
                    if wid.returncode == 0:
                        title = subprocess.run(
                            ["xdotool", "getwindowname", wid.stdout.strip()],
                            capture_output=True,
                            text=True,
                            timeout=2,
                        )
                        return (title.stdout.strip(), "")

            elif system == "Windows":
                import ctypes

                hwnd = ctypes.windll.user32.GetForegroundWindow()
                length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
                buf = ctypes.create_unicode_buffer(length + 1)
                ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
                return (buf.value, "")

        except Exception as e:
            logger.debug(f"Active window detection failed: {e}")
        return None

    def _screenshot_sync(self, path: Path) -> Optional[Path]:
        """Platform-aware screenshot capture."""
        system = platform.system()
        try:
            if system == "Darwin":
                subprocess.run(
                    ["screencapture", "-x", str(path)], timeout=5, check=True, capture_output=True
                )
                return path if path.exists() else None

            elif system == "Linux":
                for tool, args in [
                    ("scrot", ["scrot", str(path)]),
                    ("gnome-screenshot", ["gnome-screenshot", "-f", str(path)]),
                    ("import", ["import", "-window", "root", str(path)]),
                ]:
                    if shutil.which(tool):
                        result = subprocess.run(args, timeout=5, capture_output=True)
                        if result.returncode == 0 and path.exists():
                            return path

            elif system == "Windows":
                try:
                    from PIL import ImageGrab

                    img = ImageGrab.grab()
                    img.save(str(path))
                    return path
                except ImportError:
                    logger.debug("Pillow not installed for Windows screenshot")

        except Exception as e:
            logger.debug(f"Screenshot failed: {e}")
        return None

    def _ocr_sync(self, image_path: Path) -> Optional[str]:
        """Extract text from image via Tesseract."""
        try:
            import pytesseract
            from PIL import Image

            img = Image.open(image_path)
            text = pytesseract.image_to_string(img, config="--psm 11")
            return text.strip() if text.strip() else None
        except ImportError:
            logger.debug("pytesseract/Pillow not installed. OCR unavailable.")
            return None
        except Exception as e:
            logger.debug(f"OCR error: {e}")
            return None

    def _read_clipboard_sync(self) -> Optional[str]:
        """Cross-platform clipboard reader."""
        system = platform.system()
        try:
            if system == "Darwin":
                result = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=2)
                return result.stdout if result.returncode == 0 else None

            elif system == "Linux":
                for tool in ["xclip -selection clipboard -o", "xdotool getclipboard"]:
                    cmd = tool.split()
                    if shutil.which(cmd[0]):
                        result = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
                        if result.returncode == 0:
                            return result.stdout

            elif system == "Windows":
                try:
                    import win32clipboard

                    win32clipboard.OpenClipboard()
                    data = win32clipboard.GetClipboardData()
                    win32clipboard.CloseClipboard()
                    return data
                except Exception:
                    pass

        except Exception as e:
            logger.debug(f"Clipboard read error: {e}")
        return None

    async def _start_fs_watcher(self) -> None:
        try:
            from watchdog.observers import Observer
            from watchdog.events import FileSystemEventHandler

            observer_ref = self

            class _Handler(FileSystemEventHandler):
                def on_any_event(self, event):
                    fs_event = FileSystemEvent(
                        path=event.src_path,
                        event_type=event.event_type,
                        is_directory=event.is_directory,
                        destination=getattr(event, "dest_path", None),
                    )
                    asyncio.get_event_loop().call_soon_threadsafe(
                        observer_ref._event_queue.put_nowait, fs_event
                    )

            self._fs_observer = Observer()
            handler = _Handler()

            for watch_path in self.settings.observer.watched_paths:
                if Path(watch_path).exists():
                    self._fs_observer.schedule(handler, str(watch_path), recursive=False)
                    logger.debug(f"Watching: {watch_path}")

            self._fs_observer.start()
            logger.info("Filesystem watcher active.")

        except ImportError:
            logger.warning(
                "watchdog not installed. Filesystem events disabled. "
                "Install with: pip install watchdog"
            )

    async def shutdown(self) -> None:
        if self._fs_observer:
            self._fs_observer.stop()
            self._fs_observer.join(timeout=2)
        self._executor.shutdown(wait=False)
        logger.info("System observer shut down.")
