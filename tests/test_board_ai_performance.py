"""Behavioral guards for search optimizations. No timing thresholds or DB fixtures."""

from __future__ import annotations

import random
from functools import cache

import pytest

from strife.games.connectfour import bot as four
from strife.games.connectfour.game import ConnectFour
from strife.games.tictactoe import bot as three
from strife.games.tictactoe.game import TicTacToe


class RecordingRandom(random.Random):
    def __init__(self):
        super().__init__(73)
        self.calls = []

    def choice(self, seq):
        self.calls.append(list(seq))
        return super().choice(seq)


# Deliberately use ordinary cells and full-width minimax, not the bot's masks,
# move ordering, incremental evaluation, or alpha-beta bounds.
_WINDOWS = [
    (start, start + step, start + 2 * step, start + 3 * step)
    for step, rows, cols in (
        (1, range(6), range(4)),
        (7, range(3), range(7)),
        (8, range(3), range(4)),
        (6, range(3), range(3, 7)),
    )
    for r in rows
    for c in cols
    for start in [7 * r + c]
]


def _four_value(board, bot, depth, turn, *, heuristic_only=False):
    score = 3 * board[3::7].count(bot)
    for a, b, c, d in _WINDOWS:
        cells = (board[a], board[b], board[c], board[d])
        own = cells.count(bot)
        opp = cells.count(1 - bot)
        if not heuristic_only:
            if own == 4:
                return 100000 + depth
            if opp == 4:
                return -100000 - depth
        if not opp:
            score += (0, 0, 10, 50, 1000)[own]
        if not own:
            score += (0, 0, -10, -80, 0)[opp]
    if heuristic_only:
        return score
    if None not in board[:7]:
        return 0
    if depth == 0:
        return score
    values = []
    for col in range(7):
        if board[col] is None:
            idx = next(i for i in range(35 + col, -1, -7) if board[i] is None)
            board[idx] = turn
            values.append(_four_value(board, bot, depth - 1, 1 - turn))
            board[idx] = None
    return (max if bot == turn else min)(values)


def _four_game(history, first=0):
    game = ConnectFour([], {}, random.Random(42))
    game.current = first
    for col in map(int, history):
        row = game.get_next_open_row(col)
        assert row is not None
        game.board[row * 7 + col] = game.current
        assert game._winning_line(game.current) is None
        game.current = 1 - game.current
    return game


@pytest.mark.parametrize(
    "history",
    [
        "",
        "3",
        "333333",
        "061625",
        "06162",
        "3224",
        "5024446046640",
        "25640501214450251541",
        "50244460466404562625005355620311131122",
    ],
)
@pytest.mark.parametrize("first", [0, 1])
def test_four_exact_depth_four_scores_and_stable_ties(history, first):
    game = _four_game(history, first)
    seat = game.current
    live = game.board
    before = list(live)
    rng = game.bot_rng.getstate()
    scores = {}
    for col in game.get_valid_moves():
        board = list(live)
        board[game.get_next_open_row(col) * 7 + col] = seat
        expected = _four_value(board, seat, 3, 1 - seat)
        assert (
            four._alphabeta(game, board, 3, -9999999, 9999999, False, 1 - seat, seat)
            == expected
        )
        scores[col] = expected
    ordered = sorted(scores, key=lambda c: abs(c - 3))
    assert four.choose_move(game, "hard", seat) == max(ordered, key=scores.get)
    assert game.bot_rng.getstate() == rng
    assert game.board is live and live == before


def test_four_window_weights_and_full_board_draw():
    rng = random.Random(29)
    for _ in range(200):
        board = rng.choices([None, 0, 1], k=42)
        for seat in (0, 1):
            assert four._evaluate_board(board, seat) == _four_value(
                board, seat, 0, seat, heuristic_only=True
            )
    game = _four_game("")
    game.board = [int(c) for c in "00110011100110" * 3]
    assert all(game._winning_line(s) is None for s in (0, 1))
    assert four._alphabeta(game, game.board, 0, -9999999, 9999999, True, 0, 0) == 0
    assert four.choose_move(game, "hard", 0) == 3


_LINES = ("012", "345", "678", "036", "147", "258", "048", "246")


def test_three_all_reachable_ties_and_seeded_choice():
    # Recursing over all replies also visits losing branches and stops at wins.
    @cache
    def solve(board, seat):
        if any(all(board[int(i)] == 1 - seat for i in line) for line in _LINES):
            return -1
        scores = {}
        for i, mark in enumerate(board):
            if mark is None:
                child = board[:i] + (seat,) + board[i + 1 :]
                scores[i] = -solve(child, 1 - seat)
        if not scores:
            return 0
        best = max(scores.values())
        moves = [(i % 3, i // 3) for i, value in scores.items() if value == best]
        positions[board, seat] = moves
        return best

    positions = {}
    for opening in (0, 1):
        solve((None,) * 9, opening)
    assert len(positions) == 2 * 4520
    game = TicTacToe([], {}, random.Random(22))
    game.bot_rng = RecordingRandom()
    reference = random.Random(73)
    for (board, seat), moves in positions.items():
        game.board = list(board)
        game.current = seat
        game.bot_rng.calls.clear()
        assert three.choose_move(game, "hard", seat) == reference.choice(moves)
        assert game.bot_rng.calls == [moves]
        assert tuple(game.board) == board and game._search_board is None
    assert game.bot_rng.getstate() == reference.getstate()


def test_three_private_search_cleanup_on_failure(monkeypatch):
    game = TicTacToe([], {}, random.Random(42))
    game.board[4] = 1
    before = list(game.board)

    def interrupt(game, seat, bot, maximizing):
        assert game.board == before
        assert game._search_board[0] == 0
        raise RuntimeError("interrupted")

    monkeypatch.setattr(three, "_minimax", interrupt)
    with pytest.raises(RuntimeError, match="interrupted"):
        three.choose_move(game, "hard", 0)
    assert game._search_board is None and game.board == before


def test_easy_and_medium_choice_order_and_rng_consumption():
    game = _four_game("333333")
    game.bot_rng = RecordingRandom()
    legal = [0, 1, 2, 4, 5, 6]
    for level in ("easy", "medium"):
        assert four.choose_move(game, level, 0) in legal
    assert game.bot_rng.calls == [legal, legal]
    game = _four_game("162635")
    game.bot_rng = RecordingRandom()
    assert four.choose_move(game, "medium", 0) == 0  # wins on either side
    assert four.choose_move(game, "medium", 1) == 0  # first block
    assert game.bot_rng.calls == []

    ttt = TicTacToe([], {}, random.Random(1))
    ttt.bot_rng = RecordingRandom()
    ttt.board[4] = 1
    three.choose_move(ttt, "easy", 0)
    three.choose_move(ttt, "medium", 0)
    assert ttt.bot_rng.calls == [
        [(i % 3, i // 3) for i in range(9) if i != 4],
        [(0, 0), (2, 0), (0, 2), (2, 2)],
    ]
    ttt.board[:6] = [0, 0, None, 1, 1, None]
    assert three.choose_move(ttt, "medium", 0) == (2, 0)
    assert three.choose_move(ttt, "medium", 1) == (2, 1)
    assert len(ttt.bot_rng.calls) == 2
