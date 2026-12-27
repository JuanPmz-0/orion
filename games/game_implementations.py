"""
games/game_implementations.py — Implementações dos Jogos

Jogo da Velha, Connect 4, Xadrez simplificado e Damas.
Todos implementam a interface GameState do alphazero_engine.
"""

from __future__ import annotations

from typing import Optional
from games.alphazero_engine import GameState


class TicTacToe(GameState):
    """
    Jogo da velha 3x3.
    Células: 0=vazia, 1=jogador1 (X), -1=jogador2 (O)
    Jogadas: inteiros 0-8 (posição no tabuleiro)
    """

    def __init__(self, board=None, player=1):
        self.board = board or [0] * 9
        self.player = player

    @classmethod
    def initial_state(cls) -> "TicTacToe":
        return cls()

    def legal_moves(self) -> list[int]:
        return [i for i, v in enumerate(self.board) if v == 0]

    def apply_move(self, move: int) -> "TicTacToe":
        b = self.board[:]
        b[move] = self.player
        return TicTacToe(b, -self.player)

    def is_terminal(self) -> bool:
        return self.winner() is not None or not self.legal_moves()

    def winner(self) -> Optional[int]:
        lines = [
            [0, 1, 2],
            [3, 4, 5],
            [6, 7, 8],
            [0, 3, 6],
            [1, 4, 7],
            [2, 5, 8],
            [0, 4, 8],
            [2, 4, 6],
        ]
        for line in lines:
            vals = [self.board[i] for i in line]
            if vals == [1, 1, 1]:
                return 1
            if vals == [-1, -1, -1]:
                return -1
        if not self.legal_moves():
            return 0
        return None

    def current_player(self) -> int:
        return self.player

    def to_tensor(self) -> list[float]:
        p1 = [1.0 if v == 1 else 0.0 for v in self.board]
        p2 = [1.0 if v == -1 else 0.0 for v in self.board]
        em = [1.0 if v == 0 else 0.0 for v in self.board]
        return p1 + p2 + em

    def to_string(self) -> str:
        sym = {1: "X", -1: "O", 0: "."}
        rows = []
        for r in range(3):
            rows.append(" ".join(sym[self.board[r * 3 + c]] for c in range(3)))
        return "\n".join(rows)

    def move_to_str(self, move: int) -> str:
        r, c = move // 3, move % 3
        return f"{r},{c}"

    def str_to_move(self, s: str) -> int:
        r, c = map(int, s.split(","))
        return r * 3 + c


class ConnectFour(GameState):
    """
    Connect Four 6x7.
    Jogadas: coluna 0-6.
    """

    ROWS = 6
    COLS = 7

    def __init__(self, board=None, player=1):
        self.board = board or [[0] * self.COLS for _ in range(self.ROWS)]
        self.player = player

    @classmethod
    def initial_state(cls) -> "ConnectFour":
        return cls()

    def legal_moves(self) -> list[int]:
        return [c for c in range(self.COLS) if self.board[0][c] == 0]

    def apply_move(self, col: int) -> "ConnectFour":
        b = [row[:] for row in self.board]
        for r in range(self.ROWS - 1, -1, -1):
            if b[r][col] == 0:
                b[r][col] = self.player
                break
        return ConnectFour(b, -self.player)

    def is_terminal(self) -> bool:
        return self.winner() is not None or not self.legal_moves()

    def winner(self) -> Optional[int]:
        b = self.board
        for r in range(self.ROWS):
            for c in range(self.COLS):
                v = b[r][c]
                if v == 0:
                    continue
                if c + 3 < self.COLS and all(b[r][c + i] == v for i in range(4)):
                    return v
                if r + 3 < self.ROWS and all(b[r + i][c] == v for i in range(4)):
                    return v
                if (
                    r + 3 < self.ROWS
                    and c + 3 < self.COLS
                    and all(b[r + i][c + i] == v for i in range(4))
                ):
                    return v
                if r + 3 < self.ROWS and c - 3 >= 0 and all(b[r + i][c - i] == v for i in range(4)):
                    return v
        if not self.legal_moves():
            return 0
        return None

    def current_player(self) -> int:
        return self.player

    def to_tensor(self) -> list[float]:
        flat = [v for row in self.board for v in row]
        p1 = [1.0 if v == 1 else 0.0 for v in flat]
        p2 = [1.0 if v == -1 else 0.0 for v in flat]
        return p1 + p2

    def to_string(self) -> str:
        sym = {1: "X", -1: "O", 0: "."}
        rows = []
        for r in self.board:
            rows.append(" ".join(sym[v] for v in r))
        rows.append(" ".join(str(c) for c in range(self.COLS)))
        return "\n".join(rows)

    def move_to_str(self, move: int) -> str:
        return str(move)

    def str_to_move(self, s: str) -> int:
        return int(s)


class Checkers(GameState):
    """
    Damas 8x8 simplificada.
    1=peça jogador1, -1=peça jogador2, 2=dama1, -2=dama2, 0=vazia.
    Jogadas: (origem, destino) como tuplas (row, col).
    """

    def __init__(self, board=None, player=1):
        if board is None:
            board = self._initial_board()
        self.board = board
        self.player = player

    @classmethod
    def initial_state(cls) -> "Checkers":
        return cls()

    def _initial_board(self):
        b = [[0] * 8 for _ in range(8)]
        for r in range(3):
            for c in range(8):
                if (r + c) % 2 == 1:
                    b[r][c] = -1
        for r in range(5, 8):
            for c in range(8):
                if (r + c) % 2 == 1:
                    b[r][c] = 1
        return b

    def legal_moves(self) -> list:
        captures = self._get_captures()
        if captures:
            return captures
        return self._get_simple_moves()

    def _get_simple_moves(self) -> list:
        moves = []
        dirs = [(-1, -1), (-1, 1)] if self.player == 1 else [(1, -1), (1, 1)]
        for r in range(8):
            for c in range(8):
                p = self.board[r][c]
                if (p == self.player) or (abs(p) == 2 and p * self.player > 0):
                    piece_dirs = dirs + [(1, -1), (1, 1)] if abs(p) == 2 else dirs
                    for dr, dc in piece_dirs:
                        nr, nc = r + dr, c + dc
                        if 0 <= nr < 8 and 0 <= nc < 8 and self.board[nr][nc] == 0:
                            moves.append(((r, c), (nr, nc)))
        return moves

    def _get_captures(self) -> list:
        captures = []
        dirs = [(-1, -1), (-1, 1), (1, -1), (1, 1)]
        for r in range(8):
            for c in range(8):
                p = self.board[r][c]
                if (p == self.player) or (abs(p) == 2 and p * self.player > 0):
                    for dr, dc in dirs:
                        mr, mc = r + dr, c + dc
                        lr, lc = r + 2 * dr, c + 2 * dc
                        if (
                            0 <= lr < 8
                            and 0 <= lc < 8
                            and self.board[lr][lc] == 0
                            and self.board[mr][mc] != 0
                            and self.board[mr][mc] * self.player < 0
                        ):
                            captures.append(((r, c), (lr, lc)))
        return captures

    def apply_move(self, move) -> "Checkers":
        (r1, c1), (r2, c2) = move
        b = [row[:] for row in self.board]
        b[r2][c2] = b[r1][c1]
        b[r1][c1] = 0
        if abs(r2 - r1) == 2:
            b[(r1 + r2) // 2][(c1 + c2) // 2] = 0
        if b[r2][c2] == 1 and r2 == 0:
            b[r2][c2] = 2
        if b[r2][c2] == -1 and r2 == 7:
            b[r2][c2] = -2
        return Checkers(b, -self.player)

    def is_terminal(self) -> bool:
        return self.winner() is not None

    def winner(self) -> Optional[int]:
        p1 = any(self.board[r][c] in (1, 2) for r in range(8) for c in range(8))
        p2 = any(self.board[r][c] in (-1, -2) for r in range(8) for c in range(8))
        if not p1:
            return -1
        if not p2:
            return 1
        if not self.legal_moves():
            return -self.player
        return None

    def current_player(self) -> int:
        return self.player

    def to_tensor(self) -> list[float]:
        flat = [v / 2.0 for row in self.board for v in row]
        return flat

    def to_string(self) -> str:
        sym = {0: ".", 1: "o", -1: "x", 2: "O", -2: "X"}
        rows = []
        for r in range(8):
            rows.append(" ".join(sym.get(self.board[r][c], ".") for c in range(8)))
        return "\n".join(rows)

    def move_to_str(self, move) -> str:
        (r1, c1), (r2, c2) = move
        return f"{r1},{c1}-{r2},{c2}"

    def str_to_move(self, s: str):
        parts = s.split("-")
        r1, c1 = map(int, parts[0].split(","))
        r2, c2 = map(int, parts[1].split(","))
        return ((r1, c1), (r2, c2))


class Chess(GameState):
    """
    Xadrez simplificado 8x8.
    Peças: P=peão, R=torre, N=cavalo, B=bispo, Q=rainha, K=rei.
    Maiúscula=branca(1), minúscula=preta(-1), ponto=vazia.
    Jogadas: notação algébrica simplificada "e2e4".
    """

    PIECES = {
        "P": 1,
        "R": 5,
        "N": 3,
        "B": 3,
        "Q": 9,
        "K": 100,
        "p": -1,
        "r": -5,
        "n": -3,
        "b": -3,
        "q": -9,
        "k": -100,
    }

    def __init__(self, board=None, player=1, move_count=0):
        if board is None:
            board = self._initial_board()
        self.board = board
        self.player = player
        self.move_count = move_count

    @classmethod
    def initial_state(cls) -> "Chess":
        return cls()

    def _initial_board(self):
        b = [["."] * 8 for _ in range(8)]
        back_row = ["R", "N", "B", "Q", "K", "B", "N", "R"]
        for c, p in enumerate(back_row):
            b[7][c] = p
            b[0][c] = p.lower()
        for c in range(8):
            b[6][c] = "P"
            b[1][c] = "p"
        return b

    def legal_moves(self) -> list[str]:
        moves = []
        for r in range(8):
            for c in range(8):
                p = self.board[r][c]
                if p == ".":
                    continue
                val = self.PIECES.get(p, 0)
                if (val > 0) != (self.player == 1):
                    continue
                moves.extend(self._piece_moves(r, c, p))
        return moves[:50]

    def _piece_moves(self, r, c, piece) -> list[str]:
        moves = []
        p = piece.upper()
        sign = 1 if piece.isupper() else -1

        def add(nr, nc):
            if 0 <= nr < 8 and 0 <= nc < 8:
                target = self.board[nr][nc]
                if target == ".":
                    moves.append(f"{chr(c + 97)}{8 - r}{chr(nc + 97)}{8 - nr}")
                elif (self.PIECES.get(target, 0) > 0) != (sign > 0):
                    moves.append(f"{chr(c + 97)}{8 - r}{chr(nc + 97)}{8 - nr}")
                    return False
                else:
                    return False
            return True

        if p == "P":
            fwd = -sign
            if 0 <= r + fwd < 8 and self.board[r + fwd][c] == ".":
                moves.append(f"{chr(c + 97)}{8 - r}{chr(c + 97)}{8 - r - fwd}")
                start = 6 if sign == 1 else 1
                if r == start and self.board[r + 2 * fwd][c] == ".":
                    moves.append(f"{chr(c + 97)}{8 - r}{chr(c + 97)}{8 - r - 2 * fwd}")
            for dc in [-1, 1]:
                if 0 <= r + fwd < 8 and 0 <= c + dc < 8:
                    t = self.board[r + fwd][c + dc]
                    if t != "." and (self.PIECES.get(t, 0) > 0) != (sign > 0):
                        moves.append(f"{chr(c + 97)}{8 - r}{chr(c + dc + 97)}{8 - r - fwd}")

        elif p == "R":
            for dr, dc in [(0, 1), (0, -1), (1, 0), (-1, 0)]:
                nr, nc = r + dr, c + dc
                while add(nr, nc) and 0 <= nr < 8 and 0 <= nc < 8 and self.board[nr][nc] == ".":
                    nr, nc = nr + dr, nc + dc

        elif p == "N":
            for dr, dc in [(-2, -1), (-2, 1), (2, -1), (2, 1), (-1, -2), (-1, 2), (1, -2), (1, 2)]:
                add(r + dr, c + dc)

        elif p == "B":
            for dr, dc in [(-1, -1), (-1, 1), (1, -1), (1, 1)]:
                nr, nc = r + dr, c + dc
                while add(nr, nc) and 0 <= nr < 8 and 0 <= nc < 8 and self.board[nr][nc] == ".":
                    nr, nc = nr + dr, nc + dc

        elif p == "Q":
            for dr, dc in [(0, 1), (0, -1), (1, 0), (-1, 0), (-1, -1), (-1, 1), (1, -1), (1, 1)]:
                nr, nc = r + dr, c + dc
                while add(nr, nc) and 0 <= nr < 8 and 0 <= nc < 8 and self.board[nr][nc] == ".":
                    nr, nc = nr + dr, nc + dc

        elif p == "K":
            for dr, dc in [(0, 1), (0, -1), (1, 0), (-1, 0), (-1, -1), (-1, 1), (1, -1), (1, 1)]:
                add(r + dr, c + dc)

        return moves

    def apply_move(self, move: str) -> "Chess":
        fc, fr, tc, tr = move[0], move[1], move[2], move[3]
        fc_i = ord(fc) - 97
        fr_i = 8 - int(fr)
        tc_i = ord(tc) - 97
        tr_i = 8 - int(tr)
        b = [row[:] for row in self.board]
        b[tr_i][tc_i] = b[fr_i][fc_i]
        b[fr_i][fc_i] = "."
        if b[tr_i][tc_i] == "P" and tr_i == 0:
            b[tr_i][tc_i] = "Q"
        if b[tr_i][tc_i] == "p" and tr_i == 7:
            b[tr_i][tc_i] = "q"
        return Chess(b, -self.player, self.move_count + 1)

    def is_terminal(self) -> bool:
        return self.winner() is not None or self.move_count > 200

    def winner(self) -> Optional[int]:
        has_wk = any(self.board[r][c] == "K" for r in range(8) for c in range(8))
        has_bk = any(self.board[r][c] == "k" for r in range(8) for c in range(8))
        if not has_wk:
            return -1
        if not has_bk:
            return 1
        if self.move_count > 200:
            return 0
        return None

    def current_player(self) -> int:
        return self.player

    def to_tensor(self) -> list[float]:
        tensor = []
        for r in range(8):
            for c in range(8):
                p = self.board[r][c]
                tensor.append(self.PIECES.get(p, 0) / 9.0)
        return tensor

    def to_string(self) -> str:
        rows = []
        for r, row in enumerate(self.board):
            rows.append(f"{8 - r} {' '.join(row)}")
        rows.append("  a b c d e f g h")
        return "\n".join(rows)

    def move_to_str(self, move: str) -> str:
        return move

    def str_to_move(self, s: str) -> str:
        return s.lower().strip()
