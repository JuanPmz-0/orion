"""
connectors/instagram_connector.py — Conector Instagram

Usa a Instagram Graph API (Meta/oficial) para Direct Messages.

Funciona APENAS para contas Instagram Business/Creator
conectadas a uma Página do Facebook.
NÃO funciona para contas pessoais comuns.

Configuração necessária:
  1. Conta Instagram Business ou Creator
  2. Conectar ao Facebook Business Manager
  3. App Meta com permissões: instagram_manage_messages, pages_messaging
  4. Token de longa duração (long-lived token)

Configuração (orion.yaml):
  connectors:
    instagram:
      token: "EAAxxxxxxx"       # Token de página (long-lived)
      ig_account_id: "12345"    # ID da conta Instagram
      verify_token: "meu-token"
      webhook_port: 7076

O que o Orion pode fazer:
  - Responder DMs automaticamente
  - Detectar menções em stories (tipo "@meubot faça X")
  - Responder comentários em posts (com configuração adicional)

Limitações da API oficial:
  - Não pode enviar mensagens primeiro (somente responder)
  - Janela de 24h para responder após o usuário contatar
  - Mensagens de template para reabrir conversa após 24h
"""

from __future__ import annotations

import asyncio
import json
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Optional
from urllib.parse import parse_qs, urlparse

from connectors.message_router import BaseConnector, IncomingMessage, OutgoingMessage
from utils.logger import get_logger

logger = get_logger("orion.connectors.instagram")


class InstagramConnector(BaseConnector):
    """
    Conector Instagram DM via Meta Graph API.
    Arquitetura idêntica ao WhatsApp — webhook HTTP + Graph API.
    """

    API_URL = "https://graph.facebook.com/v18.0"
    MAX_MESSAGE_LENGTH = 1000

    def __init__(self, config: dict):
        super().__init__(config)
        self.token = config.get("token", "")
        self.ig_account_id = config.get("ig_account_id", "")
        self.verify_token = config.get("verify_token", "orion-verify-ig")
        self.port = config.get("webhook_port", 7076)
        self._server: Optional[HTTPServer] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    async def start(self) -> None:
        if not self.token or not self.ig_account_id:
            logger.error("Instagram: token e ig_account_id são obrigatórios")
            return

        self._loop = asyncio.get_running_loop()
        self._running = True
        connector_ref = self
        loop_ref = self._loop

        class WebhookHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                params = parse_qs(urlparse(self.path).query)
                mode = params.get("hub.mode", [""])[0]
                challenge = params.get("hub.challenge", [""])[0]
                token = params.get("hub.verify_token", [""])[0]
                if mode == "subscribe" and token == connector_ref.verify_token:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(challenge.encode())
                    logger.info("Instagram webhook verificado pela Meta")
                else:
                    self.send_response(403)
                    self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length) or b"{}")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")
                asyncio.run_coroutine_threadsafe(connector_ref._handle_payload(payload), loop_ref)

        self._server = HTTPServer(("0.0.0.0", self.port), WebhookHandler)
        Thread(
            target=self._server.serve_forever, daemon=True, name="orion.instagram.webhook"
        ).start()

        logger.info(
            f"Instagram webhook em http://0.0.0.0:{self.port}/webhook\n"
            f"  Verify token: {self.verify_token}\n"
            f"  Conta Instagram ID: {self.ig_account_id}"
        )

    async def stop(self) -> None:
        self._running = False
        if self._server:
            self._server.shutdown()
        logger.info("Instagram connector parado")

    async def _handle_payload(self, payload: dict) -> None:
        """Processa payload de webhook do Instagram (Messenger API for Instagram)."""
        try:
            for entry in payload.get("entry", []):
                for messaging in entry.get("messaging", []):
                    await self._handle_dm(messaging)

                for change in entry.get("changes", []):
                    if change.get("field") == "mentions":
                        await self._handle_mention(change["value"])
        except Exception as e:
            logger.error(f"Instagram payload: {e}")

    async def _handle_dm(self, messaging: dict) -> None:
        """Processa Direct Message recebida."""
        sender_id = messaging.get("sender", {}).get("id", "")
        if sender_id == self.ig_account_id:
            return

        msg = messaging.get("message", {})
        text = msg.get("text", "")
        media_url = ""
        media_type = ""

        attachments = msg.get("attachments", [])
        for att in attachments:
            att_type = att.get("type", "")
            if att_type in ("image", "video", "audio"):
                media_url = att.get("payload", {}).get("url", "")
                media_type = att_type
                if not text:
                    text = f"[{att_type} enviado]"

        if not text:
            return

        incoming = IncomingMessage(
            platform="instagram",
            user_id=sender_id,
            chat_id=sender_id,
            text=text,
            media_url=media_url,
            media_type=media_type,
            raw=messaging,
        )
        await self._deliver(incoming)

    async def _handle_mention(self, value: dict) -> None:
        """Processa menção em story ou comentário."""
        media_id = value.get("media_id", "")
        sender_id = value.get("from", {}).get("id", "")
        text = value.get("text", "")
        if not text or not sender_id:
            return

        incoming = IncomingMessage(
            platform="instagram",
            user_id=sender_id,
            chat_id=sender_id,
            text=f"[menção em story/post]: {text}",
            raw=value,
        )
        await self._deliver(incoming)

    async def send_message(self, msg: OutgoingMessage) -> None:
        """Envia DM via Messenger API for Instagram."""
        text = msg.text
        chunks = [
            text[i : i + self.MAX_MESSAGE_LENGTH]
            for i in range(0, len(text), self.MAX_MESSAGE_LENGTH)
        ]

        for chunk in chunks:
            payload = {
                "recipient": {"id": msg.chat_id},
                "message": {"text": chunk},
                "messaging_type": "RESPONSE",
            }
            await self._graph_post(f"{self.ig_account_id}/messages", payload)

    async def send_quick_replies(self, chat_id: str, text: str, options: list[str]) -> None:
        """Envia mensagem com respostas rápidas (botões)."""
        payload = {
            "recipient": {"id": chat_id},
            "message": {
                "text": text,
                "quick_replies": [
                    {"content_type": "text", "title": opt, "payload": opt} for opt in options[:11]
                ],
            },
        }
        await self._graph_post(f"{self.ig_account_id}/messages", payload)

    async def _graph_post(self, endpoint: str, payload: dict) -> dict:
        loop = asyncio.get_running_loop()

        def _call():
            url = f"{self.API_URL}/{endpoint}"
            data = json.dumps(payload).encode()
            req = urllib.request.Request(
                url,
                data=data,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")
                logger.error(f"Instagram API: HTTP {e.code} — {body[:200]}")
                return {"error": body}
            except Exception as e:
                logger.error(f"Instagram API: {e}")
                return {"error": str(e)}

        return await loop.run_in_executor(None, _call)
