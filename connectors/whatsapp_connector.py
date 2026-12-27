"""
connectors/whatsapp_connector.py — Conector WhatsApp

Usa a WhatsApp Business Cloud API (Meta/oficial).
Recebe mensagens via webhook HTTP e envia via API REST.

IMPORTANTE: Esta é a única API oficial do WhatsApp.
APIs não-oficiais (whatsapp-web.js, Baileys) funcionam
mas violam os Termos de Serviço do WhatsApp e podem
resultar em banimento do número.

Configuração necessária:
  1. Conta de desenvolvedor Meta: developers.facebook.com
  2. App Meta com "WhatsApp" adicionado
  3. Número de telefone verificado no WhatsApp Business
  4. Token de acesso permanente

Configuração (orion.yaml):
  connectors:
    whatsapp:
      token: "EAAxxxxxxx"       # Token de acesso permanente
      phone_number_id: "123456" # ID do número de telefone no Meta
      verify_token: "meu-token" # Token de verificação do webhook (você define)
      webhook_port: 7075        # Porta para receber webhooks

Fluxo:
  [Meta Cloud] → POST /webhook → [Órion] → processa → [Meta Cloud] → [usuário]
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

logger = get_logger("orion.connectors.whatsapp")


class WhatsAppConnector(BaseConnector):
    """
    Conector WhatsApp via Meta Business Cloud API.

    Inicia um servidor HTTP local para receber webhooks da Meta.
    Envia mensagens via Graph API.
    """

    API_URL = "https://graph.facebook.com/v18.0"
    MAX_MESSAGE_LENGTH = 4096

    def __init__(self, config: dict):
        super().__init__(config)
        self.token = config.get("token", "")
        self.phone_number_id = config.get("phone_number_id", "")
        self.verify_token = config.get("verify_token", "orion-verify")
        self.port = config.get("webhook_port", 7075)
        self._server: Optional[HTTPServer] = None
        self._server_thread: Optional[Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    async def start(self) -> None:
        if not self.token or not self.phone_number_id:
            logger.error("WhatsApp: token e phone_number_id são obrigatórios")
            return

        self._loop = asyncio.get_running_loop()
        self._running = True

        connector_ref = self
        loop_ref = self._loop

        class WebhookHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                """Verificação do webhook pela Meta."""
                params = parse_qs(urlparse(self.path).query)
                mode = params.get("hub.mode", [""])[0]
                challenge = params.get("hub.challenge", [""])[0]
                token = params.get("hub.verify_token", [""])[0]

                if mode == "subscribe" and token == connector_ref.verify_token:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(challenge.encode())
                    logger.info("WhatsApp webhook verificado pela Meta")
                else:
                    self.send_response(403)
                    self.end_headers()

            def do_POST(self):
                """Recebe mensagens enviadas pelo usuário."""
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length) or b"{}")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")

                asyncio.run_coroutine_threadsafe(connector_ref._handle_payload(payload), loop_ref)

        self._server = HTTPServer(("0.0.0.0", self.port), WebhookHandler)
        self._server_thread = Thread(
            target=self._server.serve_forever, daemon=True, name="orion.whatsapp.webhook"
        )
        self._server_thread.start()
        logger.info(
            f"WhatsApp webhook em http://0.0.0.0:{self.port}/webhook\n"
            f"  Configure no Meta Developers:\n"
            f"  URL: https://seu-ip:{self.port}/webhook\n"
            f"  Verify token: {self.verify_token}"
        )

    async def stop(self) -> None:
        self._running = False
        if self._server:
            self._server.shutdown()
        logger.info("WhatsApp connector parado")

    async def _handle_payload(self, payload: dict) -> None:
        """Processa payload de webhook da Meta."""
        try:
            for entry in payload.get("entry", []):
                for change in entry.get("changes", []):
                    value = change.get("value", {})
                    messages = value.get("messages", [])
                    contacts = {
                        c["wa_id"]: c.get("profile", {}).get("name", "")
                        for c in value.get("contacts", [])
                    }
                    for msg in messages:
                        await self._process_message(msg, contacts)
        except Exception as e:
            logger.error(f"WhatsApp payload: {e}")

    async def _process_message(self, msg: dict, contacts: dict) -> None:
        msg_type = msg.get("type", "text")
        user_id = msg.get("from", "")
        username = contacts.get(user_id, "")

        text = ""
        media_url = ""
        media_type = ""

        if msg_type == "text":
            text = msg.get("text", {}).get("body", "")
        elif msg_type == "image":
            media_url = await self._get_media_url(msg["image"]["id"])
            media_type = "image"
            text = msg["image"].get("caption", "[imagem enviada]")
        elif msg_type == "audio":
            media_type = "audio"
            text = "[áudio enviado]"
        elif msg_type == "video":
            media_type = "video"
            text = msg.get("video", {}).get("caption", "[vídeo enviado]")
        elif msg_type == "document":
            fname = msg.get("document", {}).get("filename", "arquivo")
            media_type = "document"
            text = f"[documento: {fname}]"
        elif msg_type == "interactive":
            inter = msg.get("interactive", {})
            if inter.get("type") == "button_reply":
                text = inter["button_reply"]["title"]
            elif inter.get("type") == "list_reply":
                text = inter["list_reply"]["title"]

        if not text:
            return

        incoming = IncomingMessage(
            platform="whatsapp",
            user_id=user_id,
            chat_id=user_id,
            text=text,
            username=username,
            media_url=media_url,
            media_type=media_type,
            raw=msg,
        )
        await self._deliver(incoming)

    async def _get_media_url(self, media_id: str) -> str:
        """Obtém URL temporária de mídia do WhatsApp."""
        loop = asyncio.get_running_loop()

        def _call():
            req = urllib.request.Request(
                f"{self.API_URL}/{media_id}",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read()).get("url", "")

        try:
            return await loop.run_in_executor(None, _call)
        except Exception:
            return ""

    async def send_message(self, msg: OutgoingMessage) -> None:
        """Envia mensagem via WhatsApp Cloud API."""
        text = msg.text
        chunks = [text[i : i + 4096] for i in range(0, len(text), 4096)]

        for chunk in chunks:
            payload = {
                "messaging_product": "whatsapp",
                "to": msg.chat_id,
                "type": "text",
                "text": {"preview_url": False, "body": chunk},
            }

            if msg.buttons:
                btns = msg.buttons[:3]
                payload = {
                    "messaging_product": "whatsapp",
                    "to": msg.chat_id,
                    "type": "interactive",
                    "interactive": {
                        "type": "button",
                        "body": {"text": chunk},
                        "action": {
                            "buttons": [
                                {"type": "reply", "reply": {"id": str(i), "title": b["label"][:20]}}
                                for i, b in enumerate(btns)
                            ]
                        },
                    },
                }

            await self._graph_post("messages", payload)

    async def send_template(self, to: str, template_name: str, language: str = "pt_BR") -> None:
        """Envia mensagem usando template aprovado pela Meta."""
        await self._graph_post(
            "messages",
            {
                "messaging_product": "whatsapp",
                "to": to,
                "type": "template",
                "template": {
                    "name": template_name,
                    "language": {"code": language},
                },
            },
        )

    async def mark_as_read(self, message_id: str) -> None:
        """Marca mensagem como lida."""
        await self._graph_post(
            "messages",
            {
                "messaging_product": "whatsapp",
                "status": "read",
                "message_id": message_id,
            },
        )

    async def _graph_post(self, endpoint: str, payload: dict) -> dict:
        loop = asyncio.get_running_loop()

        def _call():
            url = f"{self.API_URL}/{self.phone_number_id}/{endpoint}"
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
                logger.error(f"WhatsApp API: HTTP {e.code} — {body[:200]}")
                return {"error": body}
            except Exception as e:
                logger.error(f"WhatsApp API: {e}")
                return {"error": str(e)}

        return await loop.run_in_executor(None, _call)
