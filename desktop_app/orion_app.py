"""
desktop_app/orion_app.py — App de Desktop do Órion

Ponto 3 do Roadmap v2: Aplicativo de Desktop

Funcionalidades:
  - Ícone na bandeja do sistema (Windows/Mac/Linux)
  - Menu de contexto na bandeja (Status, Abrir chat, etc.)
  - Hotkey global (Ctrl+Espaço) — abre caixa de comando rápido
  - Notificações nativas do sistema operacional
  - Interface de chat via HTML (sem Electron, usa webview nativo)
  - Modo sempre-em-cima (overlay) opcional

Dependências opcionais (degrada graciosamente sem elas):
  - pystray          → ícone na bandeja (pip install pystray pillow)
  - keyboard         → hotkey global     (pip install keyboard)
  - plyer            → notificações      (pip install plyer)
  - webview          → janela de chat    (pip install pywebview)

Sem nenhuma dessas, o app roda em modo "minimal":
  apenas o servidor REST/WS fica ativo, sem interface gráfica.
"""

from __future__ import annotations

import asyncio
import platform
import subprocess
import threading
from typing import Optional, Callable

from utils.logger import get_logger

logger = get_logger("orion.desktop_app")


class Notifier:
    """
    Envia notificações nativas do sistema operacional.
    Usa plyer se disponível, senão fallbacks específicos por SO.
    """

    def __init__(self):
        self._backend = "none"
        self._init_backend()

    def _init_backend(self) -> None:
        try:
            from plyer import notification  # noqa: F401 (sonda de disponibilidade)

            self._backend = "plyer"
            logger.info("Notificações: plyer")
            return
        except ImportError:
            pass

        sys = platform.system()
        if sys == "Windows":
            try:
                import ctypes  # noqa: F401 (sonda de disponibilidade)

                self._backend = "win_messagebox"
                try:
                    from win10toast import ToastNotifier  # noqa: F401 (sonda de disponibilidade)

                    self._backend = "win10toast"
                    logger.info("Notificações: win10toast")
                except ImportError:
                    logger.info("Notificações: Windows básico (sem toast)")
            except Exception:
                pass
        elif sys == "Darwin":
            self._backend = "osascript"
            logger.info("Notificações: osascript (macOS)")
        elif sys == "Linux":
            import shutil

            if shutil.which("notify-send"):
                self._backend = "notify-send"
                logger.info("Notificações: notify-send (Linux)")

    def notify(self, title: str, message: str, timeout: int = 5, urgent: bool = False) -> None:
        """Envia notificação. Não bloqueante."""
        t = threading.Thread(target=self._send, args=(title, message, timeout, urgent), daemon=True)
        t.start()

    def _send(self, title: str, message: str, timeout: int, urgent: bool) -> None:
        try:
            if self._backend == "plyer":
                from plyer import notification

                notification.notify(
                    title=title,
                    message=message[:256],
                    app_name="Orion",
                    timeout=timeout,
                )
            elif self._backend == "win10toast":
                from win10toast import ToastNotifier

                ToastNotifier().show_toast(title, message[:256], duration=timeout, threaded=True)
            elif self._backend == "osascript":
                script = f'display notification "{message[:200]}" with title "{title}"'
                subprocess.run(["osascript", "-e", script], capture_output=True, timeout=3)
            elif self._backend == "notify-send":
                urgency = "critical" if urgent else "normal"
                subprocess.run(
                    ["notify-send", "-u", urgency, "-t", str(timeout * 1000), title, message[:256]],
                    capture_output=True,
                    timeout=3,
                )
        except Exception as e:
            logger.debug(f"Notificação: {e}")


class TrayIcon:
    """
    Ícone do Órion na bandeja do sistema com menu de contexto.
    Requer: pip install pystray pillow
    """

    def __init__(self, app: "OrionDesktopApp"):
        self.app = app
        self._icon = None
        self._available = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        try:
            import pystray
            from PIL import Image, ImageDraw  # noqa: F401 (sonda de disponibilidade)

            self._available = True
            image = self._create_icon_image()
            menu = self._build_menu(pystray)
            self._icon = pystray.Icon("Orion", image, "Órion", menu)
            self._thread = threading.Thread(target=self._icon.run, daemon=True, name="orion.tray")
            self._thread.start()
            logger.info("Ícone na bandeja iniciado")
            return True
        except ImportError:
            logger.info("Bandeja indisponível: pip install pystray pillow")
            return False
        except Exception as e:
            logger.warning(f"Bandeja: {e}")
            return False

    def stop(self) -> None:
        if self._icon:
            self._icon.stop()

    def update_tooltip(self, text: str) -> None:
        if self._icon:
            self._icon.title = text

    def _create_icon_image(self):
        """Cria ícone programaticamente (círculo azul com 'O')."""
        from PIL import Image, ImageDraw, ImageFont

        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse([2, 2, 62, 62], fill=(37, 99, 235), outline=(29, 78, 216), width=2)
        try:
            font = ImageFont.truetype("arial.ttf", 32)
        except Exception:
            font = ImageFont.load_default()
        draw.text((22, 16), "O", fill="white", font=font)
        return img

    def _build_menu(self, pystray):
        def open_chat():
            asyncio.run_coroutine_threadsafe(self.app.open_chat_window(), self.app._loop)

        def open_quick(icon, item):
            asyncio.run_coroutine_threadsafe(self.app.show_quick_input(), self.app._loop)

        def show_status(icon, item):
            asyncio.run_coroutine_threadsafe(self.app.show_status_notification(), self.app._loop)

        def quit_app(icon, item):
            asyncio.run_coroutine_threadsafe(self.app.shutdown(), self.app._loop)

        return pystray.Menu(
            pystray.MenuItem("Abrir Chat", open_chat, default=True),
            pystray.MenuItem("Comando Rápido", open_quick),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Status", show_status),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Encerrar Órion", quit_app),
        )


class GlobalHotkey:
    """
    Captura atalho de teclado global (mesmo quando Órion não está em foco).
    Requer: pip install keyboard
    """

    def __init__(self, hotkey: str, callback: Callable):
        self.hotkey = hotkey
        self.callback = callback
        self._available = False

    def start(self) -> bool:
        try:
            import keyboard

            keyboard.add_hotkey(self.hotkey, self._on_trigger, suppress=False)
            self._available = True
            logger.info(f"Hotkey global: {self.hotkey}")
            return True
        except ImportError:
            logger.info("Hotkey indisponível: pip install keyboard")
            return False
        except Exception as e:
            logger.warning(f"Hotkey '{self.hotkey}': {e}")
            return False

    def stop(self) -> None:
        if self._available:
            try:
                import keyboard

                keyboard.remove_hotkey(self.hotkey)
            except Exception:
                pass

    def _on_trigger(self) -> None:
        try:
            loop = asyncio.get_event_loop()
            if loop and loop.is_running():
                asyncio.run_coroutine_threadsafe(self.callback(), loop)
        except Exception as e:
            logger.debug(f"Hotkey trigger: {e}")


CHAT_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Órion</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    background: #0f172a; color: #e2e8f0;
    display: flex; flex-direction: column; height: 100vh;
  }
  #header {
    background: #1e293b; padding: 12px 16px;
    border-bottom: 1px solid #334155;
    display: flex; align-items: center; gap: 10px;
  }
  #header .dot {
    width: 8px; height: 8px; border-radius: 50%;
    background: #22c55e; animation: pulse 2s infinite;
  }
  @keyframes pulse {
    0%, 100% { opacity: 1; } 50% { opacity: 0.4; }
  }
  #header .title { font-weight: 600; color: #f1f5f9; }
  #header .subtitle { font-size: 11px; color: #64748b; }
  #messages {
    flex: 1; overflow-y: auto; padding: 16px;
    display: flex; flex-direction: column; gap: 12px;
  }
  .msg { display: flex; gap: 8px; max-width: 80%; }
  .msg.user { align-self: flex-end; flex-direction: row-reverse; }
  .msg.orion { align-self: flex-start; }
  .msg .bubble {
    padding: 10px 14px; border-radius: 16px;
    font-size: 14px; line-height: 1.5; white-space: pre-wrap;
  }
  .msg.user .bubble { background: #2563eb; color: white; border-radius: 16px 16px 4px 16px; }
  .msg.orion .bubble { background: #1e293b; color: #e2e8f0; border-radius: 16px 16px 16px 4px; }
  .msg .time { font-size: 10px; color: #475569; align-self: flex-end; }
  .typing { display: flex; gap: 4px; padding: 12px 16px; }
  .typing span {
    width: 6px; height: 6px; border-radius: 50%;
    background: #64748b; animation: bounce 1.2s infinite;
  }
  .typing span:nth-child(2) { animation-delay: 0.2s; }
  .typing span:nth-child(3) { animation-delay: 0.4s; }
  @keyframes bounce { 0%,60%,100% { transform: translateY(0); } 30% { transform: translateY(-8px); } }
  #input-area {
    padding: 12px 16px; background: #1e293b;
    border-top: 1px solid #334155;
    display: flex; gap: 8px;
  }
  #input {
    flex: 1; background: #0f172a; border: 1px solid #334155;
    border-radius: 20px; padding: 10px 16px;
    color: #e2e8f0; font-size: 14px; outline: none; resize: none;
    max-height: 100px;
  }
  #input:focus { border-color: #2563eb; }
  #send {
    background: #2563eb; border: none; border-radius: 50%;
    width: 40px; height: 40px; cursor: pointer;
    display: flex; align-items: center; justify-content: center;
    color: white; font-size: 18px; flex-shrink: 0;
    transition: background 0.2s;
  }
  #send:hover { background: #1d4ed8; }
  #send:disabled { background: #334155; cursor: not-allowed; }
  ::-webkit-scrollbar { width: 4px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: #334155; border-radius: 2px; }
</style>
</head>
<body>
<div id="header">
  <div class="dot"></div>
  <div>
    <div class="title">Orion</div>
    <div class="subtitle" id="subtitle">Cognitive OS — operacional</div>
  </div>
</div>
<div id="messages">
  <div class="msg orion">
    <div class="bubble">Olá! Sou o Orion. Como posso ajudar?</div>
  </div>
</div>
<div id="input-area">
  <textarea id="input" placeholder="Digite uma mensagem..." rows="1"></textarea>
  <button id="send">&#8593;</button>
</div>
<script>
  const API_BASE  = 'http://127.0.0.1:{REST_PORT}';
  const API_TOKEN = '{API_TOKEN}';
  const msgs      = document.getElementById('messages');
  const input     = document.getElementById('input');
  const sendBtn   = document.getElementById('send');

  function now() {
    return new Date().toLocaleTimeString('pt-BR', {hour:'2-digit', minute:'2-digit'});
  }

  function addMsg(text, role) {
    const div = document.createElement('div');
    div.className = `msg ${role}`;
    div.innerHTML = `<div class="bubble">${text.replace(/</g,'&lt;').replace(/\\n/g,'<br>')}</div>
                     <div class="time">${now()}</div>`;
    msgs.appendChild(div);
    msgs.scrollTop = msgs.scrollHeight;
    return div;
  }

  function showTyping() {
    const div = document.createElement('div');
    div.className = 'typing msg orion'; div.id = 'typing';
    div.innerHTML = '<div class="bubble" style="padding:10px 16px"><span></span><span></span><span></span></div>';
    msgs.appendChild(div);
    msgs.scrollTop = msgs.scrollHeight;
  }

  function hideTyping() {
    const t = document.getElementById('typing');
    if (t) t.remove();
  }

  async function send() {
    const text = input.value.trim();
    if (!text) return;
    input.value = '';
    input.style.height = 'auto';
    sendBtn.disabled = true;
    addMsg(text, 'user');
    showTyping();
    try {
      const headers = {'Content-Type': 'application/json'};
      if (API_TOKEN) headers['X-Orion-Token'] = API_TOKEN;
      const res = await fetch(`${API_BASE}/query`, {
        method: 'POST',
        headers: headers,
        body: JSON.stringify({input: text})
      });
      const data = await res.json();
      hideTyping();
      addMsg(data.response || 'Processado.', 'orion');
    } catch(e) {
      hideTyping();
      addMsg('Erro ao conectar ao Orion. Verifique se está rodando.', 'orion');
    }
    sendBtn.disabled = false;
    input.focus();
  }

  sendBtn.addEventListener('click', send);
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
  });
  input.addEventListener('input', () => {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 100) + 'px';
  });
  input.focus();
</script>
</body>
</html>"""


class ChatWindow:
    """
    Janela de chat HTML. Usa pywebview se disponível,
    senão abre no navegador padrão (modo degradado).
    """

    def __init__(self, rest_port: int = 7070, api_token: str = ""):
        self.rest_port = rest_port
        self.api_token = api_token
        self._window = None
        self._available = False

    def open(self) -> None:
        """Abre a janela de chat (não bloqueante)."""
        t = threading.Thread(target=self._open_sync, daemon=True, name="orion.chat")
        t.start()

    def _open_sync(self) -> None:
        html = CHAT_HTML.replace("{REST_PORT}", str(self.rest_port)).replace(
            "{API_TOKEN}", self.api_token
        )
        try:
            import webview

            if not self._window:
                self._window = webview.create_window(
                    "Orion",
                    html=html,
                    width=420,
                    height=680,
                    resizable=True,
                    on_top=False,
                )
            webview.start()
            self._available = True
        except ImportError:
            self._open_in_browser(html)
        except Exception as e:
            logger.error(f"Chat window: {e}")
            self._open_in_browser(html)

    def _open_in_browser(self, html: str) -> None:
        """Salva HTML e abre no navegador padrão."""
        import tempfile
        import webbrowser

        with tempfile.NamedTemporaryFile(
            suffix=".html", mode="w", delete=False, encoding="utf-8"
        ) as f:
            f.write(html)
            path = f.name
        webbrowser.open(f"file://{path}")
        logger.info(f"Chat aberto no navegador: file://{path}")


QUICK_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    background: transparent;
  }
  #box {
    background: #1e293b; border: 1px solid #334155;
    border-radius: 14px; padding: 16px;
    box-shadow: 0 20px 60px rgba(0,0,0,0.5);
  }
  #input {
    width: 100%; background: #0f172a; border: 1px solid #334155;
    border-radius: 10px; padding: 14px 18px;
    color: #e2e8f0; font-size: 16px; outline: none;
  }
  #input:focus { border-color: #2563eb; }
  #result { margin-top: 12px; color: #94a3b8; font-size: 14px;
            min-height: 20px; line-height: 1.6; white-space: pre-wrap; }
  #hint { color: #475569; font-size: 11px; margin-top: 8px; text-align: right; }
</style>
</head>
<body>
<div id="box">
  <input id="input" type="text" placeholder="Pergunte ao Orion..." autofocus>
  <div id="result"></div>
  <div id="hint">Enter = enviar &nbsp;|&nbsp; Esc = fechar</div>
</div>
<script>
  const API_BASE  = 'http://127.0.0.1:{REST_PORT}';
  const API_TOKEN = '{API_TOKEN}';
  const input  = document.getElementById('input');
  const result = document.getElementById('result');

  input.addEventListener('keydown', async e => {
    if (e.key === 'Escape') { window.close ? window.close() : window.pywebview?.api?.close(); return; }
    if (e.key !== 'Enter') return;
    const text = input.value.trim();
    if (!text) return;
    result.textContent = 'Processando...';
    try {
      const headers = {'Content-Type': 'application/json'};
      if (API_TOKEN) headers['X-Orion-Token'] = API_TOKEN;
      const res  = await fetch(`${API_BASE}/query`, {
        method: 'POST', headers, body: JSON.stringify({input: text})
      });
      const data = await res.json();
      result.textContent = data.response || 'Concluído.';
    } catch(e) {
      result.textContent = 'Erro: Orion não está respondendo.';
    }
  });
</script>
</body>
</html>"""


class QuickInputWindow:
    """Caixa de comando rápido — pequena, aparece sobre qualquer janela."""

    def __init__(self, rest_port: int = 7070, api_token: str = ""):
        self.rest_port = rest_port
        self.api_token = api_token

    def show(self) -> None:
        t = threading.Thread(target=self._show_sync, daemon=True)
        t.start()

    def _show_sync(self) -> None:
        html = QUICK_HTML.replace("{REST_PORT}", str(self.rest_port)).replace(
            "{API_TOKEN}", self.api_token
        )
        try:
            import webview

            w = webview.create_window(
                "Orion — Comando Rápido",
                html=html,
                width=480,
                height=160,
                resizable=False,
                on_top=True,
                frameless=True,
            )
            webview.start()
        except ImportError:
            import tempfile
            import webbrowser

            with tempfile.NamedTemporaryFile(
                suffix=".html", mode="w", delete=False, encoding="utf-8"
            ) as f:
                f.write(html)
                path = f.name
            webbrowser.open(f"file://{path}")
        except Exception as e:
            logger.error(f"Quick input: {e}")


class OrionDesktopApp:
    """
    App de desktop do Órion — coordena bandeja, hotkey, chat e notificações.

    Uso no main.py:
        app = OrionDesktopApp(engine, settings, rest_port=7070)
        await app.initialize()
        app.start()   # não bloqueante

    A aplicação detecta automaticamente quais recursos estão disponíveis
    e usa os que funcionam no sistema operacional do usuário.
    """

    def __init__(self, engine, settings, rest_port: int = 7070, api_token: str = ""):
        self.engine = engine
        self.settings = settings
        self.rest_port = rest_port
        self.api_token = api_token
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        self._notifier = Notifier()
        self._tray = TrayIcon(self)
        self._chat = ChatWindow(rest_port, api_token)
        self._quick = QuickInputWindow(rest_port, api_token)
        self._hotkey = GlobalHotkey("ctrl+space", self.show_quick_input)
        self._hotkey_alt = GlobalHotkey("ctrl+shift+o", self.open_chat_window)

    async def initialize(self) -> None:
        self._loop = asyncio.get_running_loop()
        logger.info("Desktop app inicializando...")

    def start(self) -> None:
        """Inicia todos os componentes de interface."""
        tray_ok = self._tray.start()
        hotkey_ok = self._hotkey.start()
        hotkey_ok2 = self._hotkey_alt.start()

        caps = []
        if tray_ok:
            caps.append("bandeja")
        if hotkey_ok:
            caps.append("Ctrl+Espaço")
        if hotkey_ok2:
            caps.append("Ctrl+Shift+O")
        if not caps:
            caps.append("modo minimal (sem interface gráfica)")

        logger.info(f"Desktop app ativo | {', '.join(caps)}")

        self.notify("Órion operacional", "Clique no ícone da bandeja ou use Ctrl+Espaço")

    async def open_chat_window(self) -> None:
        """Abre janela principal de chat."""
        self._chat.open()

    async def show_quick_input(self) -> None:
        """Mostra caixa de comando rápido."""
        self._quick.show()

    async def show_status_notification(self) -> None:
        """Mostra notificação com status do sistema."""
        try:
            stats = self.engine.security.session_stats
            msg = (
                f"Autonomia: {stats.get('autonomy_level', '?')}\n"
                f"Calls: {stats.get('total_calls', 0)} | "
                f"Bloqueadas: {stats.get('blocked', 0)}"
            )
        except Exception:
            msg = "Orion operacional"
        self.notify("Status do Orion", msg)

    def notify(self, title: str, message: str, urgent: bool = False, timeout: int = 5) -> None:
        """Envia notificação nativa."""
        self._notifier.notify(title, message, timeout, urgent)

    def notify_task_complete(self, task_name: str, success: bool) -> None:
        """Notificação específica para tarefa agendada concluída."""
        if success:
            self.notify("Orion — Tarefa Concluída", f"OK: {task_name[:60]}")
        else:
            self.notify("Orion — Tarefa Falhou", f"Falha: {task_name[:60]}", urgent=True)

    async def shutdown(self) -> None:
        self._hotkey.stop()
        self._hotkey_alt.stop()
        self._tray.stop()
        self.notify("Orion", "Encerrando...")
        logger.info("Desktop app encerrado")

    @property
    def capabilities(self) -> dict:
        return {
            "tray": self._tray._available,
            "hotkey": self._hotkey._available,
            "webview_chat": self._chat._available,
            "notifications": self._notifier._backend,
            "platform": platform.system(),
        }
