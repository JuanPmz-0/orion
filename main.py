"""
╔══════════════════════════════════════════════════════════════════╗
║               ÓRION — Cognitive OS v0.3.0                       ║
║  Bootstrap completo: Security → Memory → Observer → Learning    ║
║  → Planner → Pipeline → Vision → Voice → Engine → CLI          ║
╚══════════════════════════════════════════════════════════════════╝
"""

import asyncio
import signal
import sys
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from config.settings import OrionSettings
from utils.logger import get_logger
from security.security_manager import SecurityManager
from memory.memory_manager import MemoryManager
from observer.system_observer import SystemObserver
from learning.learning_engine import LearningEngine
from planner.goal_planner import GoalPlanner
from executor.execution_pipeline import ExecutionPipeline
from core.cognition.cognitive_engine import CognitiveEngine
from api.cli.interface import CLIInterface

logger = get_logger("orion.main")


async def bootstrap() -> None:
    settings = OrionSettings.load()
    logger.info("═" * 60)
    logger.info("  ÓRION Cognitive OS v0.3.0 — Initializing...")
    logger.info(f"  Autonomy : {settings.autonomy_level.value}")
    logger.info(f"  Version  : {settings.version}")
    logger.info("═" * 60)

    security = SecurityManager(settings)
    await security.initialize()
    logger.info("[✓] Security")

    memory = MemoryManager(settings, security)
    await memory.initialize()
    logger.info("[✓] Memory  (vectors=%s)" % memory.stats["vector_store"])

    observer = SystemObserver(settings, memory)
    await observer.initialize()
    logger.info("[✓] Observer")

    learning = LearningEngine(settings, memory)
    await learning.initialize()
    logger.info("[✓] Learning (%d skills)" % learning.stats["total_skills"])

    planner = GoalPlanner(settings, memory, observer, security, learning=learning)
    await planner.initialize()
    pending = planner.get_pending_goals()
    logger.info("[✓] Planner (%d goal(s) pendente(s))" % len(pending))

    pipeline = ExecutionPipeline(settings, memory, security, planner, learning=learning)
    await pipeline.initialize()
    logger.info("[✓] Pipeline")

    pipeline._registry.inject(memory=memory, observer=observer, security=security)
    logger.info("[✓] Tools wired (memory + observer injetados)")

    try:
        from tools.browser_tools import register_browser_tools

        register_browser_tools(pipeline._registry)
        logger.info("[✓] Browser tools registradas")
    except Exception as e:
        logger.warning(f"[~] Browser tools: {e}")

    try:
        from tools.desktop_tools import register_desktop_tools

        register_desktop_tools(pipeline._registry)
        logger.info("[✓] Desktop tools registradas")
    except Exception as e:
        logger.warning(f"[~] Desktop tools: {e}")

    vision = None
    try:
        from vision.vision_system import ScreenObserver

        vision = ScreenObserver(settings)
        await vision.initialize()
        _register_vision_tools(pipeline._registry, vision)
        logger.info("[✓] Vision")
    except Exception as e:
        logger.warning(f"[~] Vision: {e}")

    voice = None
    try:
        from voice.voice_system import VoiceManager

        voice = VoiceManager.from_settings(settings)
        await voice.initialize()
        logger.info(f"[✓] Voice  TTS={voice.tts_backend} STT={voice.stt_backend}")
    except Exception as e:
        logger.warning(f"[~] Voice: {e}")

    engine = CognitiveEngine(
        settings=settings,
        memory=memory,
        observer=observer,
        planner=planner,
        pipeline=pipeline,
        security=security,
    )
    await engine.initialize()
    logger.info("[✓] Cognitive Engine")

    coding_engine = None
    try:
        from coding.coding_engine import CodingEngine
        from coding.coding_tools import register_coding_tools

        coding_engine = CodingEngine(settings, engine._llm)
        await coding_engine.initialize()
        register_coding_tools(pipeline._registry, coding_engine)
        logger.info("[✓] Coding Engine (generate, run, fix, edit, VS Code)")
    except Exception as e:
        logger.warning(f"[~] Coding Engine: {e}")

    from autonomy.scheduler import TaskScheduler
    from autonomy.watchdog import SystemWatchdog

    scheduler = TaskScheduler(settings, engine, learning=learning)
    await scheduler.initialize()
    scheduler.start()
    logger.info(f"[✓] Scheduler ({len(scheduler.list_tasks())} tarefa(s))")

    watchdog = SystemWatchdog(
        settings,
        engine,
        memory=memory,
        learning=learning,
        voice=voice,
        scheduler=scheduler,
    )
    watchdog.start()
    logger.info("[✓] Watchdog")

    rest_server = ws_server = None
    api_cfg = settings.api
    if api_cfg.enable_rest:
        try:
            from api.rest.server import OrionRestServer

            rest_server = OrionRestServer(
                engine,
                settings,
                voice=voice,
                host=api_cfg.host,
                port=api_cfg.rest_port,
                token=api_cfg.token,
                cors_origins=api_cfg.cors_origins,
                max_body_bytes=api_cfg.max_body_bytes,
                rate_limit_per_minute=api_cfg.rate_limit_per_minute,
                auth_failures_per_minute=api_cfg.auth_failures_per_minute,
                tls_cert=api_cfg.tls_cert,
                tls_key=api_cfg.tls_key,
            )
            await rest_server.start()
            logger.info(f"[✓] REST API (porta {api_cfg.rest_port})")
        except Exception as e:
            logger.warning(f"[~] REST API: {e}")

    if api_cfg.enable_ws:
        try:
            from api.ws.server import OrionWSServer

            ws_server = OrionWSServer(
                engine,
                settings,
                voice=voice,
                host=api_cfg.host,
                port=api_cfg.ws_port,
                token=api_cfg.token,
            )
            await ws_server.start()
            logger.info(f"[✓] WebSocket (porta {api_cfg.ws_port})")
        except Exception as e:
            logger.warning(f"[~] WebSocket: {e}")

    router = None
    try:
        from connectors.connector_bootstrap import start_connectors

        router = await start_connectors(engine, settings)
    except Exception as e:
        logger.warning(f"[~] Conectores externos: {e}")

    desktop_app = None
    try:
        from desktop_app.orion_app import OrionDesktopApp

        desktop_app = OrionDesktopApp(
            engine,
            settings,
            rest_port=settings.api.rest_port,
            api_token=settings.api.token or "",
        )
        await desktop_app.initialize()
        desktop_app.start()
        logger.info(f"[✓] Desktop App | notificações={desktop_app._notifier._backend}")
    except Exception as e:
        logger.warning(f"[~] Desktop App: {e}")

    games_manager = None
    try:
        from games.games_manager import GamesManager, register_games_tools

        games_manager = GamesManager(settings, engine._llm)
        await games_manager.initialize()
        register_games_tools(pipeline._registry, games_manager)
        logger.info("[✓] Games Manager (AlphaZero + RPG)")
    except Exception as e:
        logger.warning(f"[~] Games Manager: {e}")
    try:
        from sales.sales_manager import SalesManager, register_sales_tools

        sales_manager = SalesManager(settings, engine._llm)
        await sales_manager.initialize()
        register_sales_tools(pipeline._registry, sales_manager)
        logger.info(f"[✓] Sales Manager | {sales_manager.stats['leads']['total']} leads")
    except Exception as e:
        logger.warning(f"[~] Sales Manager: {e}")

    interface = CLIInterface(engine, settings)
    interface.scheduler = scheduler
    interface.watchdog = watchdog
    interface.coding_engine = coding_engine
    interface.router = router
    interface.desktop_app = desktop_app
    interface.sales_manager = sales_manager
    interface.games_manager = games_manager
    interface.rest_server = rest_server
    interface.ws_server = ws_server

    if desktop_app:

        async def _on_task_done(task, ctx):
            ok = getattr(ctx, "completed", False)
            desktop_app.notify_task_complete(task.goal, ok)

        scheduler.set_on_complete_callback(_on_task_done)

        async def _on_incident(component, message):
            desktop_app.notify(f"Órion — Alerta: {component}", message[:120], urgent=True)

        watchdog.set_incident_callback(_on_incident)

    if voice:
        try:
            await interface.enable_voice()
        except Exception:
            pass

    if pending:
        logger.info(f"[!] {len(pending)} objetivo(s) de sessão anterior aguardam retomada")
        for g in pending[:3]:
            logger.info(f"    → [{g['priority']}] {g['goal'][:60]}")

    subsystems = [engine, memory, observer, pipeline, planner, learning, scheduler, watchdog]
    if voice:
        subsystems.append(voice)
    if router:
        subsystems.append(router)
    if desktop_app:
        subsystems.append(desktop_app)
    if sales_manager:
        subsystems.append(sales_manager)
    if games_manager:
        subsystems.append(games_manager)
    if rest_server:
        subsystems.append(_AsyncStopWrapper(rest_server))
    if ws_server:
        subsystems.append(ws_server)

    def _on_signal(sig, frame):
        logger.info("Sinal de encerramento recebido...")
        asyncio.ensure_future(_teardown(*subsystems))

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    logger.info("═" * 60)
    logger.info("  ÓRION operacional. Aguardando diretivas.")
    if rest_server:
        logger.info("  Acesso mobile: digite /api no CLI para ver o IP")
    logger.info("═" * 60)

    await interface.run()


class _AsyncStopWrapper:
    """Adapta servidores com .stop() síncrono para a interface shutdown async."""

    def __init__(self, server):
        self._server = server

    async def shutdown(self):
        self._server.stop()


def _register_vision_tools(registry, vision) -> None:
    """Registra ScreenObserver como tools acessíveis pelo planner."""
    from tools.tool_registry import ToolDefinition

    async def vision_capture(run_ocr: bool = True, run_description: bool = False) -> dict:
        frame = await vision.capture(run_ocr=run_ocr, run_description=run_description)
        return {
            "has_image": frame.has_image,
            "width": frame.width,
            "height": frame.height,
            "ocr_text": frame.ocr_text[:500] if frame.ocr_text else "",
            "description": frame.description[:300] if frame.description else "",
        }

    async def vision_describe(question: str = "") -> str:
        return await vision.describe(question)

    async def vision_find(what: str) -> dict:
        return await vision.find_on_screen(what)

    async def vision_read_screen() -> str:
        return await vision.read_screen_text()

    async def vision_screen_changed() -> bool:
        return await vision.screen_changed()

    async def vision_find_elements(element_type: str = "botões") -> list:
        return await vision.find_ui_elements(element_type)

    for name, desc, handler, risk in [
        ("vision.capture", "Captura screenshot com OCR opcional", vision_capture, "safe"),
        ("vision.describe", "Descreve o que está na tela", vision_describe, "safe"),
        ("vision.find", "Localiza elemento específico na tela", vision_find, "safe"),
        ("vision.read_screen", "OCR completo da tela atual", vision_read_screen, "safe"),
        ("vision.screen_changed", "Verifica se a tela mudou", vision_screen_changed, "safe"),
        (
            "vision.find_elements",
            "Detecta elementos de UI (botões, campos)",
            vision_find_elements,
            "safe",
        ),
    ]:
        registry.register(
            ToolDefinition(
                name=name,
                description=desc,
                handler=handler,
                risk_level=risk,
            )
        )


async def _teardown(*subsystems) -> None:
    for sub in subsystems:
        try:
            if hasattr(sub, "shutdown"):
                await sub.shutdown()
        except Exception as e:
            logger.error(f"Shutdown {sub.__class__.__name__}: {e}")
    logger.info("Órion encerrado.")
    sys.exit(0)


if __name__ == "__main__":
    asyncio.run(bootstrap())
