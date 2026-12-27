"""
games/games_manager.py — Manager central do módulo de jogos

Coordena AlphaZeroEngine (jogos de tabuleiro) + RPGEngine.
Registra tools e expõe comandos /jogo e /rpg no CLI.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from utils.logger import get_logger

logger = get_logger("orion.games")

RESET = "\033[0m"
CYAN = "\033[96m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
RED = "\033[91m"
DIM = "\033[2m"
BOLD = "\033[1m"


def c(text: str, col: str = "") -> str:
    return f"{col}{text}{RESET}" if col else text


class GamesManager:
    """Interface única para todos os jogos do Órion."""

    SUPPORTED_BOARD_GAMES = {
        "tictactoe": "Jogo da Velha 3x3",
        "connect4": "Connect Four 6x7",
        "chess": "Xadrez (simplificado)",
        "checkers": "Damas 8x8",
    }

    def __init__(self, settings, llm):
        self.settings = settings
        self._llm = llm
        self._az_engines: dict = {}
        self._rpg: Optional[object] = None
        self._models_dir = Path(settings.memory.db_path).parent / "game_models"

    async def initialize(self) -> None:
        self._models_dir.mkdir(parents=True, exist_ok=True)
        from games.rpg_engine import RPGEngine

        self._rpg = RPGEngine(self.settings, self._llm)
        await self._rpg.initialize()
        logger.info(
            f"Games Manager: RPG pronto | jogos de tabuleiro: {list(self.SUPPORTED_BOARD_GAMES)}"
        )

    async def get_board_engine(self, game: str):
        """Carrega/retorna engine AlphaZero para o jogo especificado."""
        if game not in self._az_engines:
            from games.alphazero_engine import AlphaZeroEngine

            engine = AlphaZeroEngine(game, models_dir=self._models_dir, num_simulations=150)
            await engine.initialize()
            self._az_engines[game] = engine
        return self._az_engines[game]

    async def play_board_game(self, game: str, vs_ai: bool = True) -> dict:
        """Inicia uma partida de jogo de tabuleiro."""
        if game not in self.SUPPORTED_BOARD_GAMES:
            return {
                "error": f"Jogo não suportado: {game}. "
                f"Disponíveis: {list(self.SUPPORTED_BOARD_GAMES)}"
            }
        engine = await self.get_board_engine(game)
        state = engine.new_game()
        return {
            "success": True,
            "game": game,
            "display": self.SUPPORTED_BOARD_GAMES[game],
            "board": state.to_string(),
            "moves": [state.move_to_str(m) for m in state.legal_moves()[:10]],
            "vs_ai": vs_ai,
            "your_turn": True,
        }

    async def make_move(self, game: str, move_str: str, current_board_str: str = "") -> dict:
        """Faz uma jogada e retorna resposta da IA."""
        engine = await self.get_board_engine(game)
        state = engine.new_game()

        try:
            move = state.str_to_move(move_str)
            if move not in state.legal_moves():
                return {
                    "error": f"Jogada inválida: {move_str}",
                    "legal_moves": [state.move_to_str(m) for m in state.legal_moves()[:8]],
                }
            state = state.apply_move(move)
        except Exception as e:
            return {"error": f"Jogada inválida: {e}"}

        if state.is_terminal():
            w = state.winner()
            return {
                "board": state.to_string(),
                "game_over": True,
                "winner": "você" if w == 1 else ("IA" if w == -1 else "empate"),
                "result": w,
            }

        ai_move = await engine.best_move(state)
        if ai_move:
            ai_move_str = state.move_to_str(ai_move)
            state = state.apply_move(ai_move)
        else:
            ai_move_str = "pass"

        game_over = state.is_terminal()
        w = state.winner() if game_over else None

        return {
            "board": state.to_string(),
            "ai_move": ai_move_str,
            "game_over": game_over,
            "winner": ("você" if w == 1 else ("IA" if w == -1 else "empate"))
            if game_over
            else None,
            "legal_moves": [state.move_to_str(m) for m in state.legal_moves()[:8]],
        }

    async def train_board_game(self, game: str, num_games: int = 50) -> dict:
        """Treina o modelo AlphaZero com self-play."""
        engine = await self.get_board_engine(game)
        count = [0]

        def progress(current, total, wins):
            count[0] = current

        result = await engine.train(num_games=num_games, on_progress=progress)
        return result

    async def rpg_new(self, name: str, class_name: str = "Guerreiro", race: str = "Humano") -> dict:
        return await self._rpg.create_character(name, class_name, race)

    async def rpg_action(self, player_input: str) -> dict:
        return await self._rpg.action(player_input)

    async def rpg_save(self, slot: str = "auto") -> str:
        return await self._rpg.save_game(slot)

    async def rpg_load(self, slot: str = "auto") -> bool:
        return await self._rpg.load_game(slot)

    def rpg_status(self) -> str:
        return self._rpg._status_display() if self._rpg else "RPG não disponível"

    def rpg_list_saves(self) -> list:
        return self._rpg.list_saves() if self._rpg else []

    @property
    def stats(self) -> dict:
        az_stats = {g: e.stats for g, e in self._az_engines.items()}
        return {
            "board_games_loaded": list(self._az_engines),
            "rpg_active": self._rpg.current_save is not None if self._rpg else False,
            "models_dir": str(self._models_dir),
            "alphazero": az_stats,
        }

    async def shutdown(self) -> None:
        for engine in self._az_engines.values():
            await engine.shutdown()
        if self._rpg:
            await self._rpg.shutdown()
        logger.info("Games Manager encerrado")


def register_games_tools(registry, games_manager: GamesManager) -> None:
    from tools.tool_registry import ToolDefinition

    async def game_play(game: str, vs_ai: bool = True) -> dict:
        return await games_manager.play_board_game(game, vs_ai)

    async def game_move(game: str, move: str) -> dict:
        return await games_manager.make_move(game, move)

    async def game_train(game: str, num_games: int = 30) -> dict:
        return await games_manager.train_board_game(game, num_games)

    async def game_list() -> dict:
        return {"games": GamesManager.SUPPORTED_BOARD_GAMES}

    async def rpg_new(name: str, class_name: str = "Guerreiro", race: str = "Humano") -> dict:
        return await games_manager.rpg_new(name, class_name, race)

    async def rpg_action(player_input: str) -> dict:
        return await games_manager.rpg_action(player_input)

    async def rpg_save(slot: str = "auto") -> str:
        return await games_manager.rpg_save(slot)

    async def rpg_load(slot: str = "auto") -> dict:
        ok = await games_manager.rpg_load(slot)
        return {"success": ok, "slot": slot}

    async def rpg_status() -> str:
        return games_manager.rpg_status()

    async def games_stats() -> dict:
        return games_manager.stats

    entries = [
        ("game.play", "Inicia partida de jogo de tabuleiro", game_play, "safe"),
        ("game.move", "Faz jogada no jogo de tabuleiro", game_move, "safe"),
        ("game.train", "Treina AlphaZero com self-play", game_train, "safe"),
        ("game.list", "Lista jogos de tabuleiro disponíveis", game_list, "safe"),
        ("rpg.new", "Cria personagem e inicia aventura RPG", rpg_new, "safe"),
        ("rpg.action", "Executa ação no RPG de turno", rpg_action, "safe"),
        ("rpg.save", "Salva jogo RPG", rpg_save, "safe"),
        ("rpg.load", "Carrega save do RPG", rpg_load, "safe"),
        ("rpg.status", "Status do personagem RPG", rpg_status, "safe"),
        ("games.stats", "Estatísticas do módulo de jogos", games_stats, "safe"),
    ]
    for name, desc, handler, risk in entries:
        registry.register(
            ToolDefinition(name=name, description=desc, handler=handler, risk_level=risk)
        )
    logger.info(f"Games tools registradas: {len(entries)}")


async def handle_game_command(args: str, manager: GamesManager) -> None:
    """/jogo — comandos de jogos de tabuleiro."""
    parts = args.strip().split(maxsplit=1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if not args or sub == "help":
        print(c("\n  /jogo lista              — jogos disponíveis", CYAN))
        print(c("  /jogo tictactoe          — inicia Jogo da Velha", CYAN))
        print(c("  /jogo connect4           — inicia Connect Four", CYAN))
        print(c("  /jogo chess              — inicia Xadrez", CYAN))
        print(c("  /jogo checkers           — inicia Damas", CYAN))
        print(c("  /jogo treinar <jogo> [N] — treina IA com N partidas", CYAN))
        print(c("  /jogo stats              — estatísticas dos modelos\n", CYAN))
        return

    if sub == "lista":
        print(c("\n  Jogos disponíveis:\n", BOLD))
        for key, name in GamesManager.SUPPORTED_BOARD_GAMES.items():
            print(c(f"  /jogo {key:<12}", CYAN) + c(f" — {name}", DIM))
        print()

    elif sub in GamesManager.SUPPORTED_BOARD_GAMES:
        result = await manager.play_board_game(sub)
        if "error" in result:
            print(c(f"\n  Erro: {result['error']}\n", RED))
            return
        print(c(f"\n  {result['display']}\n", BOLD))
        print(c(result["board"], CYAN))
        print(c(f"\n  Jogadas possíveis: {', '.join(result['moves'][:8])}", DIM))
        print(c("  Use: /jogo jogada <game> <move>\n", DIM))

    elif sub == "jogada":
        game_move_parts = rest.split(maxsplit=1)
        if len(game_move_parts) < 2:
            print(c("  Uso: /jogo jogada <game> <movimento>\n", YELLOW))
            return
        game_name = game_move_parts[0]
        move_str = game_move_parts[1]
        result = await manager.make_move(game_name, move_str)
        if "error" in result:
            print(c(f"\n  Jogada inválida: {result['error']}", RED))
            if "legal_moves" in result:
                print(c(f"  Válidas: {', '.join(result['legal_moves'])}", DIM))
            print()
            return
        print(c(f"\n{result['board']}", CYAN))
        if result.get("ai_move"):
            print(c(f"\n  IA jogou: {result['ai_move']}", YELLOW))
        if result.get("game_over"):
            w = result.get("winner", "empate")
            color = GREEN if w == "você" else (RED if w == "IA" else YELLOW)
            print(c(f"\n  Fim de jogo! Resultado: {w.upper()}\n", color))
        else:
            print(c(f"\n  Suas jogadas: {', '.join(result.get('legal_moves', []))}\n", DIM))

    elif sub == "treinar":
        train_parts = rest.split()
        game_name = train_parts[0] if train_parts else ""
        num_games = int(train_parts[1]) if len(train_parts) > 1 else 30
        if not game_name:
            print(c("  Uso: /jogo treinar <game> [num_partidas]\n", YELLOW))
            return
        print(c(f"\n  Treinando {game_name} com {num_games} partidas...", CYAN))
        print(c("  (isso pode levar alguns minutos)\n", DIM))
        result = await manager.train_board_game(game_name, num_games)
        print(c(f"  Treinamento concluído em {result['elapsed_s']}s", GREEN))
        print(
            c(
                f"  Partidas: {result['games']} | "
                f"Vitórias: {result['wins'].get(1, 0)} | "
                f"Derrotas: {result['wins'].get(-1, 0)} | "
                f"Empates: {result['wins'].get(0, 0)}\n",
                DIM,
            )
        )

    elif sub == "stats":
        stats = manager.stats
        print(c("\n  ╔═══ MÓDULO DE JOGOS ═══════════════════════╗", CYAN))
        print(c(f"  ║  Modelos carregados: {stats['board_games_loaded']}", CYAN))
        print(c(f"  ║  RPG ativo: {stats['rpg_active']}", CYAN))
        for game, gs in stats.get("alphazero", {}).items():
            print(c(f"  ║  {game}: {gs.get('games_played', 0)} partidas treinadas", DIM))
        print(c("  ╚═══════════════════════════════════════════╝\n", CYAN))
    else:
        print(c(f"  Subcomando desconhecido: {sub}. Use /jogo help\n", YELLOW))


async def handle_rpg_command(args: str, manager: GamesManager) -> None:
    """/rpg — comandos do RPG de turno."""
    parts = args.strip().split(maxsplit=1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if not args or sub == "help":
        print(c("\n  /rpg novo <nome> [classe] — cria personagem", CYAN))
        print(c("  /rpg <ação>               — executa ação na aventura", CYAN))
        print(c("  /rpg status               — mostra stats do personagem", CYAN))
        print(c("  /rpg salvar [slot]        — salva o jogo", CYAN))
        print(c("  /rpg carregar [slot]      — carrega save", CYAN))
        print(c("  /rpg saves                — lista saves disponíveis", CYAN))
        print(c("\n  Classes: Guerreiro Mago Arqueiro Clérigo Ladino", DIM))
        print(c("  Durante aventura: inventario | status | missoes | [ação livre]\n", DIM))
        return

    if sub == "novo":
        p = rest.split() if rest else []
        name = p[0] if p else "Herói"
        cls = p[1] if len(p) > 1 else "Guerreiro"
        print(c(f"\n  Criando {name} ({cls})...\n", CYAN))
        result = await manager.rpg_new(name, cls)
        if result.get("success"):
            print(c(f"  Personagem criado! Save: {result.get('save_id', '')}\n", GREEN))
            print(result.get("narrative", ""))
            print()
        else:
            print(c(f"  Erro: {result.get('error', '')}\n", RED))

    elif sub == "status":
        print(c("\n" + manager.rpg_status() + "\n", CYAN))

    elif sub == "salvar":
        slot = rest or "auto"
        msg = await manager.rpg_save(slot)
        print(c(f"\n  {msg}\n", GREEN))

    elif sub == "carregar":
        slot = rest or "auto"
        ok = await manager.rpg_load(slot)
        if ok:
            print(c(f"\n  Save '{slot}' carregado!\n", GREEN))
            print(c(manager.rpg_status(), CYAN))
        else:
            print(c(f"\n  Save '{slot}' não encontrado.\n", RED))

    elif sub == "saves":
        saves = manager.rpg_list_saves()
        if not saves:
            print(c("\n  Nenhum save encontrado.\n", DIM))
            return
        print(c(f"\n  Saves disponíveis ({len(saves)}):\n", BOLD))
        for s in saves:
            print(
                c(f"  [{s['slot']}] ", DIM)
                + c(f"{s['character']}", CYAN)
                + c(f" Nv.{s['level']} — {s['updated_at']}", DIM)
            )
        print()
    else:
        action = args.strip()
        if not action:
            print(c("  Use /rpg help para ver os comandos.\n", DIM))
            return
        result = await manager.rpg_action(action)
        if "error" in result:
            print(c(f"\n  {result['error']}\n", RED))
            return
        print()
        print(result.get("narrative", ""))
        if result.get("combat"):
            hp = result.get("hp", "?")
            ehp = result.get("enemy_hp")
            if ehp is not None and not result.get("combat_over"):
                print(c(f"\n  HP: {hp} | Inimigo HP: {ehp}", YELLOW))
                print(c("  Ações: atacar | defender | habilidade | item <nome> | fugir", DIM))
        else:
            loc = result.get("location", "")
            time = result.get("time", "")
            hp = result.get("hp", "?")
            if loc:
                print(c(f"\n  📍 {loc} | ⏰ {time} | ❤️ {hp}", DIM))
        print()
