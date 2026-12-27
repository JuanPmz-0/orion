"""
api/cli/interface.py — Órion Command-Line Interface

The primary human–Orion interaction layer.
Rich, async REPL with streaming output, inline confirmations,
session persistence, and special command handling.

Special commands (prefix with /):
  /status       — Show system status (memory, autonomy level, uptime)
  /memory       — Query memory store
  /tools        — List available tools
  /plan <goal>  — Show plan without executing
  /level <name> — Change autonomy level
  /audit        — Show recent audit log entries
  /reset        — Clear short-term memory
  /help         — Command reference
  /exit         — Graceful shutdown
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

from config.settings import AutonomyLevel, OrionSettings
from utils.logger import get_logger

logger = get_logger("orion.cli")

BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"
RESET = "\033[0m"
CLEAR = "\033[2K\r"

USE_COLOR = sys.stdout.isatty()


def c(text: str, color: str) -> str:
    return f"{color}{text}{RESET}" if USE_COLOR else text


BANNER = f"""
{CYAN}╔══════════════════════════════════════════════════════════╗
║                                                          ║
║    ░█████╗░██████╗░██╗░█████╗░███╗░░██╗               ║
║    ██╔══██╗██╔══██╗██║██╔══██╗████╗░██║               ║
║    ██║░░██║██████╔╝██║██║░░██║██╔██╗██║               ║
║    ██║░░██║██╔══██╗██║██║░░██║██║╚████║               ║
║    ╚█████╔╝██║░░██║██║╚█████╔╝██║░╚███║               ║
║    ░╚════╝░╚═╝░░╚═╝╚═╝░╚════╝░╚═╝░░╚══╝               ║
║                                                          ║
║    Cognitive Operating System  v0.3.0                    ║
║    Type /help for commands. Type naturally to interact.  ║
║                                                          ║
╚══════════════════════════════════════════════════════════╝{RESET}"""

HELP_TEXT = """
{bold}ÓRION CLI — Command Reference{reset}

{cyan}Natural language:{reset}
  Just type what you want Orion to do.
  "Summarize all Python files in ~/projects/myapp"
  "Find my largest files and list them"
  "Search the web for recent AI papers and save a summary"

{cyan}Special commands:{reset}
  /status              System health, memory stats, uptime
  /memory [query]      Search episodic/semantic memory
  /tools [category]    List available tools (e.g. /tools files)
  /plan <goal>         Show plan for a goal without executing
  /level <level>       Change autonomy (assisted|semi|supervised|advanced)
  /audit [n]           Show last n audit log entries (default: 10)
  /reset               Clear short-term memory for this session
  /help                Show this help
  /exit                Shutdown Orion

{cyan}During confirmation prompts:{reset}
  yes / y              Approve the action
  no / n               Reject the action

{cyan}Keyboard:{reset}
  Ctrl+C               Cancel current operation
  Ctrl+D               Exit
""".format(bold=BOLD, cyan=CYAN, reset=RESET)


class CLIInterface:
    """
    Async REPL interface. Drives the cognitive engine from stdin.
    Handles streaming output, confirmation flows, and special commands.
    """

    def __init__(self, engine, settings: OrionSettings):
        self.engine = engine
        self.settings = settings
        self._start_time = datetime.now(timezone.utc).replace(tzinfo=None)
        self._pending_ctx = None
        self._running = True
        self._input_count = 0
        self._voice = None
        self._voice_mode = False
        self.scheduler = None
        self.watchdog = None
        self.rest_server = None
        self.ws_server = None
        self.coding_engine = None
        self.router = None
        self.desktop_app = None
        self.sales_manager = None
        self.games_manager = None

    async def enable_voice(self) -> None:
        """Ativa sistema de voz. Chamado pelo bootstrap se VoiceManager disponível."""
        try:
            from voice.voice_system import VoiceManager

            self._voice = VoiceManager.from_settings(self.settings)
            await self._voice.initialize()
            await self._voice.speak_async("Orion online. Sistema de voz ativado.")
            print(
                c(
                    f"\n  🎙  Voz ativa | TTS={self._voice.tts_backend} "
                    f"STT={self._voice.stt_backend}\n",
                    CYAN,
                )
            )
        except Exception as e:
            print(c(f"  ⚠  Voz indisponível: {e}", YELLOW))

    @property
    def is_ready(self) -> bool:
        return True

    async def run(self) -> None:
        """Main REPL loop."""
        print(BANNER)
        print(
            c(
                f"  Autonomy: {self.settings.autonomy_level.value.upper()}  |  "
                f"LLM: {self.settings.llm.provider.value}/{self.settings.llm.model}\n",
                DIM,
            )
        )

        while self._running:
            try:
                raw = await self._prompt()
            except (EOFError, KeyboardInterrupt):
                print()
                await self._cmd_exit()
                break

            if not raw:
                continue

            self._input_count += 1

            if raw.startswith("/"):
                await self._handle_command(raw)
                continue

            if self._pending_ctx is not None:
                await self._handle_confirmation(raw)
                continue

            await self._handle_input(raw)

    async def _prompt(self) -> str:
        """Non-blocking stdin prompt with async compatibility."""
        prefix = c("▶ ", CYAN) if USE_COLOR else "> "
        if self._pending_ctx:
            prefix = c("⚠  confirm? ", YELLOW)

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: input(prefix).strip())

    async def _handle_input(self, raw: str) -> None:
        """Run the full cognitive cycle for natural language input."""
        print()
        t0 = asyncio.get_event_loop().time()

        try:
            ctx = await self.engine.process(raw)
        except Exception as e:
            print(c(f"\n  ✗ Error: {e}", RED))
            logger.error(f"CLI execution error: {e}", exc_info=True)
            return

        elapsed = asyncio.get_event_loop().time() - t0
        if ctx.requires_confirmation:
            self._pending_ctx = ctx
            print()
            print(c("  ╔═══ CONFIRMATION REQUIRED ═══════════════╗", YELLOW))
            for line in ctx.confirmation_prompt.split("\n"):
                print(c(f"  ║  {line}", YELLOW))
            print(c("  ╚══════════════════════════════════════════╝", YELLOW))
            print(c("  Type 'yes' to approve or 'no' to cancel.\n", YELLOW))
            return

        await self._display_results(ctx, elapsed)

    async def _handle_confirmation(self, raw: str) -> None:
        """Process a yes/no response to a pending confirmation."""
        ctx = self._pending_ctx

        confirmed = raw.lower() in ("yes", "y", "sim", "s", "ok", "approve")

        if confirmed:
            print(c("  ✓ Approved. Executing...\n", GREEN))
            self.engine.security.reset_circuit_breaker()
            ctx = await self.engine.resume_with_confirmation(ctx, confirmed=True)
            await self._display_results(ctx, 0)
        else:
            print(c("  ✗ Cancelled.\n", RED))
            await self.engine.resume_with_confirmation(ctx, confirmed=False)

    async def _display_results(self, ctx, elapsed: float) -> None:
        """Render execution results to console, leading with the natural-language reply."""
        results = ctx.execution_results or []
        errors = ctx.errors or []

        try:
            response = await self.engine.synthesize_response(ctx)
        except Exception as e:
            response = ""
            logger.error(f"synthesize_response: {e}")

        if response:
            print(c(f"  {response}\n", CYAN if USE_COLOR else None))

        if not results and not errors:
            print(c(f"  ({elapsed:.1f}s)\n", DIM))
            return

        success_count = sum(1 for r in results if r.get("success"))
        fail_count = len(results) - success_count

        status_color = GREEN if fail_count == 0 else (YELLOW if success_count > 0 else RED)
        print(
            c(
                f"  ✓ {success_count}/{len(results)} actions completed"
                + (f" | {fail_count} failed" if fail_count else "")
                + f" | {elapsed:.1f}s",
                status_color,
            )
        )

        for r in results:
            icon = "✓" if r.get("success") else "✗"
            color = GREEN if r.get("success") else RED
            output = r.get("result") or r.get("output") or ""
            if isinstance(output, str) and len(output) > 200:
                output = output[:200] + "..."
            print(c(f"  {icon} [{r.get('tool', '?')}]", color) + (f" {output}" if output else ""))

        for err in errors:
            print(c(f"  ✗ {err}", RED))

        print()

    async def _handle_command(self, raw: str) -> None:
        parts = raw[1:].strip().split(maxsplit=1)
        cmd = parts[0].lower() if parts else ""
        arg = parts[1] if len(parts) > 1 else ""

        handlers = {
            "status": self._cmd_status,
            "memory": lambda: self._cmd_memory(arg),
            "tools": lambda: self._cmd_tools(arg),
            "plan": lambda: self._cmd_plan(arg),
            "level": lambda: self._cmd_level(arg),
            "audit": lambda: self._cmd_audit(arg),
            "reset": self._cmd_reset,
            "help": self._cmd_help,
            "exit": self._cmd_exit,
            "quit": self._cmd_exit,
            "skills": self._cmd_skills,
            "goals": self._cmd_goals,
            "voz": self._cmd_voice,
            "voice": self._cmd_voice,
            "rollback": self._cmd_rollback,
            "security": self._cmd_security,
            "api": self._cmd_api,
            "agenda": self._cmd_agenda,
            "saude": self._cmd_health,
            "code": lambda: self._cmd_code(arg),
            "desktop": self._cmd_desktop,
            "notificar": lambda: self._cmd_notify(arg),
            "conectores": self._cmd_connectors,
            "vendas": lambda: self._cmd_sales(arg),
            "leads": lambda: self._cmd_sales("lista " + arg),
            "jogo": lambda: self._cmd_game(arg),
            "rpg": lambda: self._cmd_rpg(arg),
        }

        handler = handlers.get(cmd)
        if handler:
            try:
                await handler()
            except Exception as e:
                print(c(f"  Erro no comando: {e}", RED))
        else:
            print(c(f"  Comando desconhecido: /{cmd}. Use /help.", YELLOW))

    async def _cmd_skills(self) -> None:
        """Lista skills aprendidas pelo LearningEngine."""
        try:
            learning = getattr(self.engine.pipeline, "learning", None)
            if not learning:
                print(c("  LearningEngine não conectado.", YELLOW))
                return
            summary = learning.get_all_skills_summary()
            stats = learning.stats
            print(
                c(
                    f"\n  Skills aprendidas ({stats['total_skills']} total, "
                    f"{stats['reliable_skills']} confiáveis):\n",
                    CYAN,
                )
            )
            print(c(f"  {summary}", DIM))
            print(
                c(
                    f"\n  Cache LLM: {stats['llm_cache_entries']} entradas | "
                    f"Falhas registradas: {stats['failure_patterns']}\n",
                    DIM,
                )
            )
        except Exception as e:
            print(c(f"  Erro: {e}", RED))

    async def _cmd_goals(self) -> None:
        """Mostra fila de goals e progresso."""
        try:
            pending = self.engine.planner.get_pending_goals()
            print(c(f"\n  Goals pendentes: {len(pending)}\n", CYAN))
            if not pending:
                print(c("  Nenhum goal pendente.", DIM))
            for g in pending:
                pct = self.engine.planner.get_progress(g["goal_id"]).get("pct", "?")
                print(
                    c(f"  [{g['priority']}] ", YELLOW)
                    + c(f"{g['goal'][:60]}", CYAN)
                    + c(f"  {pct}%  {g['created_at'][:19]}", DIM)
                )
            print()
        except Exception as e:
            print(c(f"  Erro: {e}", RED))

    async def _cmd_voice(self) -> None:
        """Ativa/desativa modo de entrada por voz ou faz teste."""
        if not self._voice:
            print(c("  Sistema de voz não disponível.", YELLOW))
            print(c("  Configure OPENAI_API_KEY para STT/TTS de qualidade.", DIM))
            print(c("  A voz nativa (offline) está disponível para síntese.\n", DIM))
            return
        self._voice_mode = not self._voice_mode
        state = "ATIVADO" if self._voice_mode else "DESATIVADO"
        print(c(f"  🎙  Modo de voz: {state}\n", GREEN if self._voice_mode else YELLOW))
        if self._voice_mode:
            await self._voice.speak_async("Modo de voz ativado. Pode falar.")

    async def _cmd_rollback(self) -> None:
        """Mostra e executa rollback das últimas ações reversíveis."""
        actions = self.engine.security.get_rollback_actions()
        if not actions:
            print(c("  Nenhuma ação reversível disponível.\n", DIM))
            return
        print(c(f"\n  Ações reversíveis disponíveis ({len(actions)}):\n", CYAN))
        for i, a in enumerate(actions[:5], 1):
            print(
                c(f"  {i}. ", DIM)
                + c(f"{a['rollback_tool']}", YELLOW)
                + c(f"  (desfaz {a['original_tool']})", DIM)
            )
        print(c("\n  Digite o número para executar ou Enter para cancelar: ", YELLOW), end="")
        try:
            loop = asyncio.get_running_loop()
            choice = await loop.run_in_executor(None, input)
            if choice.strip().isdigit():
                idx = int(choice.strip()) - 1
                if 0 <= idx < len(actions):
                    a = actions[idx]
                    result = await self.engine.pipeline._registry.call(
                        a["rollback_tool"], a["inputs"]
                    )
                    print(c(f"  ✓ Rollback executado: {result}\n", GREEN))
                    self.engine.security._rollback_stack.pop(-(idx + 1))
        except Exception as e:
            print(c(f"  Erro no rollback: {e}\n", RED))

    async def _cmd_security(self) -> None:
        """Mostra estatísticas de segurança da sessão."""
        stats = self.engine.security.session_stats
        print(c("\n  ╔═══ SEGURANÇA ═══════════════════════════╗", CYAN))
        print(c(f"  ║  Nível:      {stats['autonomy_level']}", CYAN))
        print(c(f"  ║  Calls:      {stats['total_calls']}", CYAN))
        print(c(f"  ║  Bloqueadas: {stats['blocked']}", RED if stats["blocked"] else CYAN))
        print(c(f"  ║  Audit log:  {stats['audit_entries']} entradas", CYAN))
        print(c(f"  ║  Rollback:   {stats['rollback_available']} ações disponíveis", CYAN))
        print(c("  ╚═════════════════════════════════════════╝\n", CYAN))

    async def _cmd_api(self) -> None:
        """Ponto 9: mostra informações de acesso REST/WS para mobile."""
        rest = getattr(self, "rest_server", None)
        ws = getattr(self, "ws_server", None)

        if not rest and not ws:
            print(c("\n  API REST/WS não está ativa.", YELLOW))
            print(c("  Habilite em config/orion.yaml: api.enable_rest / api.enable_ws\n", DIM))
            return

        ip = rest._get_local_ip() if rest else (ws._get_local_ip() if ws else "localhost")
        print(c("\n  ╔═══ ACESSO MOBILE/REMOTO ═══════════════════╗", CYAN))
        if rest:
            print(c(f"  ║  REST: http://{ip}:{rest.port}", CYAN))
            print(c("  ║    GET  /status   — estado do sistema", DIM))
            print(c('  ║    POST /query    — {"input": "sua pergunta"}', DIM))
            print(c("  ║    GET  /skills   — skills aprendidas", DIM))
            print(c("  ║    GET  /goals    — objetivos pendentes", DIM))
            if rest.token:
                print(c(f"  ║    Header: X-Orion-Token: {rest.token}", YELLOW))
        if ws:
            print(c(f"  ║  WebSocket: ws://{ip}:{ws.port}", CYAN))
            print(c('  ║    {"type": "query", "input": "..."}', DIM))
        print(c("  ║", CYAN))
        print(c("  ║  Conecte o app do celular na mesma rede Wi-Fi", DIM))
        print(c("  ╚═════════════════════════════════════════════╝\n", CYAN))

    async def _cmd_agenda(self) -> None:
        """Ponto 10: lista tarefas agendadas pelo Scheduler."""
        scheduler = getattr(self, "scheduler", None)
        if not scheduler:
            print(c("\n  Scheduler não disponível.\n", YELLOW))
            return
        tasks = scheduler.list_tasks()
        print(c(f"\n  ╔═══ AGENDA ({len(tasks)} tarefa(s)) ═══════════════╗", CYAN))
        if not tasks:
            print(c("  ║  Nenhuma tarefa agendada.", DIM))
        for t in tasks:
            status = "●" if t["enabled"] else "○"
            color = GREEN if t["enabled"] else DIM
            next_run = (t.get("next_run") or "?")[:19]
            print(
                c(f"  ║  {status} ", color)
                + c(f"{t['goal'][:35]:<35}", CYAN)
                + c(f" [{t['schedule_type']}] → {next_run}", DIM)
            )
        print(c("  ╚═══════════════════════════════════════════╝", CYAN))
        print(c("  Use: /agenda_add <intervalo_min> <objetivo> para criar\n", DIM))

    async def _cmd_health(self) -> None:
        """Ponto 10: mostra relatório de saúde do Watchdog."""
        watchdog = getattr(self, "watchdog", None)
        if not watchdog:
            print(c("\n  Watchdog não disponível.\n", YELLOW))
            return
        report = watchdog.health_report()
        overall = "SAUDÁVEL" if report["overall_healthy"] else "ATENÇÃO"
        color = GREEN if report["overall_healthy"] else YELLOW
        print(c(f"\n  ╔═══ SAÚDE DO SISTEMA: {overall} ═══════════╗", color))
        for name, status in report["components"].items():
            icon = "✓" if status["healthy"] else "✗"
            scolor = GREEN if status["healthy"] else RED
            print(c(f"  ║  {icon} {name:<15} ", scolor) + c(status["message"][:40], DIM))
        if report["recovery_log"]:
            print(c("  ║", color))
            print(c("  ║  Últimas recuperações automáticas:", DIM))
            for r in report["recovery_log"][-3:]:
                print(c(f"  ║    {r['component']}: {r['action']}", DIM))
        print(c("  ╚═══════════════════════════════════════════╝\n", color))

    async def _cmd_code(self, args: str) -> None:
        """Coding avançado — geração, execução, edição e debugging de código."""
        eng = getattr(self, "coding_engine", None)
        if not eng:
            print(c("\n  Coding Engine não está disponível.\n", YELLOW))
            return
        from coding.coding_cli import handle_code_command

        await handle_code_command(args, eng)

    async def _cmd_sales(self, args: str) -> None:
        """Ponto 5: Prospecção, leads e envio de emails comerciais."""
        mgr = getattr(self, "sales_manager", None)
        if not mgr:
            print(c("\n  Sales Manager não disponível.\n", YELLOW))
            return
        from sales.sales_manager import handle_sales_command

        await handle_sales_command(args, mgr)

    async def _cmd_game(self, args: str) -> None:
        """Ponto 4: Jogos de tabuleiro com AlphaZero."""
        mgr = getattr(self, "games_manager", None)
        if not mgr:
            print(c("\n  Games Manager não disponível.\n", YELLOW))
            return
        from games.games_manager import handle_game_command

        await handle_game_command(args, mgr)

    async def _cmd_rpg(self, args: str) -> None:
        """Ponto 4: RPG de turno com narrativa gerada pelo Claude."""
        mgr = getattr(self, "games_manager", None)
        if not mgr:
            print(c("\n  Games Manager não disponível.\n", YELLOW))
            return
        from games.games_manager import handle_rpg_command

        await handle_rpg_command(args, mgr)

    async def _cmd_desktop(self) -> None:
        """Ponto 3: mostra status e controles do app de desktop."""
        app = self.desktop_app
        if not app:
            print(c("\n  Desktop App não inicializado.\n", YELLOW))
            print(c("  pip install pystray pillow keyboard plyer pywebview\n", DIM))
            return

        caps = app.capabilities
        print(c("\n  ╔═══ APP DE DESKTOP ══════════════════════════╗", CYAN))
        print(c(f"  ║  Sistema:       {caps['platform']}", CYAN))
        print(
            c(
                f"  ║  Bandeja:       {'ativa' if caps['tray'] else 'inativa (pip install pystray pillow)'}",
                GREEN if caps["tray"] else DIM,
            )
        )
        print(
            c(
                f"  ║  Hotkey:        {'Ctrl+Espaço / Ctrl+Shift+O' if caps['hotkey'] else 'inativa (pip install keyboard)'}",
                GREEN if caps["hotkey"] else DIM,
            )
        )
        print(
            c(
                f"  ║  Notificações:  {caps['notifications']}",
                GREEN if caps["notifications"] != "none" else DIM,
            )
        )
        print(
            c(
                f"  ║  Chat (webview):{'ativo' if caps['webview_chat'] else 'usa navegador (pip install pywebview)'}",
                GREEN if caps["webview_chat"] else DIM,
            )
        )
        print(c("  ╠═══ AÇÕES ═══════════════════════════════════╣", CYAN))
        print(c("  ║  /desktop chat    → abre janela de chat", DIM))
        print(c("  ║  /desktop quick   → abre caixa de comando rápido", DIM))
        print(c("  ║  /notificar <msg> → envia notificação de teste", DIM))
        print(c("  ╚═════════════════════════════════════════════╝\n", CYAN))

        pass

    async def _cmd_notify(self, msg: str) -> None:
        """Envia notificação nativa de teste."""
        app = self.desktop_app
        if not app:
            print(c("\n  Desktop App não disponível.\n", YELLOW))
            return
        text = msg.strip() or "Teste de notificação do Órion"
        app.notify("Orion", text)
        print(c(f"\n  Notificação enviada: '{text}'\n", GREEN))

    async def _cmd_connectors(self) -> None:
        """Mostra status dos conectores externos (WhatsApp/Telegram/Instagram)."""
        router = self.router
        if not router:
            print(c("\n  Nenhum conector ativo.\n", YELLOW))
            print(c("  Para ativar, configure a seção 'connectors' no orion.yaml.\n", DIM))
            return
        stats = router.stats
        print(c("\n  ╔═══ CONECTORES EXTERNOS ═══════════════════╗", CYAN))
        print(c(f"  ║  Msgs processadas: {stats['messages_processed']}", CYAN))
        print(c(f"  ║  Conversas ativas: {stats['active_conversations']}", CYAN))
        print(c(f"  ║  Fila pendente:    {stats['queue_size']}", CYAN))
        print(c(f"  ║  Plataformas:      {', '.join(stats['connectors']) or 'nenhuma'}", CYAN))
        print(c("  ╚═══════════════════════════════════════════╝\n", CYAN))

    async def _cmd_status(self) -> None:
        uptime = datetime.now(timezone.utc).replace(tzinfo=None) - self._start_time
        registry = self.engine.pipeline._registry
        tool_count = len(registry._tools) if registry else 0

        snap = await self.engine.observer.snapshot()

        print(c("\n  ╔═══ ÓRION STATUS ════════════════════════════╗", CYAN))
        print(c(f"  ║  Uptime:     {str(uptime).split('.')[0]}", CYAN))
        print(c(f"  ║  Autonomy:   {self.settings.autonomy_level.value}", CYAN))
        print(
            c(
                f"  ║  LLM:        {self.settings.llm.provider.value}/{self.settings.llm.model}",
                CYAN,
            )
        )
        print(c(f"  ║  Tools:      {tool_count} registered", CYAN))
        print(c(f"  ║  CPU:        {snap.cpu_percent or '?'}%", CYAN))
        print(c(f"  ║  Memory:     {snap.memory_percent or '?'}%", CYAN))
        print(c(f"  ║  Network:    {'online' if snap.network_connected else 'offline'}", CYAN))
        print(c(f"  ║  Requests:   {self._input_count}", CYAN))
        print(c("  ╚═════════════════════════════════════════════╝\n", CYAN))

    async def _cmd_memory(self, query: str = "") -> None:
        if query:
            results = await self.engine.memory.search_relevant(query, k=10)
            print(c(f"\n  Memory search: '{query}'\n", CYAN))
            if not results:
                print(c("  No results found.", DIM))
            for i, r in enumerate(results, 1):
                print(c(f"  {i}. [{r.get('type', '?')}] ", DIM) + r.get("content", "")[:120])
        else:
            prefs = self.engine.memory._long_term.get_all_preferences()
            recent = self.engine.memory._episodic.search_recent(limit=5, hours=24)
            print(c("\n  Recent episodic (24h):\n", CYAN))
            for ep in recent:
                print(c("  • ", DIM) + ep.get("content", "")[:100])
            if prefs:
                print(c("\n  Stored preferences:\n", CYAN))
                for k, v in prefs.items():
                    print(c(f"  {k}: ", DIM) + str(v))
        print()

    async def _cmd_tools(self, category: str = "") -> None:
        registry = self.engine.pipeline._registry
        if not registry:
            print(c("  Registry not initialized.", RED))
            return

        print(c("\n  Available tools:\n", CYAN))
        for name, tool in sorted(registry._tools.items()):
            if category and not name.startswith(category):
                continue
            risk_color = {
                "safe": GREEN,
                "low": GREEN,
                "medium": YELLOW,
                "high": RED,
                "critical": MAGENTA,
            }.get(tool.risk_level, RESET)
            print(
                c(f"  {name:<30}", CYAN)
                + c(f"[{tool.risk_level:<8}]", risk_color)
                + f" {tool.description}"
            )
        print()

    async def _cmd_plan(self, goal: str) -> None:
        if not goal:
            print(c("  Usage: /plan <your goal>", YELLOW))
            return

        print(c(f"\n  Planning: {goal}\n", CYAN))

        from core.cognition.cognitive_engine import CognitiveContext

        ctx = CognitiveContext(raw_input=goal)
        ctx.interpreted_intent = {
            "primary_goal": goal,
            "intent_type": "task",
            "entities": [],
            "requires_tools": True,
            "summary": goal,
        }

        try:
            plan = await self.engine.planner.plan(ctx)
            steps = plan.get("steps", [])
            print(c(f"  Steps ({len(steps)}):\n", CYAN))
            for i, step in enumerate(steps, 1):
                risk_color = {"safe": GREEN, "low": GREEN, "medium": YELLOW, "high": RED}.get(
                    step.get("risk_level", "safe"), RESET
                )
                print(
                    c(f"  {i}. ", BOLD)
                    + c(f"[{step.get('risk_level', '?')}] ", risk_color)
                    + c(f"{step.get('name', step.get('id', '?'))}", BOLD)
                    + f": {step.get('description', '')}"
                )
                print(
                    c(f"     Tool: {step.get('tool', '?')} | Inputs: {step.get('inputs', {})}", DIM)
                )
        except Exception as e:
            print(c(f"  Planning error: {e}", RED))
        print()

    async def _cmd_level(self, level: str) -> None:
        level_map = {
            "assisted": AutonomyLevel.ASSISTED,
            "semi": AutonomyLevel.SEMI_AUTONOMOUS,
            "supervised": AutonomyLevel.SUPERVISED,
            "advanced": AutonomyLevel.ADVANCED,
        }
        lvl = level_map.get(level.lower())
        if not lvl:
            print(c(f"  Valid levels: {', '.join(level_map.keys())}", YELLOW))
            return
        self.settings.security.autonomy_level = lvl
        print(c(f"  ✓ Autonomy level set to: {lvl.value}\n", GREEN))

    async def _cmd_audit(self, arg: str = "") -> None:
        n = int(arg) if arg.isdigit() else 10
        audit_path = self.settings.security.audit_log_path

        if not audit_path.exists():
            print(c("  No audit log found.", DIM))
            return

        lines = audit_path.read_text().strip().splitlines()
        recent = lines[-n:]

        print(c(f"\n  Last {len(recent)} audit entries:\n", CYAN))
        for line in recent:
            try:
                import json as _json

                rec = _json.loads(line)
                decision_color = (
                    GREEN
                    if rec["decision"] == "allow"
                    else (YELLOW if rec["decision"] == "confirm" else RED)
                )
                print(
                    c(f"  {rec['ts'][:19]} ", DIM)
                    + c(f"[{rec['decision'].upper():<7}] ", decision_color)
                    + c(f"{rec['tool']:<30}", CYAN)
                    + c(f"risk={rec['risk']}", DIM)
                )
            except Exception:
                print(c(f"  {line[:100]}", DIM))
        print()

    async def _cmd_reset(self) -> None:
        self.engine.memory._short.clear()
        print(c("  ✓ Short-term memory cleared.\n", GREEN))

    async def _cmd_help(self) -> None:
        print(HELP_TEXT)

    async def _cmd_exit(self) -> None:
        print(c("\n  Shutting down Órion... ", CYAN))
        self._running = False
