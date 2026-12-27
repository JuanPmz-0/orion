"""
autonomy/daemon.py — Modo Daemon (Background)

Ponto 10: Autonomia de Longo Prazo — Daemon

Permite que o Orion rode em background, sem terminal interativo:
  - Sem CLI bloqueante — apenas os servidores REST/WS + scheduler + watchdog
  - Logging para arquivo em vez de stdout
  - Graceful shutdown via SIGTERM (systemd, docker, etc.)
  - PID file para gerenciamento externo
  - Integração com systemd (unit file de exemplo)

Uso:
    python -m autonomy.daemon                  # roda em foreground (logs no console)
    python -m autonomy.daemon --background     # detach do terminal (nohup-style)

Para systemd, ver: autonomy/orion.service.example
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from utils.logger import get_logger

logger = get_logger("orion.daemon")


class OrionDaemon:
    """
    Executa o Orion em modo background — sem CLI interativo.

    Componentes ativos:
      - Todos os subsistemas cognitivos (memory, planner, pipeline, etc.)
      - REST API (para mobile/remoto)
      - WebSocket (para streaming)
      - Scheduler (tarefas recorrentes)
      - Watchdog (auto-recuperação)
      - Wake word (se voz disponível e configurada)

    NÃO ativo:
      - CLI REPL interativo (sem terminal)
    """

    def __init__(self):
        self.subsystems: dict = {}
        self._running = False
        self._pid_file = ROOT / "data" / "orion.pid"

    async def start(self) -> None:
        from config.settings import OrionSettings
        from security.security_manager import SecurityManager
        from memory.memory_manager import MemoryManager
        from observer.system_observer import SystemObserver
        from learning.learning_engine import LearningEngine
        from planner.goal_planner import GoalPlanner
        from executor.execution_pipeline import ExecutionPipeline
        from core.cognition.cognitive_engine import CognitiveEngine

        settings = OrionSettings.load()
        logger.info("═" * 60)
        logger.info("  ÓRION DAEMON — Modo Background")
        logger.info(f"  PID: {os.getpid()}")
        logger.info("═" * 60)

        self._write_pid()

        security = SecurityManager(settings)
        await security.initialize()
        memory = MemoryManager(settings, security)
        await memory.initialize()
        observer = SystemObserver(settings, memory)
        await observer.initialize()
        learning = LearningEngine(settings, memory)
        await learning.initialize()
        planner = GoalPlanner(settings, memory, observer, security, learning=learning)
        await planner.initialize()
        pipeline = ExecutionPipeline(settings, memory, security, planner, learning=learning)
        await pipeline.initialize()
        pipeline._registry.inject(memory=memory, observer=observer)

        try:
            from tools.browser_tools import register_browser_tools
            from tools.desktop_tools import register_desktop_tools

            register_browser_tools(pipeline._registry)
            register_desktop_tools(pipeline._registry)
        except Exception as e:
            logger.warning(f"Browser/Desktop tools: {e}")

        engine = CognitiveEngine(
            settings=settings,
            memory=memory,
            observer=observer,
            planner=planner,
            pipeline=pipeline,
            security=security,
        )
        await engine.initialize()

        voice = None
        try:
            from voice.voice_system import VoiceManager

            voice = VoiceManager.from_settings(settings)
            await voice.initialize()
        except Exception as e:
            logger.warning(f"Voice: {e}")

        from autonomy.scheduler import TaskScheduler

        scheduler = TaskScheduler(settings, engine, learning=learning)
        await scheduler.initialize()
        scheduler.start()

        from autonomy.watchdog import SystemWatchdog

        watchdog = SystemWatchdog(
            settings,
            engine,
            memory=memory,
            learning=learning,
            voice=voice,
            scheduler=scheduler,
        )
        watchdog.start()

        rest_server = ws_server = None
        api_cfg = getattr(settings, "api", None)
        if api_cfg and getattr(api_cfg, "enable_rest", True):
            from api.rest.server import OrionRestServer

            rest_server = OrionRestServer(
                engine,
                settings,
                voice=voice,
                host=getattr(api_cfg, "host", "0.0.0.0"),
                port=getattr(api_cfg, "rest_port", 7070),
                token=getattr(api_cfg, "token", None),
            )
            await rest_server.start()

        if api_cfg and getattr(api_cfg, "enable_ws", True):
            from api.ws.server import OrionWSServer

            ws_server = OrionWSServer(
                engine,
                settings,
                voice=voice,
                host=getattr(api_cfg, "host", "0.0.0.0"),
                port=getattr(api_cfg, "ws_port", 7071),
                token=getattr(api_cfg, "token", None),
            )
            await ws_server.start()

        if voice and voice.is_ready:

            async def _on_wake(text: str):
                logger.info(f"[wake word] '{text}'")
                ctx = await engine.process(text)
                response = await engine.synthesize_response(ctx)
                if response:
                    await voice.speak(response)

            voice.start_wake_word(callback=_on_wake)
            logger.info("Wake word ativo: diga 'Orion' para interagir")

        self.subsystems = {
            "security": security,
            "memory": memory,
            "observer": observer,
            "learning": learning,
            "planner": planner,
            "pipeline": pipeline,
            "engine": engine,
            "voice": voice,
            "scheduler": scheduler,
            "watchdog": watchdog,
            "rest_server": rest_server,
            "ws_server": ws_server,
        }

        self._running = True
        self._setup_signals()

        logger.info("═" * 60)
        logger.info("  ÓRION DAEMON OPERACIONAL")
        logger.info(
            f"  REST: http://0.0.0.0:{getattr(api_cfg, 'rest_port', 7070) if api_cfg else 7070}"
        )
        logger.info(
            f"  WS:   ws://0.0.0.0:{getattr(api_cfg, 'ws_port', 7071) if api_cfg else 7071}"
        )
        logger.info("═" * 60)

        while self._running:
            await asyncio.sleep(5)

    def _setup_signals(self) -> None:
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler = getattr(loop, "add_signal_handler", None)
            if loop.add_signal_handler:
                loop.add_signal_handler(sig, lambda: asyncio.ensure_future(self.stop()))

    async def stop(self) -> None:
        logger.info("Encerrando daemon...")
        self._running = False

        for name in ["rest_server", "ws_server"]:
            sub = self.subsystems.get(name)
            if sub:
                try:
                    sub.stop() if not asyncio.iscoroutinefunction(sub.stop) else await sub.stop()
                except Exception:
                    pass

        for name in [
            "watchdog",
            "scheduler",
            "voice",
            "engine",
            "learning",
            "planner",
            "pipeline",
            "observer",
            "memory",
        ]:
            sub = self.subsystems.get(name)
            if sub and hasattr(sub, "shutdown"):
                try:
                    await sub.shutdown()
                except Exception as e:
                    logger.error(f"Shutdown {name}: {e}")

        self._remove_pid()
        logger.info("Daemon encerrado.")

    def _write_pid(self) -> None:
        try:
            self._pid_file.parent.mkdir(parents=True, exist_ok=True)
            self._pid_file.write_text(str(os.getpid()))
        except Exception as e:
            logger.warning(f"PID file: {e}")

    def _remove_pid(self) -> None:
        try:
            if self._pid_file.exists():
                self._pid_file.unlink()
        except Exception:
            pass


async def main() -> None:
    daemon = OrionDaemon()
    try:
        await daemon.start()
    except KeyboardInterrupt:
        await daemon.stop()


if __name__ == "__main__":
    asyncio.run(main())
