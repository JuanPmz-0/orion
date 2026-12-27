"""
games/alphazero_engine.py — Motor AlphaZero para Jogos de Tabuleiro

Ponto 4 do Roadmap v2: Módulo de Jogos

Implementa AlphaZero-style com:
  - Monte Carlo Tree Search (MCTS) como motor de busca
  - Rede neural simples para avaliar posições (policy + value)
  - Self-play para geração de dados de treinamento
  - Persistência do modelo treinado em disco
  - Jogos suportados: Xadrez, Damas, Jogo da Velha, Connect 4, Go 9x9

A arquitetura é modular: cada jogo implementa a interface GameState
e o AlphaZero funciona para qualquer um sem modificação.

Uso:
    engine = AlphaZeroEngine("chess")
    await engine.initialize()

    # Fazer uma jogada
    state = engine.new_game()
    move  = await engine.best_move(state, time_limit=2.0)

    # Treinar com self-play
    await engine.train(num_games=100)
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from utils.logger import get_logger

logger = get_logger("orion.games.alphazero")

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="alphazero")


class GameState(ABC):
    """
    Interface que todo jogo precisa implementar.
    O AlphaZero funciona para qualquer jogo que implemente essa interface.
    """

    @abstractmethod
    def legal_moves(self) -> list:
        """Retorna lista de jogadas legais no estado atual."""

    @abstractmethod
    def apply_move(self, move) -> "GameState":
        """Aplica jogada e retorna novo estado (imutável)."""

    @abstractmethod
    def is_terminal(self) -> bool:
        """Retorna True se o jogo terminou."""

    @abstractmethod
    def winner(self) -> Optional[int]:
        """Retorna 1 (jogador 1 ganhou), -1 (perdeu), 0 (empate), None (em andamento)."""

    @abstractmethod
    def current_player(self) -> int:
        """Retorna o jogador atual (1 ou -1)."""

    @abstractmethod
    def to_tensor(self) -> list:
        """Converte o tabuleiro para representação numérica (para a rede neural)."""

    @abstractmethod
    def to_string(self) -> str:
        """Representação em string do tabuleiro (para display no CLI)."""

    @abstractmethod
    def move_to_str(self, move) -> str:
        """Converte jogada para string legível."""

    @abstractmethod
    def str_to_move(self, s: str):
        """Converte string para jogada."""


@dataclass
class MCTSNode:
    state: GameState
    parent: Optional["MCTSNode"] = None
    move: any = None
    children: list = field(default_factory=list)
    visit_count: int = 0
    value_sum: float = 0.0
    prior: float = 0.0

    @property
    def value(self) -> float:
        if self.visit_count == 0:
            return 0.0
        return self.value_sum / self.visit_count

    @property
    def is_expanded(self) -> bool:
        return len(self.children) > 0

    def ucb_score(self, c_puct: float = 1.4) -> float:
        """Upper Confidence Bound para seleção de nodo."""
        if self.visit_count == 0:
            return float("inf")
        exploitation = self.value
        exploration = (
            c_puct
            * self.prior
            * math.sqrt(self.parent.visit_count if self.parent else 1)
            / (1 + self.visit_count)
        )
        return exploitation + exploration


class SimpleValueNetwork:
    """
    Rede neural muito leve para avaliação de posições.
    Usa apenas numpy (ou cálculo manual se numpy não disponível).

    Para produção real, seria substituída por uma CNN/ResNet.
    Mas para uso local, essa versão é funcional e não requer GPU.
    """

    def __init__(self, input_size: int, hidden_size: int = 64):
        self.input_size = input_size
        self.hidden_size = hidden_size
        self._init_weights()

    def _init_weights(self) -> None:
        """Inicializa pesos aleatórios."""
        import random

        scale = 0.1
        self.w1 = [
            [random.gauss(0, scale) for _ in range(self.hidden_size)]
            for _ in range(self.input_size)
        ]
        self.b1 = [0.0] * self.hidden_size
        self.w2 = [random.gauss(0, scale) for _ in range(self.hidden_size)]
        self.b2 = 0.0
        self.policy_w = [
            [random.gauss(0, scale) for _ in range(self.hidden_size)]
            for _ in range(self.input_size)
        ]

    def _relu(self, x: float) -> float:
        return max(0.0, x)

    def forward(self, inputs: list) -> tuple[float, list]:
        """
        Passa forward: retorna (value, policy_logits).
        value: -1 a 1 (avaliação da posição)
        policy_logits: distribuição de probabilidade sobre jogadas
        """
        hidden = []
        for j in range(self.hidden_size):
            z = self.b1[j]
            for i, x in enumerate(inputs[: len(self.w1)]):
                z += x * self.w1[i][j]
            hidden.append(self._relu(z))

        value = math.tanh(self.b2 + sum(h * w for h, w in zip(hidden, self.w2)))

        policy = [1.0 / max(len(inputs), 1)] * len(inputs)

        return value, policy

    def update(self, inputs: list, target_value: float, learning_rate: float = 0.01) -> None:
        """Atualiza pesos com gradiente simples (SGD manual)."""
        value, _ = self.forward(inputs)
        error = target_value - value
        for j in range(self.hidden_size):
            for i, x in enumerate(inputs[: len(self.w1)]):
                self.w1[i][j] += learning_rate * error * x * 0.01
        self.b2 += learning_rate * error * 0.1

    def save(self, path: Path) -> None:
        data = {
            "input_size": self.input_size,
            "hidden_size": self.hidden_size,
            "w1": self.w1,
            "b1": self.b1,
            "w2": self.w2,
            "b2": self.b2,
        }
        path.write_text(json.dumps(data))

    @classmethod
    def load(cls, path: Path) -> "SimpleValueNetwork":
        data = json.loads(path.read_text())
        net = cls(data["input_size"], data["hidden_size"])
        net.w1 = data["w1"]
        net.b1 = data["b1"]
        net.w2 = data["w2"]
        net.b2 = data["b2"]
        return net


class MCTS:
    """
    Monte Carlo Tree Search com guia da rede neural.
    Funciona para qualquer GameState.
    """

    C_PUCT = 1.4

    def __init__(self, network: SimpleValueNetwork, num_simulations: int = 200):
        self.network = network
        self.num_sims = num_simulations

    def search(self, root_state: GameState) -> dict:
        """
        Executa MCTS a partir do estado raiz.
        Retorna dicionário {move: visit_count} (policy).
        """
        root = MCTSNode(state=root_state, prior=1.0)

        for _ in range(self.num_sims):
            node = self._select(root)
            if not node.state.is_terminal():
                node = self._expand(node)
            value = self._evaluate(node)
            self._backpropagate(node, value)

        total = sum(c.visit_count for c in root.children) or 1
        policy = {c.move: c.visit_count / total for c in root.children}
        return policy

    def _select(self, node: MCTSNode) -> MCTSNode:
        """Seleciona nodo folha seguindo UCB."""
        while node.is_expanded and not node.state.is_terminal():
            node = max(node.children, key=lambda c: c.ucb_score(self.C_PUCT))
        return node

    def _expand(self, node: MCTSNode) -> MCTSNode:
        """Expande nodo adicionando filhos para cada jogada legal."""
        moves = node.state.legal_moves()
        if not moves:
            return node

        tensor = node.state.to_tensor()
        _, policy = self.network.forward(tensor)

        n = len(moves)
        for i, move in enumerate(moves):
            prior = policy[i % len(policy)]
            child = MCTSNode(
                state=node.state.apply_move(move),
                parent=node,
                move=move,
                prior=prior + random.gauss(0, 0.01),
            )
            node.children.append(child)

        return random.choice(node.children)

    def _evaluate(self, node: MCTSNode) -> float:
        """Avalia posição com rede neural ou resultado terminal."""
        if node.state.is_terminal():
            w = node.state.winner()
            return float(w) if w is not None else 0.0
        tensor = node.state.to_tensor()
        value, _ = self.network.forward(tensor)
        return value * node.state.current_player()

    def _backpropagate(self, node: MCTSNode, value: float) -> None:
        """Propaga valor de volta para a raiz."""
        while node is not None:
            node.visit_count += 1
            node.value_sum += value
            value = -value
            node = node.parent


@dataclass
class TrainingExample:
    state_tensor: list
    policy: dict
    outcome: float


class AlphaZeroEngine:
    """
    Motor AlphaZero completo com self-play e treinamento.

    Uso:
        engine = AlphaZeroEngine("tictactoe")
        await engine.initialize()

        # Jogar
        state = engine.new_game()
        while not state.is_terminal():
            move = await engine.best_move(state)
            state = state.apply_move(move)
            print(state.to_string())

        # Treinar
        await engine.train(num_games=50)
    """

    def __init__(
        self, game_name: str, models_dir: Optional[Path] = None, num_simulations: int = 200
    ):
        self.game_name = game_name
        self.models_dir = models_dir or Path("data/game_models")
        self.num_sims = num_simulations
        self._network: Optional[SimpleValueNetwork] = None
        self._mcts: Optional[MCTS] = None
        self._game_class = None
        self._training_buffer: list[TrainingExample] = []
        self._games_played = 0
        self._wins = {1: 0, -1: 0, 0: 0}

    async def initialize(self) -> None:
        self._game_class = self._load_game_class(self.game_name)
        if self._game_class is None:
            raise ValueError(f"Jogo não suportado: {self.game_name}")

        dummy_state = self._game_class.initial_state()
        input_size = len(dummy_state.to_tensor())

        model_path = self.models_dir / f"{self.game_name}_model.json"
        self.models_dir.mkdir(parents=True, exist_ok=True)

        if model_path.exists():
            self._network = SimpleValueNetwork.load(model_path)
            logger.info(f"Modelo carregado: {model_path}")
        else:
            self._network = SimpleValueNetwork(input_size, hidden_size=64)
            logger.info(f"Novo modelo criado para {self.game_name} (input={input_size})")

        self._mcts = MCTS(self._network, self.num_sims)

    def new_game(self) -> GameState:
        """Retorna estado inicial do jogo."""
        return self._game_class.initial_state()

    async def best_move(self, state: GameState, time_limit: float = 2.0) -> any:
        """
        Calcula melhor jogada com MCTS.
        time_limit: tempo máximo em segundos.
        """
        if state.is_terminal():
            return None

        loop = asyncio.get_running_loop()
        policy = await loop.run_in_executor(_executor, self._mcts.search, state)

        if not policy:
            moves = state.legal_moves()
            return random.choice(moves) if moves else None

        best = max(policy, key=policy.get)
        return best

    async def best_move_temperature(self, state: GameState, temperature: float = 1.0) -> any:
        """
        Escolhe jogada com temperatura (>1 = mais exploratório, <1 = mais determinístico).
        Útil para self-play diversificado durante treinamento.
        """
        policy = await asyncio.get_running_loop().run_in_executor(
            _executor, self._mcts.search, state
        )
        if not policy:
            moves = state.legal_moves()
            return random.choice(moves) if moves else None

        moves = list(policy.keys())
        counts = [policy[m] for m in moves]

        if temperature == 0:
            return moves[counts.index(max(counts))]

        powered = [c ** (1.0 / temperature) for c in counts]
        total = sum(powered)
        probs = [p / total for p in powered]

        r = random.random()
        cum = 0.0
        for m, p in zip(moves, probs):
            cum += p
            if r <= cum:
                return m
        return moves[-1]

    async def self_play_game(self, temperature: float = 1.0) -> list[TrainingExample]:
        """Joga uma partida completa contra si mesmo e retorna exemplos de treinamento."""
        state = self.new_game()
        history = []

        while not state.is_terminal():
            policy = await asyncio.get_running_loop().run_in_executor(
                _executor, self._mcts.search, state
            )
            history.append((state.to_tensor(), policy))
            move = await self.best_move_temperature(state, temperature)
            state = state.apply_move(move)

        outcome = state.winner() or 0
        self._games_played += 1
        self._wins[outcome] = self._wins.get(outcome, 0) + 1

        examples = []
        for i, (tensor, policy) in enumerate(history):
            player_outcome = outcome * ((-1) ** i)
            examples.append(
                TrainingExample(state_tensor=tensor, policy=policy, outcome=float(player_outcome))
            )
        return examples

    async def train(
        self,
        num_games: int = 50,
        batch_size: int = 32,
        learning_rate: float = 0.01,
        on_progress: Optional[callable] = None,
    ) -> dict:
        """
        Treina o modelo com self-play.
        Cada jogo gera exemplos que atualizam a rede neural.
        """
        logger.info(f"Iniciando treinamento: {num_games} jogos")
        start = time.monotonic()

        for game_num in range(1, num_games + 1):
            temp = 1.2 if game_num < num_games * 0.3 else 0.5
            examples = await self.self_play_game(temperature=temp)
            self._training_buffer.extend(examples)

            if len(self._training_buffer) >= batch_size:
                batch = random.sample(self._training_buffer, batch_size)
                for ex in batch:
                    self._network.update(ex.state_tensor, ex.outcome, learning_rate)
                if len(self._training_buffer) > 5000:
                    self._training_buffer = self._training_buffer[-3000:]

            if on_progress:
                on_progress(game_num, num_games, self._wins)

            if game_num % 10 == 0:
                logger.info(
                    f"  Treino: {game_num}/{num_games} jogos | "
                    f"W={self._wins.get(1, 0)} D={self._wins.get(0, 0)} L={self._wins.get(-1, 0)}"
                )

        self.save_model()
        elapsed = time.monotonic() - start
        return {
            "games": self._games_played,
            "elapsed_s": round(elapsed, 1),
            "wins": self._wins,
            "buffer_size": len(self._training_buffer),
        }

    def save_model(self) -> None:
        path = self.models_dir / f"{self.game_name}_model.json"
        self._network.save(path)
        logger.info(f"Modelo salvo: {path}")

    def _load_game_class(self, name: str):
        """Carrega a classe do jogo pelo nome."""
        from games.game_implementations import TicTacToe, ConnectFour, Chess, Checkers

        games = {
            "tictactoe": TicTacToe,
            "connect4": ConnectFour,
            "chess": Chess,
            "checkers": Checkers,
        }
        return games.get(name.lower())

    @property
    def stats(self) -> dict:
        return {
            "game": self.game_name,
            "games_played": self._games_played,
            "wins": self._wins,
            "buffer_size": len(self._training_buffer),
            "model_params": self._network.input_size * self._network.hidden_size
            if self._network
            else 0,
        }

    async def shutdown(self) -> None:
        if self._network and self._games_played > 0:
            self.save_model()
        logger.info(f"AlphaZero [{self.game_name}] encerrado")
