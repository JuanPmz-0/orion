"""
tools/desktop_tools.py — Automação de desktop: janelas, mouse, teclado, apps

Ponto 1: Ferramentas Reais de Execução — Desktop/Sistema
Expande os input.* e apps.* com controle real de janelas e processos.
"""

from __future__ import annotations
import asyncio
import platform
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from utils.logger import get_logger

logger = get_logger("orion.tools.desktop")
_ex = ThreadPoolExecutor(max_workers=2, thread_name_prefix="desktop")


async def apps_list_windows() -> list[dict]:
    """Lista janelas abertas com título, PID e estado."""
    loop = asyncio.get_running_loop()

    def _run():
        sys = platform.system()
        windows = []
        if sys == "Linux" and shutil.which("wmctrl"):
            r = subprocess.run(["wmctrl", "-l", "-p"], capture_output=True, text=True)
            for line in r.stdout.splitlines():
                parts = line.split(None, 4)
                if len(parts) >= 5:
                    windows.append({"id": parts[0], "pid": parts[2], "title": parts[4]})
        elif sys == "Darwin":
            script = 'tell application "System Events" to get {name, unix id} of every process whose background only is false'
            r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
            windows.append({"raw": r.stdout.strip()})
        elif sys == "Windows":
            windows = _list_windows_win32()
        return windows

    return await loop.run_in_executor(_ex, _run)


def _list_windows_win32() -> list[dict]:
    """
    Enumera janelas visíveis no Windows via ctypes (sem dependências extras).
    Retorna [{"id": hwnd, "pid": pid, "title": title}, ...]
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        results: list[dict] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_handler(hwnd, lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length == 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            if not title.strip():
                return True

            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

            results.append(
                {
                    "id": str(hwnd),
                    "pid": str(pid.value),
                    "title": title,
                }
            )
            return True

        user32.EnumWindows(_enum_handler, 0)
        return results
    except Exception as e:
        logger.debug(f"_list_windows_win32: {e}")
        return [{"error": str(e)}]


async def apps_focus_window(title_contains: str) -> dict:
    """Foca janela pelo título (busca parcial)."""
    loop = asyncio.get_running_loop()

    def _run():
        sys = platform.system()
        if sys == "Linux" and shutil.which("wmctrl"):
            r = subprocess.run(["wmctrl", "-a", title_contains], capture_output=True, text=True)
            return {"success": r.returncode == 0, "title": title_contains}
        elif sys == "Darwin":
            script = f'tell application "{title_contains}" to activate'
            r = subprocess.run(["osascript", "-e", script], capture_output=True)
            return {"success": r.returncode == 0}
        elif sys == "Windows":
            hwnd = _find_window_win32(title_contains)
            if hwnd is None:
                return {"success": False, "error": f"Janela não encontrada: {title_contains}"}
            try:
                import ctypes

                ctypes.windll.user32.SetForegroundWindow(hwnd)
                ctypes.windll.user32.ShowWindow(hwnd, 9)
                return {"success": True, "title": title_contains}
            except Exception as e:
                return {"success": False, "error": str(e)}
        return {
            "success": False,
            "error": "wmctrl não disponível (Linux requer: sudo apt install wmctrl)",
        }

    return await loop.run_in_executor(_ex, _run)


async def apps_close_window(title_contains: str) -> dict:
    """Fecha janela pelo título."""
    loop = asyncio.get_running_loop()

    def _run():
        sys = platform.system()
        if sys == "Linux" and shutil.which("wmctrl"):
            r = subprocess.run(["wmctrl", "-c", title_contains], capture_output=True, text=True)
            return {"success": r.returncode == 0}
        elif sys == "Windows":
            hwnd = _find_window_win32(title_contains)
            if hwnd is None:
                return {"success": False, "error": f"Janela não encontrada: {title_contains}"}
            try:
                import ctypes

                WM_CLOSE = 0x0010
                ctypes.windll.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                return {"success": True, "title": title_contains}
            except Exception as e:
                return {"success": False, "error": str(e)}
        return {
            "success": False,
            "error": "wmctrl não disponível (Linux requer: sudo apt install wmctrl)",
        }

    return await loop.run_in_executor(_ex, _run)


def _find_window_win32(title_contains: str) -> Optional[int]:
    """Encontra o primeiro HWND cujo título contém a string dada (case-insensitive)."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32

        found: list[int] = []
        needle = title_contains.lower()

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum(hwnd, lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length == 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if needle in buf.value.lower():
                found.append(hwnd)
                return False
            return True

        user32.EnumWindows(_enum, 0)
        return found[0] if found else None
    except Exception:
        return None


async def apps_kill_process(pid: int = 0, name: str = "") -> dict:
    """Termina processo por PID ou nome."""
    loop = asyncio.get_running_loop()

    def _run():
        try:
            import psutil

            killed = []
            if pid:
                p = psutil.Process(pid)
                p.terminate()
                killed.append(pid)
            elif name:
                for proc in psutil.process_iter(["pid", "name"]):
                    if name.lower() in proc.info["name"].lower():
                        proc.terminate()
                        killed.append(proc.info["pid"])
            return {"success": True, "killed_pids": killed}
        except Exception as e:
            return {"success": False, "error": str(e)}

    return await loop.run_in_executor(_ex, _run)


async def apps_get_process_info(name: str) -> dict:
    """Retorna info de um processo em execução."""
    loop = asyncio.get_running_loop()

    def _run():
        try:
            import psutil

            for proc in psutil.process_iter(
                ["pid", "name", "cpu_percent", "memory_percent", "status"]
            ):
                if name.lower() in proc.info["name"].lower():
                    return {"found": True, **proc.info}
            return {"found": False}
        except Exception as e:
            return {"found": False, "error": str(e)}

    return await loop.run_in_executor(_ex, _run)


async def input_move_mouse(x: int, y: int, duration: float = 0.2) -> dict:
    """Move o mouse suavemente para coordenadas."""
    loop = asyncio.get_running_loop()

    def _run():
        try:
            import pyautogui

            pyautogui.moveTo(x, y, duration=duration)
            return {"success": True, "x": x, "y": y}
        except ImportError:
            return {"success": False, "error": "pyautogui não instalado"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    return await loop.run_in_executor(_ex, _run)


async def input_scroll(x: int, y: int, clicks: int = 3, direction: str = "down") -> dict:
    """Rola a tela na posição indicada."""
    loop = asyncio.get_running_loop()

    def _run():
        try:
            import pyautogui

            amount = -clicks if direction == "down" else clicks
            pyautogui.scroll(amount, x=x, y=y)
            return {"success": True, "direction": direction, "clicks": clicks}
        except ImportError:
            return {"success": False, "error": "pyautogui não instalado"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    return await loop.run_in_executor(_ex, _run)


async def input_drag(x1: int, y1: int, x2: int, y2: int, duration: float = 0.5) -> dict:
    """Arrasta do ponto (x1,y1) para (x2,y2)."""
    loop = asyncio.get_running_loop()

    def _run():
        try:
            import pyautogui

            pyautogui.drag(x2 - x1, y2 - y1, duration=duration, button="left")
            return {"success": True, "from": (x1, y1), "to": (x2, y2)}
        except ImportError:
            return {"success": False, "error": "pyautogui não instalado"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    return await loop.run_in_executor(_ex, _run)


async def input_screenshot_cursor() -> dict:
    """Retorna posição atual do cursor."""
    loop = asyncio.get_running_loop()

    def _run():
        try:
            import pyautogui

            pos = pyautogui.position()
            return {"success": True, "x": pos.x, "y": pos.y}
        except ImportError:
            return {"success": False, "error": "pyautogui não instalado"}

    return await loop.run_in_executor(_ex, _run)


async def input_key_press(key: str, times: int = 1, interval: float = 0.05) -> dict:
    """Pressiona uma tecla N vezes (ex: 'enter', 'esc', 'tab', 'f5')."""
    loop = asyncio.get_running_loop()

    def _run():
        try:
            import pyautogui

            for _ in range(times):
                pyautogui.press(key)
                if times > 1:
                    time.sleep(interval)
            return {"success": True, "key": key, "times": times}
        except ImportError:
            return {"success": False, "error": "pyautogui não instalado"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    return await loop.run_in_executor(_ex, _run)


async def input_clipboard_paste(text: str) -> dict:
    """
    Cola texto via clipboard (mais rápido que type para textos longos).

    Etapa 1 (sempre funciona, sem dependências extras):
      copia o texto para o clipboard do sistema
        Linux:   xclip (precisa estar instalado)
        macOS:   pbcopy (built-in)
        Windows: clip (built-in)

    Etapa 2 (opcional, requer pyautogui):
      envia Ctrl+V para colar no campo focado
    """
    loop = asyncio.get_running_loop()

    def _copy_to_clipboard() -> tuple[bool, str]:
        sys = platform.system()
        try:
            if sys == "Linux":
                if not shutil.which("xclip"):
                    return False, "xclip não instalado (sudo apt install xclip)"
                subprocess.run(
                    ["xclip", "-selection", "clipboard"], input=text.encode(), check=True
                )
            elif sys == "Darwin":
                subprocess.run(["pbcopy"], input=text.encode(), check=True)
            elif sys == "Windows":
                subprocess.run(["clip"], input=text.encode("utf-16-le"), check=True)
            else:
                return False, f"SO não suportado: {sys}"
            return True, ""
        except subprocess.CalledProcessError as e:
            return False, f"Erro ao copiar: {e}"
        except Exception as e:
            return False, str(e)

    def _send_paste_hotkey() -> tuple[bool, str]:
        try:
            import pyautogui

            pyautogui.hotkey("ctrl", "v")
            return True, ""
        except ImportError:
            return False, "pyautogui não instalado (paste automático desabilitado)"
        except Exception as e:
            return False, str(e)

    def _run():
        copied, copy_err = _copy_to_clipboard()
        if not copied:
            return {"success": False, "error": copy_err}

        pasted, paste_err = _send_paste_hotkey()
        return {
            "success": True,
            "chars": len(text),
            "copied_to_clipboard": True,
            "auto_pasted": pasted,
            "paste_note": paste_err if not pasted else "",
        }

    return await loop.run_in_executor(_ex, _run)


async def files_find_duplicates(path: str, min_size_kb: int = 10) -> dict:
    """Encontra arquivos duplicados por hash MD5."""
    loop = asyncio.get_running_loop()

    def _run():
        import hashlib
        from pathlib import Path

        hashes: dict[str, list] = {}
        p = Path(path).expanduser()
        for f in p.rglob("*"):
            if not f.is_file():
                continue
            if f.stat().st_size < min_size_kb * 1024:
                continue
            try:
                h = hashlib.md5(f.read_bytes()).hexdigest()
                hashes.setdefault(h, []).append(str(f))
            except Exception:
                pass
        dupes = {h: paths for h, paths in hashes.items() if len(paths) > 1}
        return {
            "duplicates": dupes,
            "groups": len(dupes),
            "wasted_mb": sum(
                Path(paths[0]).stat().st_size * (len(paths) - 1) for paths in dupes.values()
            )
            / 1024
            / 1024,
        }

    return await loop.run_in_executor(_ex, _run)


async def files_get_info(path: str) -> dict:
    """Retorna metadata completa de um arquivo."""
    from pathlib import Path
    import datetime

    p = Path(path).expanduser()
    if not p.exists():
        return {"exists": False, "path": path}
    s = p.stat()
    return {
        "exists": True,
        "path": str(p),
        "name": p.name,
        "suffix": p.suffix,
        "size_bytes": s.st_size,
        "size_mb": round(s.st_size / 1024 / 1024, 3),
        "is_file": p.is_file(),
        "is_dir": p.is_dir(),
        "created": datetime.datetime.fromtimestamp(s.st_ctime).isoformat(),
        "modified": datetime.datetime.fromtimestamp(s.st_mtime).isoformat(),
        "permissions": oct(s.st_mode),
    }


async def files_organize_by_type(source_dir: str, target_dir: str = "") -> dict:
    """
    Organiza arquivos de source_dir em subpastas por tipo:
    Imagens/, Documentos/, Videos/, Musicas/, Outros/
    """
    import shutil as _shutil
    from pathlib import Path

    src = Path(source_dir).expanduser()
    dst = Path(target_dir).expanduser() if target_dir else src

    TYPE_MAP = {
        "Imagens": {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp"},
        "Documentos": {".pdf", ".doc", ".docx", ".txt", ".md", ".xlsx", ".csv"},
        "Videos": {".mp4", ".mkv", ".avi", ".mov", ".webm"},
        "Musicas": {".mp3", ".wav", ".flac", ".ogg", ".m4a"},
        "Codigo": {".py", ".js", ".ts", ".html", ".css", ".java", ".cpp", ".c"},
        "Arquivos": {".zip", ".tar", ".gz", ".rar", ".7z"},
    }

    moved = {"total": 0}
    for f in src.iterdir():
        if not f.is_file():
            continue
        category = "Outros"
        for cat, exts in TYPE_MAP.items():
            if f.suffix.lower() in exts:
                category = cat
                break
        dest_folder = dst / category
        dest_folder.mkdir(exist_ok=True)
        dest_file = dest_folder / f.name
        if not dest_file.exists():
            _shutil.move(str(f), str(dest_file))
            moved[category] = moved.get(category, 0) + 1
            moved["total"] += 1

    return {"success": True, "source": str(src), **moved}


def register_desktop_tools(registry) -> None:
    from tools.tool_registry import ToolDefinition

    entries = [
        ("apps.list_windows", "Lista janelas abertas", apps_list_windows, "safe"),
        ("apps.focus_window", "Foca janela pelo título", apps_focus_window, "low"),
        ("apps.close_window", "Fecha janela pelo título", apps_close_window, "medium"),
        ("apps.kill_process", "Termina processo por PID ou nome", apps_kill_process, "high"),
        ("apps.get_process_info", "Info de processo em execução", apps_get_process_info, "safe"),
        ("input.move_mouse", "Move mouse para coordenadas", input_move_mouse, "medium"),
        ("input.scroll", "Rola a tela", input_scroll, "low"),
        ("input.drag", "Arrasta elemento na tela", input_drag, "medium"),
        ("input.cursor_position", "Posição atual do cursor", input_screenshot_cursor, "safe"),
        ("input.key_press", "Pressiona uma tecla N vezes", input_key_press, "medium"),
        ("input.clipboard_paste", "Cola texto via clipboard", input_clipboard_paste, "medium"),
        ("files.find_duplicates", "Encontra arquivos duplicados", files_find_duplicates, "safe"),
        ("files.get_info", "Metadata completa de arquivo", files_get_info, "safe"),
        (
            "files.organize_by_type",
            "Organiza arquivos por tipo em pastas",
            files_organize_by_type,
            "medium",
        ),
    ]
    for name, desc, handler, risk in entries:
        registry.register(
            ToolDefinition(
                name=name,
                description=desc,
                handler=handler,
                risk_level=risk,
            )
        )
    logger.info(f"Desktop tools registradas: {len(entries)}")
