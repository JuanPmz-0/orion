"""
connectors/message_router.py — Roteador Central de Mensagens

Ponto 2 do Roadmap v2: Conectores Externos

Arquitetura:
  [WhatsApp/Telegram/Instagram] → [Conector] → [MessageRouter] → [Orion Engine]
                                                                        ↓
  [WhatsApp/Telegram/Instagram] ← [Conector] ← [MessageRouter] ← [Resposta]

O MessageRouter:
  - Recebe mensagens de qualquer plataforma via fila asyncio
  - Envia para o engine do Órion processar
  - Retorna a resposta para a plataforma de origem
  - Mantém histórico de conversa por usuário (memória de contexto)
  - Aplica filtros (whitelist, rate limiting, comandos especiais)
  - Persiste em disco para sobreviver a reinícios

Cada conector é independente e pode ser ativado/desativado
sem afetar os outros ou o Órion principal.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from utils.logger import get_logger

logger = get_logger("orion.connectors.router")


@dataclass
class IncomingMessage:
    """Mensagem recebida de qualquer plataforma."""

    platform: str
    user_id: str
    chat_id: str
    text: str
    username: str = ""
    media_url: str = ""
    media_type: str = ""
    is_group: bool = False
    reply_to: str = ""
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    raw: dict = field(default_factory=dict)


@dataclass
class OutgoingMessage:
    """Resposta a ser enviada para a plataforma."""

    platform: str
    chat_id: str
    text: str
    reply_to_message_id: str = ""
    buttons: list = field(default_factory=list)
    image_path: str = ""
    parse_mode: str = "text"


@dataclass
class ConversationContext:
    """Histórico de conversa com um usuário específico."""

    user_id: str
    platform: str
    messages: list = field(default_factory=list)
    last_active: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    metadata: dict = field(default_factory=dict)

    def add(self, role: str, content: str) -> None:
        self.messages.append(
            {
                "role": role,
                "content": content[:500],
                "ts": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            }
        )
        if len(self.messages) > 20:
            self.messages = self.messages[-20:]
        self.last_active = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()

    def to_context_string(self) -> str:
        """Formata histórico para incluir no prompt do Órion."""
        if not self.messages:
            return ""
        lines = [f"Conversa anterior com {self.platform}/{self.user_id}:"]
        for m in self.messages[-6:]:
            role = "Usuário" if m["role"] == "user" else "Orion"
            lines.append(f"  {role}: {m['content'][:200]}")
        return "\n".join(lines)


class MessageRouter:
    """
    Roteador central que conecta todos os mensageiros ao Órion.

    Uso:
        router = MessageRouter(engine, settings)
        await router.initialize()

        # Registrar conectores
        router.register_connector("telegram", telegram_connector)
        router.register_connector("whatsapp", whatsapp_connector)

        # Iniciar processamento
        router.start()
    """

    RATE_LIMIT_MSGS = 10
    RATE_LIMIT_WINDOW = 60
    MAX_MSG_LENGTH = 4000

    def __init__(self, engine, settings):
        self.engine = engine
        self.settings = settings
        self._queue: asyncio.Queue = asyncio.Queue()
        self._connectors: dict[str, "BaseConnector"] = {}
        self._contexts: dict[str, ConversationContext] = {}
        self._rate: dict[str, list] = {}
        self._whitelist: set = set()
        self._blacklist: set = set()
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._persist_path: Optional[Path] = None
        self._msg_count = 0
        self._callbacks: list[Callable] = []

    async def initialize(self) -> None:
        data_dir = Path(self.settings.memory.db_path).parent
        self._persist_path = data_dir / "connector_contexts.json"
        await self._load_contexts()
        logger.info("MessageRouter inicializado")

    def register_connector(self, name: str, connector: "BaseConnector") -> None:
        self._connectors[name] = connector
        connector.set_router(self)
        logger.info(f"Conector registrado: {name}")

    def set_whitelist(self, user_ids: list) -> None:
        """Define lista de usuários permitidos. Vazio = permite todos."""
        self._whitelist = set(str(u) for u in user_ids)

    def set_blacklist(self, user_ids: list) -> None:
        self._blacklist = set(str(u) for u in user_ids)

    def add_message_callback(self, callback: Callable) -> None:
        """Callback chamado a cada mensagem recebida: async def cb(msg, response)"""
        self._callbacks.append(callback)

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._process_loop(), name="orion.router")
        logger.info(f"MessageRouter iniciado | conectores: {list(self._connectors)}")

    def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()

    async def receive(self, msg: IncomingMessage) -> None:
        """Chamado por conectores quando chegam mensagens. Thread-safe."""
        await self._queue.put(msg)

    async def send(self, msg: OutgoingMessage) -> bool:
        """Envia resposta para a plataforma correta."""
        connector = self._connectors.get(msg.platform)
        if not connector:
            logger.warning(f"Conector não registrado: {msg.platform}")
            return False
        try:
            await connector.send_message(msg)
            return True
        except Exception as e:
            logger.error(f"Erro ao enviar [{msg.platform}]: {e}")
            return False

    async def broadcast(self, text: str, platforms: list = None) -> None:
        """Envia mensagem para todos os chats ativos."""
        targets = platforms or list(self._connectors)
        for platform, connector in self._connectors.items():
            if platform in targets:
                for chat_id in connector.get_active_chats():
                    await self.send(OutgoingMessage(platform=platform, chat_id=chat_id, text=text))

    async def _process_loop(self) -> None:
        while self._running:
            try:
                msg = await asyncio.wait_for(self._queue.get(), timeout=1.0)
                await self._handle_message(msg)
                self._queue.task_done()
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Router loop: {e}")

    async def _handle_message(self, msg: IncomingMessage) -> None:
        self._msg_count += 1

        if msg.user_id in self._blacklist:
            return
        if self._whitelist and msg.user_id not in self._whitelist:
            return
        if not self._check_rate_limit(msg.user_id):
            await self.send(
                OutgoingMessage(
                    platform=msg.platform,
                    chat_id=msg.chat_id,
                    text="Muitas mensagens em pouco tempo. Aguarde um momento.",
                )
            )
            return

        if msg.text.startswith("/"):
            handled = await self._handle_special_command(msg)
            if handled:
                return

        ctx_key = f"{msg.platform}:{msg.user_id}"
        if ctx_key not in self._contexts:
            self._contexts[ctx_key] = ConversationContext(
                user_id=msg.user_id, platform=msg.platform
            )
        context = self._contexts[ctx_key]
        context.add("user", msg.text)

        orion_input = self._build_orion_input(msg, context)

        logger.info(f"[{msg.platform}] {msg.username or msg.user_id}: {msg.text[:60]}")

        try:
            orion_ctx = await self.engine.process(orion_input)
            response = await self.engine.synthesize_response(orion_ctx)
        except Exception as e:
            logger.error(f"Orion process error: {e}")
            response = "Ocorreu um erro interno. Tente novamente."

        if not response:
            response = "Processado."

        connector = self._connectors.get(msg.platform)
        max_len = getattr(connector, "MAX_MESSAGE_LENGTH", self.MAX_MSG_LENGTH)
        if len(response) > max_len:
            response = response[: max_len - 20] + "\n...(truncado)"

        context.add("assistant", response)
        await self._save_contexts()

        await self.send(
            OutgoingMessage(
                platform=msg.platform,
                chat_id=msg.chat_id,
                text=response,
                reply_to_message_id=msg.reply_to,
            )
        )

        for cb in self._callbacks:
            try:
                await cb(msg, response)
            except Exception:
                pass

    async def _handle_special_command(self, msg: IncomingMessage) -> bool:
        """Comandos especiais (/status, /start, /help, /limpar)."""
        cmd = msg.text.lower().strip()
        reply = None

        if cmd in ("/start", "/oi", "/hello"):
            reply = (
                "Olá! Sou o Órion, seu assistente pessoal.\n"
                "Me mande qualquer mensagem e vou processar.\n"
                "Comandos: /status /limpar /ajuda"
            )
        elif cmd in ("/status", "/estado"):
            reply = (
                f"Órion operacional\n"
                f"Plataforma: {msg.platform}\n"
                f"Mensagens processadas: {self._msg_count}\n"
                f"Conectores ativos: {', '.join(self._connectors)}"
            )
        elif cmd in ("/limpar", "/clear", "/reset"):
            ctx_key = f"{msg.platform}:{msg.user_id}"
            if ctx_key in self._contexts:
                self._contexts[ctx_key].messages.clear()
            reply = "Histórico de conversa limpo."
        elif cmd in ("/ajuda", "/help"):
            reply = (
                "Comandos disponíveis:\n"
                "/status — estado do sistema\n"
                "/limpar — apaga histórico desta conversa\n"
                "/ajuda  — esta mensagem\n\n"
                "Para tudo mais, fale normalmente."
            )
        else:
            return False

        if reply:
            await self.send(OutgoingMessage(platform=msg.platform, chat_id=msg.chat_id, text=reply))
        return True

    def _build_orion_input(self, msg: IncomingMessage, ctx: ConversationContext) -> str:
        """Monta o input para o Órion incluindo contexto da conversa."""
        parts = []
        if ctx.messages and len(ctx.messages) > 1:
            parts.append(ctx.to_context_string())
        parts.append(
            f"[Mensagem via {msg.platform}"
            + (f" de {msg.username}" if msg.username else "")
            + f"]: {msg.text}"
        )
        if msg.media_url:
            parts.append(f"[Mídia anexada: {msg.media_type} — {msg.media_url}]")
        return "\n\n".join(parts)

    def _check_rate_limit(self, user_id: str) -> bool:
        now = time.monotonic()
        if user_id not in self._rate:
            self._rate[user_id] = []
        self._rate[user_id] = [t for t in self._rate[user_id] if now - t < self.RATE_LIMIT_WINDOW]
        if len(self._rate[user_id]) >= self.RATE_LIMIT_MSGS:
            return False
        self._rate[user_id].append(now)
        return True

    async def _load_contexts(self) -> None:
        if not self._persist_path or not self._persist_path.exists():
            return
        try:
            data = json.loads(self._persist_path.read_text())
            for key, val in data.items():
                self._contexts[key] = ConversationContext(**val)
            logger.info(f"Contextos carregados: {len(self._contexts)}")
        except Exception as e:
            logger.warning(f"Contextos load: {e}")

    async def _save_contexts(self) -> None:
        if not self._persist_path:
            return
        try:
            from dataclasses import asdict

            data = {k: asdict(v) for k, v in self._contexts.items()}
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            self._persist_path.write_text(json.dumps(data, indent=2, default=str))
        except Exception as e:
            logger.debug(f"Contextos save: {e}")

    @property
    def stats(self) -> dict:
        return {
            "messages_processed": self._msg_count,
            "active_conversations": len(self._contexts),
            "connectors": list(self._connectors),
            "queue_size": self._queue.qsize(),
        }

    async def shutdown(self) -> None:
        self.stop()
        await self._save_contexts()
        for name, connector in self._connectors.items():
            try:
                await connector.stop()
            except Exception as e:
                logger.error(f"Connector {name} shutdown: {e}")
        logger.info("MessageRouter encerrado")


class BaseConnector:
    """
    Interface base para todos os conectores de plataforma.
    Subclasses implementam: start(), stop(), send_message(), get_active_chats().
    """

    MAX_MESSAGE_LENGTH = 4000

    def __init__(self, config: dict = None):
        self.config = config or {}
        self._router: Optional[MessageRouter] = None
        self._active_chats: set = set()
        self._running = False

    def set_router(self, router: MessageRouter) -> None:
        self._router = router

    def get_active_chats(self) -> list:
        return list(self._active_chats)

    async def start(self) -> None:
        raise NotImplementedError

    async def stop(self) -> None:
        self._running = False

    async def send_message(self, msg: OutgoingMessage) -> None:
        raise NotImplementedError

    async def _deliver(self, msg: IncomingMessage) -> None:
        """Entrega mensagem ao router."""
        if self._router:
            self._active_chats.add(msg.chat_id)
            await self._router.receive(msg)
