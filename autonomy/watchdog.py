"""
autonomy/watchdog.py — Auto-monitoramento e Recuperação

Ponto 10: Autonomia de Longo Prazo — Watchdog

Monitora a saúde dos subsistemas do Orion continuamente:
  - LLM adapter: circuit breakers abertos, taxa de erro alta
  - Memory: conexão SQLite viva, espaço em disco
  - Voice: TTS/STT respondendo
  - Pipeline: travamentos (execução que não termina)
  - Scheduler: loop ainda rodando

Ações de recuperação automática:
  - Resetar circuit breakers travados
  - Reconectar memory store se conexão caiu
  - Reiniciar subsistemas que pararam (voice, scheduler)
  - Registrar incidentes na memória para aprendizado

Não substitui supervisão humana para falhas críticas —
mas mantém o sistema rodando em degradação graciosa.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from utils.logger import get_logger

logger = get_logger("orion.autonomy.watchdog")


@dataclass
class HealthStatus:
    component: str
    healthy: bool
    message: str = ""
    last_check: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    consecutive_failures: int = 0


class SystemWatchdog:
    """
    Monitora subsistemas e tenta recuperação automática.

    Uso:
        watchdog = SystemWatchdog(settings, engine, memory, learning, voice, scheduler)
        watchdog.start()   # loop em background, checa a cada 60s

        # Consultar saúde geral
        report = watchdog.health_report()
    """

    CHECK_INTERVAL_S = 60
    MAX_CONSECUTIVE_FAILURES = 3

    def __init__(self, settings, engine, memory=None, learning=None, voice=None, scheduler=None):
        self.settings = settings
        self.engine = engine
        self.memory = memory
        self.learning = learning
        self.voice = voice
        self.scheduler = scheduler

        self._health: dict[str, HealthStatus] = {}
        self._loop_task: Optional[asyncio.Task] = None
        self._running = False
        self._recovery_log: list[dict] = []
        self._on_incident: Optional[Callable] = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._loop_task = asyncio.create_task(self._run_loop(), name="orion.watchdog")
        logger.info("Watchdog iniciado")

    def stop(self) -> None:
        self._running = False
        if self._loop_task:
            self._loop_task.cancel()

    async def _run_loop(self) -> None:
        while self._running:
            try:
                await self._check_all()
                await asyncio.sleep(self.CHECK_INTERVAL_S)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Watchdog loop: {e}")
                await asyncio.sleep(self.CHECK_INTERVAL_S)

    async def _check_all(self) -> None:
        await self._check_llm_adapter()
        await self._check_memory()
        await self._check_scheduler()
        await self._check_voice()
        await self._check_security_circuit()

    async def _check_llm_adapter(self) -> None:
        """Verifica circuit breakers do LLM adapter."""
        try:
            llm = getattr(self.engine, "_llm", None)
            if not llm:
                return
            stats = llm.stats
            open_breakers = [
                p for p, info in stats.get("circuit_breakers", {}).items() if info.get("open")
            ]
            if open_breakers:
                self._record(
                    "llm_adapter",
                    healthy=False,
                    message=f"Circuit breakers abertos: {open_breakers}",
                )
                for provider_name, cb in llm._cbs.items():
                    if cb.open and cb.can_proceed():
                        logger.info(f"Watchdog: circuit breaker '{provider_name}' resetado")
                        self._log_recovery("llm_adapter", f"reset circuit breaker: {provider_name}")
            else:
                error_rate = stats.get("error_rate", 0)
                if error_rate > 0.5 and stats.get("requests", 0) > 5:
                    self._record(
                        "llm_adapter", healthy=False, message=f"Taxa de erro alta: {error_rate:.0%}"
                    )
                else:
                    self._record(
                        "llm_adapter",
                        healthy=True,
                        message=f"OK ({stats.get('requests', 0)} reqs, cache_hits={stats.get('cache_hits', 0)})",
                    )
        except Exception as e:
            self._record("llm_adapter", healthy=False, message=str(e))

    async def _check_memory(self) -> None:
        """Verifica conexão SQLite e espaço em disco."""
        try:
            if not self.memory:
                return
            conn = self.memory._episodic._conn
            conn.execute("SELECT 1").fetchone()

            import shutil

            db_path = self.settings.memory.db_path
            total, used, free = shutil.disk_usage(db_path.parent)
            free_pct = free / total * 100

            if free_pct < 5:
                self._record(
                    "memory", healthy=False, message=f"Disco quase cheio: {free_pct:.1f}% livre"
                )
            else:
                self._record("memory", healthy=True, message=f"OK (disco: {free_pct:.0f}% livre)")
        except Exception as e:
            self._record("memory", healthy=False, message=f"Conexão falhou: {e}")
            try:
                self.memory._episodic.open()
                self._log_recovery("memory", "reconectado ao SQLite")
            except Exception as e2:
                logger.error(f"Watchdog: falha ao reconectar memory: {e2}")

    async def _check_scheduler(self) -> None:
        """Verifica se o loop do scheduler está rodando."""
        try:
            if not self.scheduler:
                return
            task = self.scheduler._loop_task
            if task and task.done():
                self._record("scheduler", healthy=False, message="Loop parou — reiniciando")
                self.scheduler.start()
                self._log_recovery("scheduler", "loop reiniciado")
            else:
                n_tasks = len(self.scheduler._tasks)
                self._record("scheduler", healthy=True, message=f"OK ({n_tasks} tarefa(s))")
        except Exception as e:
            self._record("scheduler", healthy=False, message=str(e))

    async def _check_voice(self) -> None:
        """Verifica se voice manager está responsivo."""
        try:
            if not self.voice:
                return
            self._record(
                "voice",
                healthy=self.voice.is_ready,
                message=f"TTS={self.voice.tts_backend} STT={self.voice.stt_backend}",
            )
        except Exception as e:
            self._record("voice", healthy=False, message=str(e))

    async def _check_security_circuit(self) -> None:
        """Verifica taxa de bloqueios de segurança."""
        try:
            stats = self.engine.security.session_stats
            total = stats.get("total_calls", 0)
            blocked = stats.get("blocked", 0)
            if total > 10 and blocked / total > 0.3:
                self._record(
                    "security", healthy=False, message=f"Taxa de bloqueio alta: {blocked}/{total}"
                )
            else:
                self._record("security", healthy=True, message=f"OK ({blocked}/{total} bloqueadas)")
        except Exception as e:
            self._record("security", healthy=False, message=str(e))

    def _record(self, component: str, healthy: bool, message: str = "") -> None:
        prev = self._health.get(component)
        consecutive = 0
        if not healthy:
            consecutive = (prev.consecutive_failures + 1) if prev else 1

        status = HealthStatus(
            component=component,
            healthy=healthy,
            message=message,
            consecutive_failures=consecutive,
        )
        self._health[component] = status

        if consecutive >= self.MAX_CONSECUTIVE_FAILURES:
            logger.warning(f"Watchdog: '{component}' falhando há {consecutive}x — {message}")
            if self._on_incident:
                asyncio.create_task(self._on_incident(component, message))

    def _log_recovery(self, component: str, action: str) -> None:
        entry = {
            "component": component,
            "action": action,
            "timestamp": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        }
        self._recovery_log.append(entry)
        if len(self._recovery_log) > 50:
            self._recovery_log.pop(0)
        logger.info(f"Watchdog: recuperação — {component}: {action}")

        if self.memory:
            asyncio.create_task(
                self.memory.store_episodic(
                    event="watchdog_recovery",
                    content=f"{component}: {action}",
                    tags=["watchdog", "recovery", component],
                    importance=0.6,
                )
            )

    def set_incident_callback(self, callback: Callable) -> None:
        """callback: async def cb(component: str, message: str)"""
        self._on_incident = callback

    def health_report(self) -> dict:
        return {
            "components": {
                k: {
                    "healthy": v.healthy,
                    "message": v.message,
                    "failures": v.consecutive_failures,
                    "last_check": v.last_check,
                }
                for k, v in self._health.items()
            },
            "overall_healthy": all(v.healthy for v in self._health.values()),
            "recovery_log": self._recovery_log[-10:],
        }

    async def shutdown(self) -> None:
        self.stop()
        logger.info("Watchdog encerrado")
