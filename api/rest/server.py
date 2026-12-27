"""
api/rest/server.py — Servidor REST do Orion

Ponto 9: Aplicativo Mobile / Acesso Remoto

Expõe o Orion via HTTP para que:
  - Um app Android/iOS se conecte via rede local (Wi-Fi)
  - Outros computadores acessem a instância
  - Automações externas (webhooks, scripts) interajam

Endpoints:
  POST /query          — Envia pergunta, recebe resposta
  GET  /status         — Estado do sistema
  GET  /memory/search  — Busca na memória
  POST /memory/store   — Armazena na memória
  GET  /skills         — Lista skills aprendidas
  GET  /goals          — Goals pendentes
  POST /goal           — Submete novo goal
  GET  /preferences    — Preferências do usuário
  POST /preference     — Salva preferência
  GET  /audit          — Últimas entradas do audit log
  POST /voice/speak    — TTS: faz Orion falar algo
  WS   /ws             — WebSocket para streaming

Autenticação:
  Token simples via header X-Orion-Token
  Configurável em orion.yaml — desabilitar em rede local confiável

Uso:
  server = OrionRestServer(engine, settings)
  await server.start(host="0.0.0.0", port=7070)
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Optional
from urllib.parse import parse_qs, urlparse

from utils.logger import get_logger

logger = get_logger("orion.api.rest")


def _json_response(data: dict | list, status: int = 200) -> bytes:
    return json.dumps(data, default=str, ensure_ascii=False).encode()


class _BodyTooLarge(Exception):
    pass


class OrionRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler. Acessa engine via self.server.engine."""

    def log_message(self, fmt, *args):
        logger.debug(f"HTTP {fmt % args}")

    def _send(self, data: dict | list, status: int = 200) -> None:
        body = _json_response(data, status)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _cors_headers(self) -> None:
        from api.net_guard import pick_cors_origin

        origin = pick_cors_origin(
            self.headers.get("Origin"), getattr(self.server, "cors_origins", [])
        )
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _client_key(self) -> str:
        return self.client_address[0] if self.client_address else "?"

    def _gate(self) -> bool:
        """Rate limit + autenticação. Retorna False (e já responde) se recusar."""
        key = self._client_key()
        limiter = getattr(self.server, "rate_limiter", None)
        fail_limiter = getattr(self.server, "auth_fail_limiter", None)
        if fail_limiter is not None and fail_limiter.blocked(key):
            self._send_error("Too many failed attempts", 429)
            return False
        if limiter is not None and not limiter.hit(key):
            self._send_error("Rate limit exceeded", 429)
            return False
        if not self._check_auth():
            if fail_limiter is not None:
                fail_limiter.hit(key)
            self._send_error("Unauthorized", 401)
            return False
        return True

    def _send_error(self, msg: str, status: int = 400) -> None:
        self._send({"error": msg, "status": status}, status)

    def _check_auth(self) -> bool:
        from api.net_guard import tokens_match

        token = getattr(self.server, "token", None)
        return tokens_match(token, self.headers.get("X-Orion-Token"))

    def _read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = -1
        limit = getattr(self.server, "max_body_bytes", 1_000_000)
        if length < 0 or length > limit:
            raise _BodyTooLarge(length)
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except Exception:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Orion-Token")
        self.end_headers()

    def do_GET(self):
        if not self._gate():
            return

        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        params = parse_qs(parsed.query)

        engine = self.server.engine
        settings = self.server.settings

        if path == "/status":
            self._handle_status(engine, settings)
        elif path == "/skills":
            self._handle_skills(engine)
        elif path == "/goals":
            self._handle_goals(engine)
        elif path == "/preferences":
            self._handle_preferences(engine)
        elif path == "/memory/search":
            query = params.get("q", [""])[0]
            self._handle_memory_search(engine, query)
        elif path == "/audit":
            try:
                n = max(1, min(int(params.get("n", ["10"])[0]), 500))
            except ValueError:
                n = 10
            self._handle_audit(settings, n)
        elif path == "/ping":
            self._send(
                {"pong": True, "ts": datetime.now(timezone.utc).replace(tzinfo=None).isoformat()}
            )
        else:
            self._send_error("Not found", 404)

    def do_POST(self):
        if not self._gate():
            return

        path = urlparse(self.path).path.rstrip("/")
        try:
            body = self._read_body()
        except _BodyTooLarge:
            self._send_error("Payload too large", 413)
            return
        engine = self.server.engine

        if path == "/query":
            self._handle_query(engine, body)
        elif path == "/goal":
            self._handle_submit_goal(engine, body)
        elif path == "/memory/store":
            self._handle_memory_store(engine, body)
        elif path == "/preference":
            self._handle_set_preference(engine, body)
        elif path == "/voice/speak":
            self._handle_voice_speak(engine, body)
        else:
            self._send_error("Not found", 404)

    def _handle_status(self, engine, settings) -> None:
        loop = self.server.loop
        future = asyncio.run_coroutine_threadsafe(engine.observer.snapshot(), loop)
        try:
            snap = future.result(timeout=3)
            system = snap.to_dict() if hasattr(snap, "to_dict") else {}
        except Exception:
            system = {}

        self._send(
            {
                "version": settings.version,
                "autonomy_level": settings.autonomy_level.value,
                "uptime_s": int(time.time() - self.server.start_time),
                "system": system,
                "security_stats": engine.security.session_stats,
                "memory_stats": engine.memory.stats,
                "learning_stats": engine.pipeline.learning.stats
                if engine.pipeline.learning
                else {},
            }
        )

    def _handle_query(self, engine, body: dict) -> None:
        """Submete input ao engine e retorna resposta."""
        user_input = body.get("input", "").strip()
        if not user_input:
            self._send_error("'input' é obrigatório")
            return

        loop = self.server.loop
        future = asyncio.run_coroutine_threadsafe(engine.process(user_input), loop)
        try:
            ctx = future.result(timeout=60)
            response = ""
            resp_future = asyncio.run_coroutine_threadsafe(engine.synthesize_response(ctx), loop)
            try:
                response = resp_future.result(timeout=15)
            except Exception:
                pass

            self._send(
                {
                    "session_id": ctx.session_id,
                    "response": response or "Executado.",
                    "completed": ctx.completed,
                    "execution_results": ctx.execution_results[:10],
                    "errors": ctx.errors,
                    "confidence": ctx.confidence,
                    "requires_confirmation": ctx.requires_confirmation,
                    "confirmation_prompt": ctx.confirmation_prompt
                    if ctx.requires_confirmation
                    else "",
                }
            )
        except TimeoutError:
            self._send_error("Timeout — operação demorou mais de 60s", 504)
        except Exception as e:
            self._send_error(str(e), 500)

    def _handle_skills(self, engine) -> None:
        learning = getattr(engine.pipeline, "learning", None)
        if not learning:
            self._send({"skills": [], "total": 0})
            return
        stats = learning.stats
        rows = learning._conn.execute(
            "SELECT name, trigger_patterns, confidence, success_count, fail_count "
            "FROM skills ORDER BY confidence DESC LIMIT 50"
        ).fetchall()
        skills = []
        for r in rows:
            import json as _j

            skills.append(
                {
                    "name": r["name"],
                    "triggers": _j.loads(r["trigger_patterns"] or "[]")[:3],
                    "confidence": round(r["confidence"], 2),
                    "success_count": r["success_count"],
                    "fail_count": r["fail_count"],
                }
            )
        self._send({"skills": skills, **stats})

    def _handle_goals(self, engine) -> None:
        pending = engine.planner.get_pending_goals()
        goals_with_progress = []
        for g in pending:
            prog = engine.planner.get_progress(g["goal_id"])
            goals_with_progress.append({**g, "progress": prog})
        self._send({"pending": goals_with_progress, "count": len(pending)})

    def _handle_submit_goal(self, engine, body: dict) -> None:
        goal = body.get("goal", "").strip()
        if not goal:
            self._send_error("'goal' é obrigatório")
            return
        loop = self.server.loop
        asyncio.run_coroutine_threadsafe(engine.process(goal), loop)
        self._send({"submitted": True, "goal": goal})

    def _handle_memory_search(self, engine, query: str) -> None:
        if not query:
            self._send_error("Parâmetro 'q' é obrigatório")
            return
        loop = self.server.loop
        future = asyncio.run_coroutine_threadsafe(engine.memory.search_relevant(query, k=8), loop)
        try:
            results = future.result(timeout=5)
            self._send({"results": results, "query": query})
        except Exception as e:
            self._send_error(str(e), 500)

    def _handle_memory_store(self, engine, body: dict) -> None:
        content = body.get("content", "").strip()
        if not content:
            self._send_error("'content' é obrigatório")
            return
        loop = self.server.loop
        future = asyncio.run_coroutine_threadsafe(
            engine.memory.store_episodic(
                event="remote_store",
                content=content,
                tags=body.get("tags", ["remote"]),
                importance=float(body.get("importance", 0.6)),
            ),
            loop,
        )
        try:
            entry_id = future.result(timeout=5)
            self._send({"stored": True, "id": entry_id})
        except Exception as e:
            self._send_error(str(e), 500)

    def _handle_preferences(self, engine) -> None:
        prefs = engine.memory._long.get_all_preferences()
        self._send({"preferences": prefs})

    def _handle_set_preference(self, engine, body: dict) -> None:
        key = body.get("key", "").strip()
        value = body.get("value")
        if not key or value is None:
            self._send_error("'key' e 'value' são obrigatórios")
            return
        engine.memory.set_preference(
            key,
            value,
            confidence=float(body.get("confidence", 0.8)),
            source="remote",
        )
        self._send({"saved": True, "key": key, "value": value})

    def _handle_audit(self, settings, n: int) -> None:
        audit_path = settings.security.audit_log_path
        if not audit_path.exists():
            self._send({"entries": []})
            return
        lines = audit_path.read_text().strip().splitlines()
        entries = []
        for line in lines[-n:]:
            try:
                entries.append(json.loads(line))
            except Exception:
                entries.append({"raw": line[:200]})
        self._send({"entries": entries, "total": len(lines)})

    def _handle_voice_speak(self, engine, body: dict) -> None:
        text = body.get("text", "").strip()
        if not text:
            self._send_error("'text' é obrigatório")
            return
        voice = getattr(self.server, "voice", None)
        if not voice:
            self._send_error("Sistema de voz não disponível", 503)
            return
        loop = self.server.loop
        asyncio.run_coroutine_threadsafe(voice.speak_async(text), loop)
        self._send({"speaking": True, "text": text})


class OrionRestServer:
    """
    Servidor HTTP para acesso remoto ao Orion.

    Inicia em thread separada para não bloquear o event loop principal.
    O loop asyncio principal é passado para que os handlers possam
    chamar coroutines do engine de forma thread-safe.

    Uso:
        server = OrionRestServer(engine, settings)
        await server.start()           # porta 7070 por padrão
        # Acessar de qualquer dispositivo na rede:
        # http://IP_DO_PC:7070/status
        # http://IP_DO_PC:7070/query  POST {"input": "organiza meus downloads"}
    """

    def __init__(
        self,
        engine,
        settings,
        voice=None,
        host: str = "127.0.0.1",
        port: int = 7070,
        token: Optional[str] = None,
        cors_origins: Optional[list] = None,
        max_body_bytes: int = 1_000_000,
        rate_limit_per_minute: int = 120,
        auth_failures_per_minute: int = 10,
        tls_cert: Optional[str] = None,
        tls_key: Optional[str] = None,
    ):
        self.cors_origins = list(cors_origins or [])
        self.max_body_bytes = max_body_bytes
        self.rate_limit_per_minute = rate_limit_per_minute
        self.auth_failures_per_minute = auth_failures_per_minute
        self.tls_cert = tls_cert
        self.tls_key = tls_key
        self.engine = engine
        self.settings = settings
        self.voice = voice
        self.host = host
        self.port = port
        self.token = token
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[Thread] = None

    async def start(self) -> None:
        from api.net_guard import ensure_safe_bind

        ensure_safe_bind(self.host, self.token)
        loop = asyncio.get_running_loop()

        self._server = ThreadingHTTPServer((self.host, self.port), OrionRequestHandler)
        self._server.engine = self.engine
        self._server.settings = self.settings
        self._server.voice = self.voice
        self._server.loop = loop
        self._server.token = self.token
        from api.net_guard import RateLimiter

        self._server.cors_origins = self.cors_origins
        self._server.max_body_bytes = self.max_body_bytes
        self._server.rate_limiter = RateLimiter(self.rate_limit_per_minute)
        self._server.auth_fail_limiter = RateLimiter(self.auth_failures_per_minute)
        self._server.daemon_threads = True
        if self.tls_cert and self.tls_key:
            import ssl

            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(self.tls_cert, self.tls_key)
            self._server.socket = ctx.wrap_socket(self._server.socket, server_side=True)
        self._server.start_time = time.time()

        self._thread = Thread(
            target=self._server.serve_forever,
            daemon=True,
            name="orion.api.rest",
        )
        self._thread.start()

        from api.net_guard import is_loopback
        local_ip = self.host if is_loopback(self.host) else self._get_local_ip()
        logger.info(f"REST API rodando em http://{local_ip}:{self.port}")
        logger.info(f"  No celular (mesma rede Wi-Fi): http://{local_ip}:{self.port}/status")
        if self.token:
            logger.info("  Autenticação por token ativa (header X-Orion-Token)")
        else:
            logger.info("  Sem autenticação (somente loopback)")

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            logger.info("REST server parado")

    def _get_local_ip(self) -> str:
        import socket

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                return s.getsockname()[0]
        except Exception:
            return "localhost"
