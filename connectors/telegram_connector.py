"""
connectors/telegram_connector.py — Conector Telegram

Implementação completa sem dependências externas (usa urllib puro).
Usa long polling para receber mensagens em tempo real.

Configuração (orion.yaml):
  connectors:
    telegram:
      token: "123456:ABC-DEF..."
      allowed_users: []        # vazio = todos; lista de user_ids para whitelist
      parse_mode: "Markdown"   # Markdown | HTML | (vazio = texto puro)
      polling_timeout: 30
      max_connections: 40

Uso:
  connector = TelegramConnector({"token": "seu-token"})
  router.register_connector("telegram", connector)
  await connector.start()

Como obter o token:
  1. Fale com @BotFather no Telegram
  2. /newbot → escolha nome e username
  3. Copie o token fornecido
"""

from __future__ import annotations

import asyncio
import json
import urllib.request
import urllib.error
from typing import Optional

from connectors.message_router import BaseConnector, IncomingMessage, OutgoingMessage
from utils.logger import get_logger

logger = get_logger("orion.connectors.telegram")


class TelegramConnector(BaseConnector):
    """
    Conector Telegram via Bot API com long polling.
    Suporta: texto, fotos (com caption), documentos, voz.
    Envia: texto, Markdown, botões inline.
    """

    API_URL = "https://api.telegram.org/bot{token}/{method}"
    MAX_MESSAGE_LENGTH = 4096

    def __init__(self, config: dict):
        super().__init__(config)
        self.token = config.get("token", "")
        self.timeout = config.get("polling_timeout", 30)
        self._offset = 0
        self._poll_task: Optional[asyncio.Task] = None

    def _url(self, method: str) -> str:
        return self.API_URL.format(token=self.token, method=method)

    def _call(self, method: str, payload: dict = None) -> dict:
        """Chamada síncrona à API do Telegram (rodada em executor)."""
        url = self._url(method)
        data = json.dumps(payload or {}).encode()
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout + 5) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            logger.error(f"Telegram API {method}: HTTP {e.code} — {body[:200]}")
            return {"ok": False, "error": body}
        except Exception as e:
            logger.error(f"Telegram API {method}: {e}")
            return {"ok": False, "error": str(e)}

    async def _api(self, method: str, payload: dict = None) -> dict:
        """Versão async da chamada à API."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._call, method, payload or {})

    async def start(self) -> None:
        if not self.token:
            logger.error("Telegram: token não configurado")
            return

        me = await self._api("getMe")
        if not me.get("ok"):
            logger.error(f"Telegram: token inválido — {me.get('error', '')}")
            return

        name = me["result"]["username"]
        logger.info(f"Telegram bot iniciado: @{name}")
        self._running = True
        self._poll_task = asyncio.create_task(self._polling_loop(), name="orion.telegram.poll")

    async def stop(self) -> None:
        self._running = False
        if self._poll_task:
            self._poll_task.cancel()
        logger.info("Telegram connector parado")

    async def _polling_loop(self) -> None:
        """Recebe atualizações via long polling continuamente."""
        while self._running:
            try:
                updates = await self._api(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": self.timeout,
                        "allowed_updates": ["message", "callback_query"],
                    },
                )

                if not updates.get("ok"):
                    await asyncio.sleep(5)
                    continue

                for update in updates.get("result", []):
                    self._offset = update["update_id"] + 1
                    await self._handle_update(update)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Telegram polling: {e}")
                await asyncio.sleep(5)

    async def _handle_update(self, update: dict) -> None:
        """Converte um update do Telegram em IncomingMessage."""
        msg = update.get("message") or update.get("edited_message")
        cb = update.get("callback_query")

        if cb:
            await self._api("answerCallbackQuery", {"callback_query_id": cb["id"]})
            msg = cb.get("message", {})
            text = cb.get("data", "")
            chat_id = str(msg.get("chat", {}).get("id", ""))
            user_id = str(cb["from"]["id"])
            username = cb["from"].get("first_name", "")
        elif msg:
            text = msg.get("text", "")
            chat_id = str(msg["chat"]["id"])
            user_id = str(msg["from"]["id"])
            username = msg["from"].get("first_name", "")

            if not text and msg.get("photo"):
                text = msg.get("caption", "[imagem enviada]")
            elif not text and msg.get("voice"):
                text = "[áudio enviado — transcrição não disponível sem Whisper]"
            elif not text and msg.get("document"):
                fname = msg["document"].get("file_name", "arquivo")
                text = f"[documento enviado: {fname}]"

            if not text:
                return
        else:
            return

        incoming = IncomingMessage(
            platform="telegram",
            user_id=user_id,
            chat_id=chat_id,
            text=text,
            username=username,
            is_group=msg.get("chat", {}).get("type") in ("group", "supergroup"),
            raw=update,
        )
        await self._deliver(incoming)

    async def send_message(self, msg: OutgoingMessage) -> None:
        """Envia mensagem para um chat do Telegram."""
        text = msg.text
        chunks = self._split_text(text, self.MAX_MESSAGE_LENGTH)

        for i, chunk in enumerate(chunks):
            payload = {
                "chat_id": msg.chat_id,
                "text": chunk,
                "parse_mode": self.config.get("parse_mode", ""),
            }
            if msg.reply_to_message_id and i == 0:
                payload["reply_to_message_id"] = msg.reply_to_message_id

            if msg.buttons and i == len(chunks) - 1:
                payload["reply_markup"] = {
                    "inline_keyboard": [
                        [{"text": b["label"], "callback_data": b["callback"]} for b in msg.buttons]
                    ]
                }

            result = await self._api("sendMessage", payload)
            if not result.get("ok"):
                logger.error(f"Telegram sendMessage: {result.get('error', '')[:100]}")

    async def send_typing(self, chat_id: str) -> None:
        """Mostra indicador 'digitando...' enquanto processa."""
        await self._api("sendChatAction", {"chat_id": chat_id, "action": "typing"})

    async def set_webhook(self, webhook_url: str) -> bool:
        """Configura webhook em vez de long polling (para servidores com HTTPS)."""
        result = await self._api("setWebhook", {"url": webhook_url})
        ok = result.get("ok", False)
        logger.info(f"Telegram webhook {'configurado' if ok else 'falhou'}: {webhook_url}")
        return ok

    @staticmethod
    def _split_text(text: str, max_len: int) -> list[str]:
        """Divide texto longo em chunks respeitando linhas."""
        if len(text) <= max_len:
            return [text]
        chunks = []
        while text:
            if len(text) <= max_len:
                chunks.append(text)
                break
            split_at = text.rfind("\n", 0, max_len)
            if split_at == -1:
                split_at = max_len
            chunks.append(text[:split_at])
            text = text[split_at:].lstrip("\n")
        return chunks
