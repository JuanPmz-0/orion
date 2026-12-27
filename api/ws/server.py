"""
api/ws/server.py — WebSocket Server do Orion

Ponto 9: Streaming em tempo real para mobile

Enquanto o REST é request/response, o WebSocket permite:
  - Streaming de status enquanto o Orion processa
  - Notificações push quando um goal é concluído
  - Monitoramento ao vivo de execuções
  - Conversação de voz em tempo real

Protocolo (JSON sobre WebSocket):
  Cliente → Servidor:
    {"type": "query",   "input": "texto"}
    {"type": "confirm", "session_id": "...", "approved": true}
    {"type": "cancel",  "session_id": "..."}
    {"type": "ping"}

  Servidor → Cliente:
    {"type": "status",   "message": "..."}       streaming de progresso
    {"type": "result",   "data": {...}}           resultado final
    {"type": "confirm",  "prompt": "..."}         pede confirmação
    {"type": "error",    "message": "..."}
    {"type": "notification", "event": "..."}     eventos assíncronos
    {"type": "pong"}

Implementação sem dependências externas:
  Usa websockets stdlib handshake manual sobre asyncio.
  Para produção: pip install websockets (melhora robustez).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
from typing import Optional, Set

from api.net_guard import tokens_match
from utils.logger import get_logger


def _extract_token(request_str: str) -> str:
    """Lê o token do header X-Orion-Token ou do query param ?token= (só na 1ª linha)."""
    from urllib.parse import parse_qs, urlparse

    lines = request_str.split("\r\n")
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name.strip().lower() == "x-orion-token":
            return value.strip()
    parts = lines[0].split(" ")
    if len(parts) >= 2:
        return (parse_qs(urlparse(parts[1]).query).get("token") or [""])[0]
    return ""


logger = get_logger("orion.api.ws")


WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_handshake_response(key: str) -> bytes:
    accept = base64.b64encode(hashlib.sha1((key + WS_MAGIC).encode()).digest()).decode()
    return (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
    ).encode()


def _ws_encode(message: str) -> bytes:
    """Encode string as WebSocket text frame (server→client, no masking)."""
    payload = message.encode("utf-8")
    n = len(payload)
    if n <= 125:
        header = bytes([0x81, n])
    elif n <= 65535:
        header = bytes([0x81, 126]) + struct.pack(">H", n)
    else:
        header = bytes([0x81, 127]) + struct.pack(">Q", n)
    return header + payload


def _ws_decode(data: bytes) -> Optional[str]:
    """Decode WebSocket frame from client (with masking)."""
    if len(data) < 2:
        return None
    fin = data[0] & 0x80
    opcode = data[0] & 0x0F
    if opcode == 8:
        return None
    if opcode == 9:
        return "__ping__"
    masked = data[1] & 0x80
    length = data[1] & 0x7F
    offset = 2
    if length == 126:
        length = struct.unpack(">H", data[2:4])[0]
        offset = 4
    elif length == 127:
        length = struct.unpack(">Q", data[2:10])[0]
        offset = 10
    if masked:
        mask = data[offset : offset + 4]
        offset += 4
        payload = bytes(data[offset + i] ^ mask[i % 4] for i in range(length))
    else:
        payload = data[offset : offset + length]
    return payload.decode("utf-8", errors="replace")


class WSClient:
    def __init__(self, reader, writer, client_id: str):
        self.id = client_id
        self.reader = reader
        self.writer = writer
        self._closed = False

    async def send(self, data: dict) -> None:
        if self._closed:
            return
        try:
            msg = json.dumps(data, default=str, ensure_ascii=False)
            self.writer.write(_ws_encode(msg))
            await self.writer.drain()
        except Exception:
            self._closed = True

    async def recv(self) -> Optional[dict]:
        try:
            raw = await asyncio.wait_for(self.reader.read(4096), timeout=60)
            if not raw:
                return None
            text = _ws_decode(raw)
            if text == "__ping__":
                await self.send({"type": "pong"})
                return None
            if text is None:
                return None
            return json.loads(text)
        except (asyncio.TimeoutError, json.JSONDecodeError):
            return None
        except Exception:
            self._closed = True
            return None

    async def close(self) -> None:
        self._closed = True
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


class OrionWSServer:
    """
    Servidor WebSocket para streaming em tempo real.

    Suporta múltiplos clientes simultâneos.
    Cada cliente recebe status updates enquanto o engine processa.

    Uso:
        ws = OrionWSServer(engine, settings)
        await ws.start(host="0.0.0.0", port=7071)
    """

    def __init__(
        self,
        engine,
        settings,
        voice=None,
        host: str = "127.0.0.1",
        port: int = 7071,
        token: Optional[str] = None,
    ):
        self.engine = engine
        self.settings = settings
        self.voice = voice
        self.host = host
        self.port = port
        self.token = token
        self._clients: Set[WSClient] = set()
        self._server = None

    async def start(self) -> None:
        from api.net_guard import ensure_safe_bind

        ensure_safe_bind(self.host, self.token)
        self._server = await asyncio.start_server(
            self._handle_connection,
            self.host,
            self.port,
        )
        from api.net_guard import is_loopback
        local_ip = self.host if is_loopback(self.host) else self._get_local_ip()
        logger.info(f"WebSocket server: ws://{local_ip}:{self.port}")

    async def broadcast(self, data: dict) -> None:
        """Envia mensagem para todos os clientes conectados."""
        if not self._clients:
            return
        dead = set()
        for client in list(self._clients):
            await client.send(data)
            if client._closed:
                dead.add(client)
        self._clients -= dead

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request = await asyncio.wait_for(reader.read(2048), timeout=5)
            request_str = request.decode("utf-8", errors="replace")

            if self.token:
                if not tokens_match(self.token, _extract_token(request_str)):
                    writer.write(b"HTTP/1.1 401 Unauthorized\r\n\r\n")
                    await writer.drain()
                    writer.close()
                    return

            key = ""
            for line in request_str.split("\r\n"):
                if "Sec-WebSocket-Key:" in line:
                    key = line.split(": ", 1)[1].strip()
                    break
            if not key:
                writer.close()
                return

            writer.write(_ws_handshake_response(key))
            await writer.drain()

        except Exception as e:
            logger.debug(f"WS handshake error: {e}")
            try:
                writer.close()
            except Exception:
                pass
            return

        client_id = f"ws_{id(writer)}"
        client = WSClient(reader, writer, client_id)
        self._clients.add(client)
        logger.info(f"WS client connected: {client_id} ({len(self._clients)} total)")

        await client.send(
            {
                "type": "connected",
                "message": "Orion WebSocket ativo",
                "version": self.settings.version,
            }
        )

        try:
            await self._client_loop(client)
        finally:
            self._clients.discard(client)
            await client.close()
            logger.info(f"WS client disconnected: {client_id}")

    async def _client_loop(self, client: WSClient) -> None:
        """Processa mensagens de um cliente."""
        pending_ctx = None

        while not client._closed:
            msg = await client.recv()
            if msg is None:
                continue

            msg_type = msg.get("type", "")

            if msg_type == "ping":
                await client.send({"type": "pong"})

            elif msg_type == "query":
                user_input = msg.get("input", "").strip()
                if not user_input:
                    await client.send({"type": "error", "message": "'input' vazio"})
                    continue

                await client.send({"type": "status", "message": "Processando..."})

                try:
                    async for status in self.engine.process_stream(user_input):
                        await client.send({"type": "status", "message": status})

                    ctx = await self.engine.process(user_input)

                    if ctx.requires_confirmation:
                        pending_ctx = ctx
                        await client.send(
                            {
                                "type": "confirm",
                                "session_id": ctx.session_id,
                                "prompt": ctx.confirmation_prompt,
                            }
                        )
                    else:
                        response = await self.engine.synthesize_response(ctx)
                        await client.send(
                            {
                                "type": "result",
                                "session_id": ctx.session_id,
                                "response": response or "Executado.",
                                "completed": ctx.completed,
                                "results": ctx.execution_results[:10],
                                "errors": ctx.errors,
                            }
                        )
                except Exception as e:
                    await client.send({"type": "error", "message": str(e)})

            elif msg_type == "confirm":
                if pending_ctx is None:
                    await client.send(
                        {"type": "error", "message": "Nenhuma ação aguardando confirmação"}
                    )
                    continue
                approved = msg.get("approved", False)
                try:
                    ctx = await self.engine.resume_with_confirmation(pending_ctx, approved)
                    pending_ctx = None
                    response = await self.engine.synthesize_response(ctx)
                    await client.send(
                        {
                            "type": "result",
                            "approved": approved,
                            "response": response or ("Executado." if approved else "Cancelado."),
                            "completed": ctx.completed,
                            "results": ctx.execution_results[:10],
                        }
                    )
                except Exception as e:
                    await client.send({"type": "error", "message": str(e)})

            elif msg_type == "cancel":
                if pending_ctx:
                    await self.engine.resume_with_confirmation(pending_ctx, False)
                    pending_ctx = None
                await client.send({"type": "result", "response": "Cancelado.", "completed": True})

            elif msg_type == "status_request":
                await client.send(
                    {
                        "type": "status",
                        "autonomy_level": self.settings.autonomy_level.value,
                        "version": self.settings.version,
                    }
                )

    def _get_local_ip(self) -> str:
        import socket

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                return s.getsockname()[0]
        except Exception:
            return "localhost"

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for client in list(self._clients):
            await client.close()
        logger.info("WebSocket server parado")
