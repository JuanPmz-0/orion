"""
tools/browser_tools.py — Controle completo de navegador via Playwright

Ponto 1: Ferramentas Reais de Execução — Browser
Registra tools: browser.navigate, browser.click, browser.type_text,
browser.extract_text, browser.screenshot, browser.fill_form,
browser.get_elements, browser.wait_for, browser.execute_script
"""

from __future__ import annotations
import asyncio
import base64
import json
from typing import Optional
from utils.logger import get_logger

logger = get_logger("orion.tools.browser")


class BrowserSession:
    """Sessão persistente do Playwright. Singleton por processo."""

    _instance: Optional["BrowserSession"] = None
    _lock = asyncio.Lock()

    def __init__(self):
        self._playwright = None
        self._browser = None
        self._page = None
        self._ready = False

    @classmethod
    async def get(cls) -> "BrowserSession":
        async with cls._lock:
            if cls._instance is None:
                cls._instance = BrowserSession()
            if not cls._instance._ready:
                await cls._instance._start()
            return cls._instance

    async def _start(self) -> None:
        try:
            from playwright.async_api import async_playwright

            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            ctx = await self._browser.new_context(
                viewport={"width": 1280, "height": 800},
                user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            )
            self._page = await ctx.new_page()
            self._ready = True
            logger.info("Playwright browser session started")
        except ImportError:
            logger.warning(
                "playwright não instalado. pip install playwright && playwright install chromium"
            )
            self._ready = False
        except Exception as e:
            logger.error(f"Browser session error: {e}")
            self._ready = False

    @property
    def page(self):
        return self._page

    @property
    def ready(self) -> bool:
        return self._ready

    async def close(self) -> None:
        try:
            if self._browser:
                await self._browser.close()
            if self._playwright:
                await self._playwright.stop()
            self._ready = False
            BrowserSession._instance = None
        except Exception:
            pass


async def browser_navigate(
    url: str, wait_until: str = "domcontentloaded", timeout: int = 15000
) -> dict:
    """Navega para uma URL e retorna título e URL final."""
    s = await BrowserSession.get()
    if not s.ready:
        return {"success": False, "error": "Playwright não disponível"}
    try:
        resp = await s.page.goto(url, wait_until=wait_until, timeout=timeout)
        title = await s.page.title()
        return {
            "success": True,
            "url": s.page.url,
            "title": title,
            "status": resp.status if resp else 0,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


async def browser_click(selector: str = "", x: int = 0, y: int = 0, timeout: int = 5000) -> dict:
    """Clica num elemento CSS/XPath ou coordenadas."""
    s = await BrowserSession.get()
    if not s.ready:
        return {"success": False, "error": "Playwright não disponível"}
    try:
        if selector:
            await s.page.click(selector, timeout=timeout)
        else:
            await s.page.mouse.click(x, y)
        return {"success": True, "selector": selector or f"({x},{y})"}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def browser_type_text(
    selector: str, text: str, clear_first: bool = True, delay: int = 30
) -> dict:
    """Digita texto num campo de formulário."""
    s = await BrowserSession.get()
    if not s.ready:
        return {"success": False, "error": "Playwright não disponível"}
    try:
        if clear_first:
            await s.page.fill(selector, "")
        await s.page.type(selector, text, delay=delay)
        return {"success": True, "selector": selector, "chars": len(text)}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def browser_extract_text(selector: str = "body", max_chars: int = 5000) -> dict:
    """Extrai texto visível de um elemento ou da página toda."""
    s = await BrowserSession.get()
    if not s.ready:
        return {"success": False, "error": "Playwright não disponível"}
    try:
        el = await s.page.query_selector(selector)
        if not el:
            return {"success": False, "error": f"Elemento não encontrado: {selector}"}
        text = await el.inner_text()
        return {"success": True, "text": text[:max_chars], "truncated": len(text) > max_chars}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def browser_screenshot(save_path: str = "") -> dict:
    """Tira screenshot da página atual. Retorna base64 ou salva em arquivo."""
    s = await BrowserSession.get()
    if not s.ready:
        return {"success": False, "error": "Playwright não disponível"}
    try:
        if save_path:
            await s.page.screenshot(path=save_path, full_page=False)
            return {"success": True, "path": save_path}
        else:
            data = await s.page.screenshot(full_page=False)
            b64 = base64.b64encode(data).decode()
            return {"success": True, "base64": b64, "bytes": len(data)}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def browser_fill_form(fields: dict, submit_selector: str = "") -> dict:
    """
    Preenche múltiplos campos de um formulário.
    fields = {"#email": "user@email.com", "#password": "secret"}
    """
    s = await BrowserSession.get()
    if not s.ready:
        return {"success": False, "error": "Playwright não disponível"}
    results = {}
    try:
        for selector, value in fields.items():
            await s.page.fill(selector, str(value))
            results[selector] = "filled"
        if submit_selector:
            await s.page.click(submit_selector)
            results["submitted"] = True
        return {"success": True, "fields": results}
    except Exception as e:
        return {"success": False, "error": str(e), "partial": results}


async def browser_get_elements(selector: str, attribute: str = "text", limit: int = 20) -> dict:
    """Lista elementos que batem com o seletor CSS."""
    s = await BrowserSession.get()
    if not s.ready:
        return {"success": False, "error": "Playwright não disponível"}
    try:
        elements = await s.page.query_selector_all(selector)
        results = []
        for el in elements[:limit]:
            if attribute == "text":
                val = await el.inner_text()
            elif attribute == "href":
                val = await el.get_attribute("href") or ""
            elif attribute == "value":
                val = await el.get_attribute("value") or ""
            else:
                val = await el.get_attribute(attribute) or ""
            results.append(val.strip())
        return {"success": True, "elements": results, "count": len(results)}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def browser_wait_for(selector: str = "", text: str = "", timeout: int = 5000) -> dict:
    """Aguarda elemento aparecer ou texto estar presente."""
    s = await BrowserSession.get()
    if not s.ready:
        return {"success": False, "error": "Playwright não disponível"}
    try:
        if selector:
            await s.page.wait_for_selector(selector, timeout=timeout)
        elif text:
            await s.page.wait_for_function(
                f"document.body.innerText.includes({json.dumps(text)})", timeout=timeout
            )
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def browser_execute_script(script: str) -> dict:
    """Executa JavaScript na página atual."""
    s = await BrowserSession.get()
    if not s.ready:
        return {"success": False, "error": "Playwright não disponível"}
    try:
        result = await s.page.evaluate(script)
        return {"success": True, "result": str(result)[:500]}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def browser_get_url() -> dict:
    """Retorna URL e título da página atual."""
    s = await BrowserSession.get()
    if not s.ready:
        return {"success": False, "error": "Playwright não disponível"}
    try:
        return {"success": True, "url": s.page.url, "title": await s.page.title()}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def browser_close_session() -> dict:
    """Fecha a sessão do browser."""
    s = BrowserSession._instance
    if s:
        await s.close()
    return {"success": True}


def register_browser_tools(registry) -> None:
    """Registra todas as browser tools no ToolRegistry."""
    from tools.tool_registry import ToolDefinition

    entries = [
        ("browser.navigate", "Navega para uma URL", browser_navigate, "low"),
        ("browser.click", "Clica em elemento CSS ou coordenada", browser_click, "medium"),
        ("browser.type_text", "Digita texto em campo de formulário", browser_type_text, "medium"),
        (
            "browser.extract_text",
            "Extrai texto visível de elemento/página",
            browser_extract_text,
            "safe",
        ),
        ("browser.screenshot", "Tira screenshot da página atual", browser_screenshot, "safe"),
        (
            "browser.fill_form",
            "Preenche formulário com múltiplos campos",
            browser_fill_form,
            "medium",
        ),
        (
            "browser.get_elements",
            "Lista elementos que batem com seletor CSS",
            browser_get_elements,
            "safe",
        ),
        ("browser.wait_for", "Aguarda elemento ou texto aparecer", browser_wait_for, "safe"),
        ("browser.execute_script", "Executa JavaScript na página", browser_execute_script, "high"),
        ("browser.get_url", "Retorna URL e título da página atual", browser_get_url, "safe"),
        ("browser.close_session", "Fecha sessão do browser", browser_close_session, "low"),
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
    logger.info(f"Browser tools registradas: {len(entries)}")
