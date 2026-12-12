from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from strife.games.tictactoe.game import TicTacToe


# Row-major bits. There are just 512 possible sets of marks for one player.
_LINES = (
    0b000000111,
    0b000111000,
    0b111000000,
    0b001001001,
    0b010010010,
    0b100100100,
    0b100010001,
    0b001010100,
)
_WON = tuple(any(bits & line == line for line in _LINES) for bits in range(512))


def choose_move(game: TicTacToe, difficulty: str, seat: int) -> tuple[int, int]:
    if difficulty == "easy":
        return game.bot_rng.choice(_open_squares(game.board, game))
    if difficulty != "medium":
        return _minimax_move(game, seat)

    move = _find_win(game, seat) or _find_win(game, 1 - seat)
    if move:
        return move
    if game.board[4] is None:
        return (1, 1)
    empties = _open_squares(game.board, game)
    corners = [(c, r) for c, r in empties if c in {0, 2} and r in {0, 2}]
    return game.bot_rng.choice(corners or empties)


def _open_squares(board: list[int | None], game: TicTacToe) -> list[tuple[int, int]]:
    return [
        (c, r) for r in range(3) for c in range(3) if board[game._idx(c, r)] is None
    ]


def _find_win(game: TicTacToe, seat: int) -> tuple[int, int] | None:
    board = list(game.board)
    marks = sum(1 << i for i, cell in enumerate(board) if cell == seat)
    for i, cell in enumerate(board):
        if cell is None and _WON[marks | (1 << i)]:
            return (i % 3, i // 3)
    return None


def _minimax_move(game: TicTacToe, seat: int) -> tuple[int, int]:
    # Trial marks stay on this list. A forfeit can render game.board
    # while the worker is still searching.
    board = list(game.board)
    game._search_board = board
    try:
        best_score = -2
        best_moves: list[tuple[int, int]] = []
        for col, row in _open_squares(board, game):
            idx = game._idx(col, row)
            board[idx] = seat
            score = _minimax(game, 1 - seat, seat, False)
            board[idx] = None
            if score > best_score:
                best_score = score
                best_moves = [(col, row)]
            elif score == best_score:
                best_moves.append((col, row))
        return game.bot_rng.choice(best_moves)
    finally:
        game._search_board = None


def _minimax(game: TicTacToe, seat: int, bot: int, maximizing: bool) -> int:
    scratch = getattr(game, "_search_board", None)
    board = scratch if scratch is not None else list(game.board)
    return _minimax_on(game, board, seat, bot, maximizing)


def _minimax_on(
    game: TicTacToe,
    board: list[int | None],
    seat: int,
    bot: int,
    maximizing: bool,
) -> int:
    mine = other = 0
    for i, cell in enumerate(board):
        if cell == bot:
            mine |= 1 << i
        elif cell is not None:
            other |= 1 << i
    return _solve(mine, other, seat == bot, maximizing)


# One base-3 digit per square: empty, mine, theirs. A byte per board and
# turn/optimization pair costs 78,732 bytes, with no tuple keys or eviction.
# Zero means unknown; exact scores -1..1 are stored as 1..3. Workers may
# compute the same position concurrently, but only publish complete answers.
_TERNARY = tuple(sum(3**i for i in range(9) if bits & (1 << i)) for bits in range(512))
_SCORES = tuple(bytearray(3**9) for _ in range(4))


def _solve(mine: int, other: int, bot_turn: bool, maximizing: bool) -> int:
    if _WON[mine]:
        return 1
    if _WON[other]:
        return -1
    empty = 0x1FF ^ (mine | other)
    if not empty:
        return 0
    scores = _SCORES[2 * bot_turn + maximizing]
    key = _TERNARY[mine] + 2 * _TERNARY[other]
    if cached := scores[key]:
        return cached - 2
    target = 1 if maximizing else -1
    best = -target
    while empty:
        bit = empty & -empty
        empty ^= bit
        if bot_turn:
            score = _solve(mine | bit, other, False, not maximizing)
        else:
            score = _solve(mine, other | bit, True, not maximizing)
        if score == target:
            best = target
            break
        if score == 0:
            best = 0
    scores[key] = best + 2
    return best
