from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from strife.games.tictactoe.game import TicTacToe


def choose_move(game: TicTacToe, difficulty: str, seat: int) -> tuple[int, int]:
    empties = _open_squares(game.board, game)
    if difficulty == "easy":
        return game.bot_rng.choice(empties)
    if difficulty == "medium":
        move = _find_win(game, seat) or _find_win(game, 1 - seat)
        if move:
            return move
        if game.board[4] is None:
            return (1, 1)
        corners = [(c, r) for c, r in empties if c in {0, 2} and r in {0, 2}]
        if corners:
            return game.bot_rng.choice(corners)
        return game.bot_rng.choice(empties)
    return _minimax_move(game, seat)


def _open_squares(board: list[int | None], game: TicTacToe) -> list[tuple[int, int]]:
    return [
        (c, r)
        for r in range(3)
        for c in range(3)
        if board[game._idx(c, r)] is None
    ]


def _find_win(game: TicTacToe, seat: int) -> tuple[int, int] | None:
    board = list(game.board)
    for col, row in _open_squares(board, game):
        idx = game._idx(col, row)
        board[idx] = seat
        won = game._winning_line(seat, board) is not None
        board[idx] = None
        if won:
            return (col, row)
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
    if game._winning_line(bot, board) is not None:
        return 1
    if game._winning_line(1 - bot, board) is not None:
        return -1
    if all(cell is not None for cell in board):
        return 0
    scores = []
    for col, row in _open_squares(board, game):
        idx = game._idx(col, row)
        board[idx] = seat
        scores.append(_minimax_on(game, board, 1 - seat, bot, not maximizing))
        board[idx] = None
    return max(scores) if maximizing else min(scores)
