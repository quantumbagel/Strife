from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from strife.games.connectfour.game import ConnectFour


_ORDER = (3, 2, 4, 1, 5, 0, 6)
_DEPTH = 4


def _window_masks() -> tuple[int, ...]:
    # Each of the 69 four-cell windows gets one bit. A drop updates all
    # windows through that square at once, including both diagonal directions.
    masks = [0] * 42
    bit = 1
    for dr, dc in ((0, 1), (1, 0), (1, 1), (-1, 1)):
        for r in range(6):
            for c in range(7):
                if 0 <= r + 3 * dr < 6 and c + 3 * dc < 7:
                    for i in range(4):
                        masks[(r + i * dr) * 7 + c + i * dc] |= bit
                    bit <<= 1
    return tuple(masks)


_WINDOWS = _window_masks()
# Sets of windows with at least one, two, three and four discs of one color.
_Coverage = tuple[int, int, int, int]
_EMPTY = (0, 0, 0, 0)


def _drop(coverage: _Coverage, idx: int) -> _Coverage:
    one, two, three, four = coverage
    mask = _WINDOWS[idx]
    return one | mask, two | (one & mask), three | (two & mask), four | (three & mask)


def _coverage(board: list[int | None], seat: int) -> tuple[_Coverage, _Coverage]:
    mine = other = _EMPTY
    for idx, cell in enumerate(board):
        if cell == seat:
            mine = _drop(mine, idx)
        elif cell is not None:
            other = _drop(other, idx)
    return mine, other


def choose_move(game: ConnectFour, difficulty: str, seat: int) -> int:
    valid_moves = game.get_valid_moves()
    if difficulty == "easy":
        return game.bot_rng.choice(valid_moves)

    # A forfeit can render game.board while the worker is still searching.
    board = list(game.board)
    if difficulty == "medium":
        return _medium_move(game, board, seat, valid_moves)
    return _find_best_move_minimax(game, board, seat, valid_moves)


def _medium_move(
    game: ConnectFour,
    board: list[int | None],
    seat: int,
    valid_moves: list[int],
) -> int:
    # Prefer a win over a block, in the original left-to-right order.
    for coverage in _coverage(board, seat):
        for col in valid_moves:
            row = game.get_next_open_row(col, board)
            if row is not None and _drop(coverage, row * 7 + col)[3]:
                return col
    if 3 in valid_moves:
        return 3
    return game.bot_rng.choice(valid_moves)


def _find_best_move_minimax(
    game: ConnectFour,
    board: list[int | None],
    seat: int,
    valid_moves: list[int],
) -> int:
    best_score = -9999999.0
    best_col = valid_moves[0] if valid_moves else 3
    for col in sorted(valid_moves, key=lambda c: abs(c - 3)):
        row = game.get_next_open_row(col, board)
        if row is None:
            continue
        idx = row * 7 + col
        board[idx] = seat
        # A later move must strictly beat the first best move. A fail-low
        # bound at the incumbent score is therefore enough to reject it.
        score = _alphabeta(
            game, board, _DEPTH - 1, best_score, 9999999, False, 1 - seat, seat
        )
        board[idx] = None
        if score > best_score:
            best_score = score
            best_col = col
            if score == 100000 + _DEPTH - 1:  # Highest possible: immediate win.
                break
    return best_col


def _alphabeta(
    game: ConnectFour,
    board: list[int | None],
    depth: int,
    alpha: float,
    beta: float,
    maximizing: bool,
    current_seat: int,
    bot_seat: int,
) -> float:
    mine, other = _coverage(board, bot_seat)
    # Stacks of empty indices, bottom square last. Preserve the game's rule
    # that a column is legal only when its top square is open.
    columns = [
        [idx for idx in range(col, 42, 7) if board[idx] is None]
        for col in _ORDER
        if board[col] is None
    ]
    center = board[3::7].count(bot_seat)
    return _search(columns, depth, alpha, beta, maximizing, center, mine, other)


def _search(
    columns: list[list[int]],
    depth: int,
    alpha: float,
    beta: float,
    maximizing: bool,
    center: int,
    mine: _Coverage,
    other: _Coverage,
) -> float:
    if mine[3]:
        return 100000.0 + depth
    if other[3]:
        return -100000.0 - depth
    if not any(columns):
        return 0.0
    if depth == 0:
        return _score(mine, other, center)

    best = -9999999.0 if maximizing else 9999999.0
    for column in columns:
        if not column:
            continue
        idx = column.pop()
        if maximizing:
            score = _search(
                columns,
                depth - 1,
                alpha,
                beta,
                False,
                center + (idx % 7 == 3),
                _drop(mine, idx),
                other,
            )
            best = max(best, score)
            alpha = max(alpha, best)
        else:
            score = _search(
                columns, depth - 1, alpha, beta, True, center, mine, _drop(other, idx)
            )
            best = min(best, score)
            beta = min(beta, best)
        column.append(idx)
        if beta <= alpha:
            break
    return best


def _score(mine: _Coverage, other: _Coverage, center: int) -> float:
    # XOR adjacent thresholds to count exactly two or three discs. Discard
    # blocked windows; an opposing four is terminal, not a heuristic penalty.
    return (
        3.0 * center
        + 10 * ((mine[1] ^ mine[2]) & ~other[0]).bit_count()
        + 50 * ((mine[2] ^ mine[3]) & ~other[0]).bit_count()
        + 1000 * mine[3].bit_count()
        - 10 * ((other[1] ^ other[2]) & ~mine[0]).bit_count()
        - 80 * ((other[2] ^ other[3]) & ~mine[0]).bit_count()
    )


def _evaluate_board(board: list[int | None], bot_seat: int) -> float:
    mine, other = _coverage(board, bot_seat)
    return _score(mine, other, board[3::7].count(bot_seat))
