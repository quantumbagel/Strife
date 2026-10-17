"""Adversarial logic tests for tic-tac-toe and TurnBasedGame. No Discord."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.log import LogEntryKind
from strife.engine.players import Player, Result
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.tictactoe.bot import _minimax, choose_move
from strife.games.tictactoe.game import TicTacToe
from strife.presentation.components import Button, TextDisplay
from strife.presentation.emoji import EmojiResolver

ROOT = Path(__file__).resolve().parents[2]
EMOJI = EmojiResolver(load_emoji_config(ROOT / "config" / "emoji.yaml"), game_key="tictactoe")

LINES = (
    (0, 1, 2),
    (3, 4, 5),
    (6, 7, 8),
    (0, 3, 6),
    (1, 4, 7),
    (2, 5, 8),
    (0, 4, 8),
    (2, 4, 6),
)

# (name, moves as (col, row) for X then O, winner seat or None for draw)
X_WINS = (
    ("row0", ((0, 0), (0, 1), (1, 0), (1, 1), (2, 0))),
    ("row1", ((0, 1), (0, 0), (1, 1), (1, 0), (2, 1))),
    ("row2", ((0, 2), (0, 0), (1, 2), (1, 0), (2, 2))),
    ("col0", ((0, 0), (1, 0), (0, 1), (1, 1), (0, 2))),
    ("col1", ((1, 0), (0, 0), (1, 1), (0, 1), (1, 2))),
    ("col2", ((2, 0), (0, 0), (2, 1), (0, 1), (2, 2))),
    ("diag", ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))),
    ("antidiag", ((2, 0), (0, 0), (1, 1), (0, 1), (0, 2))),
)

# O wins on move 6. X dumps marks off the line.
O_WINS = (
    ("o_row0", ((0, 1), (0, 0), (1, 1), (1, 0), (2, 2), (2, 0))),
    ("o_row1", ((0, 0), (0, 1), (1, 0), (1, 1), (2, 2), (2, 1))),
    ("o_row2", ((0, 0), (0, 2), (1, 0), (1, 2), (0, 1), (2, 2))),
    ("o_col0", ((1, 0), (0, 0), (1, 1), (0, 1), (2, 2), (0, 2))),
    ("o_col1", ((0, 0), (1, 0), (0, 1), (1, 1), (2, 2), (1, 2))),
    ("o_col2", ((0, 0), (2, 0), (0, 1), (2, 1), (1, 1), (2, 2))),
    ("o_diag", ((1, 0), (0, 0), (0, 1), (1, 1), (0, 2), (2, 2))),
    ("o_antidiag", ((0, 0), (2, 0), (0, 1), (1, 1), (1, 0), (0, 2))),
)

DRAW = (
    (0, 0),
    (1, 0),
    (2, 0),
    (1, 1),
    (0, 1),
    (0, 2),
    (1, 2),
    (2, 2),
    (2, 1),
)


def _players() -> list[Player]:
    return [
        Player(seat=0, user_id=101, display_name="Alice"),
        Player(seat=1, user_id=202, display_name="Bob"),
    ]


def _game(
    *,
    seed: int = 1,
    settings: dict | None = None,
    players: list[Player] | None = None,
) -> TicTacToe:
    roster = players or _players()
    cfg = {"first_move": "creator", "creator_id": roster[0].user_id}
    if settings:
        cfg.update(settings)
    return TicTacToe(roster, cfg, random.Random(seed))


def _script(moves: tuple[tuple[int, int], ...] | list[tuple[int, int]]):
    rows = []
    for i, (col, row) in enumerate(moves):
        rows.append((i % 2, f"tile_{col}{row}", {}))
    return rows


def _idx(col: int, row: int) -> int:
    return row * 3 + col


def _oracle(board: list[int | None]) -> int | None | str:
    """Independent rules check. Returns seat, 'draw', or None if unfinished."""
    for line in LINES:
        vals = [board[i] for i in line]
        if vals[0] is not None and vals[0] == vals[1] == vals[2]:
            return vals[0]
    if all(cell is not None for cell in board):
        return "draw"
    return None


def _completed_lines(board: list[int | None], seat: int) -> list[tuple[int, int, int]]:
    found = []
    for line in LINES:
        if all(board[i] == seat for i in line):
            found.append(line)
    return found


def _view_text(view) -> str:
    chunks: list[str] = []

    def walk(node) -> None:
        if isinstance(node, TextDisplay):
            chunks.append(node.markdown_content)
        for child in getattr(node, "children", []) or []:
            walk(child)
        for item in getattr(node, "items", []) or []:
            walk(item)

    walk(view)
    return "\n".join(chunks)


def _buttons(view) -> list[Button]:
    found: list[Button] = []

    def walk(node) -> None:
        if isinstance(node, Button):
            found.append(node)
        for child in getattr(node, "children", []) or []:
            walk(child)
        for item in getattr(node, "items", []) or []:
            walk(item)

    walk(view)
    return found


async def _play(moves, *, seed: int = 1, settings: dict | None = None):
    game = _game(seed=seed, settings=settings)
    ctx = MockContext(game, emoji=EMOJI, script=_script(moves))
    outcome = await game.play(ctx)
    return game, ctx, outcome


def _assert_layout(view, *, interactive: bool) -> None:
    buttons = _buttons(view)
    assert len(buttons) == 9, [b.source for b in buttons]
    rows: list[list[Button]] = []

    def walk_rows(node) -> None:
        items = getattr(node, "items", None)
        if items is not None and items and all(isinstance(i, Button) for i in items):
            rows.append(list(items))
        for child in getattr(node, "children", []) or []:
            walk_rows(child)

    walk_rows(view)
    assert len(rows) == 3, rows
    for row in rows:
        assert len(row) <= 5
        assert len(row) == 3
    blob = _view_text(view)
    assert blob.strip(), "empty board message"
    assert len(blob) < 2000, len(blob)
    for button in buttons:
        assert button.label is not None
        assert len(button.label) <= 80
        assert len(button.source) <= 100
        assert button.label == "\u200b"
    if interactive:
        empties = [b for b in buttons if b.emoji is None]
        filled = [b for b in buttons if b.emoji is not None]
        assert all(not b.disabled for b in empties)
        assert all(b.disabled for b in filled)
    else:
        assert all(b.disabled for b in buttons)


@pytest.mark.parametrize("name,moves", X_WINS)
async def test_x_wins_every_line(name: str, moves) -> None:
    game, ctx, outcome = await _play(moves)
    assert outcome.results[0] == Result.WIN, name
    assert outcome.results[1] == Result.LOSS, name
    assert outcome.summary["winner"] == 0
    assert _oracle(game.board) == 0
    line = tuple(outcome.summary["line"])
    assert line in LINES
    assert all(game.board[i] == 0 for i in line)
    final = await game.final_view(ctx, outcome)
    assert final is not None
    blob = _view_text(final)
    assert "Alice" in blob and "won" in blob.lower()
    highlighted = [b for b in _buttons(final) if b.style.value == "success"]
    assert len(highlighted) == 3, (name, [b.source for b in highlighted])
    _assert_layout(final, interactive=False)
    game_rows = [m for m in ctx.recorded if m.kind == LogEntryKind.GAME]
    assert len(game_rows) == len(moves)
    assert [m.actor_seat for m in game_rows] == [i % 2 for i in range(len(moves))]


@pytest.mark.parametrize("name,moves", O_WINS)
async def test_o_wins_every_line(name: str, moves) -> None:
    game, _ctx, outcome = await _play(moves)
    assert outcome.results[1] == Result.WIN, name
    assert outcome.results[0] == Result.LOSS, name
    assert _oracle(game.board) == 1
    assert all(game.board[i] == 1 for i in outcome.summary["line"])


async def test_draw_and_full_board_counts() -> None:
    game, ctx, outcome = await _play(DRAW)
    assert outcome.results == {0: Result.DRAW, 1: Result.DRAW}
    assert outcome.summary["winner"] is None
    assert _oracle(game.board) == "draw"
    assert sum(cell == 0 for cell in game.board) == 5
    assert sum(cell == 1 for cell in game.board) == 4
    final = await game.final_view(ctx, outcome)
    assert final is not None
    assert "draw" in _view_text(final).lower()
    assert all(b.disabled for b in _buttons(final))


async def test_ninth_move_win_is_not_a_draw() -> None:
    """X completes a line on the last square. Win must beat the full-board draw."""
    found = _find_terminal(want="x_on_9")
    assert found is not None, "no legal 9th-move win in the tree"
    moves, board = found
    game, _ctx, outcome = await _play(moves)
    assert _oracle(board) == 0
    assert outcome.results[0] == Result.WIN
    assert outcome.results[1] == Result.LOSS
    assert outcome.summary["winner"] == 0
    assert "draw" not in outcome.description.lower()


async def test_double_winning_line_highlights_every_completed_line() -> None:
    found = _find_terminal(want="double")
    assert found is not None, "no legal double-line finish"
    moves, board = found
    seat = _oracle(board)
    assert isinstance(seat, int)
    lines = _completed_lines(board, seat)
    assert len(lines) >= 2, lines
    game, ctx, outcome = await _play(moves)
    assert outcome.results[seat] == Result.WIN
    reported = [tuple(outcome.summary["line"])]
    assert len(reported) == 1
    assert reported[0] == lines[0]
    missed = [line for line in lines if line != reported[0]]
    assert missed, "expected a second winning line"
    final = await game.final_view(ctx, outcome)
    assert final is not None
    success = {
        b.source
        for b in _buttons(final)
        if b.style.value == "success"
    }
    highlighted_idx = set()
    for source in success:
        col, row = int(source[5]), int(source[6])
        highlighted_idx.add(_idx(col, row))
    expected = set().union(*(set(line) for line in lines))
    assert highlighted_idx == expected, (
        f"moves={moves} lines={lines} highlighted={sorted(highlighted_idx)} "
        f"missed={missed}"
    )


def _find_terminal(want: str):
    board: list[int | None] = [None] * 9
    found = []

    def rec(turn: int, moves: list[tuple[int, int]]) -> None:
        if found:
            return
        mark = _oracle(board)
        if mark is not None:
            return
        for idx in range(9):
            if board[idx] is not None:
                continue
            board[idx] = turn
            col, row = idx % 3, idx // 3
            moves.append((col, row))
            result = _oracle(board)
            if result is not None:
                lines = _completed_lines(board, result) if result != "draw" else []
                if want == "double" and isinstance(result, int) and len(lines) >= 2:
                    found.append((list(moves), list(board)))
                elif (
                    want == "x_on_9"
                    and result == 0
                    and all(cell is not None for cell in board)
                ):
                    found.append((list(moves), list(board)))
            else:
                rec(1 - turn, moves)
            moves.pop()
            board[idx] = None
            if found:
                return

    rec(0, [])
    return found[0] if found else None


async def test_opening_board_limits_and_turn_text() -> None:
    game = _game()
    ctx = MockContext(game, emoji=EMOJI, script=[])
    view = game.render(ctx)
    _assert_layout(view, interactive=True)
    blob = _view_text(view)
    assert "Alice" in blob and "to act" in blob
    assert EMOJI.get("x") in blob
    assert "❓" not in blob


async def test_creator_seat_one_moves_first_and_is_x() -> None:
    players = _players()
    game = _game(settings={"first_move": "creator", "creator_id": 202}, players=players)
    assert game.current == 1
    assert game.marks[1] == "x"
    assert game.marks[0] == "o"
    ctx = MockContext(
        game,
        emoji=EMOJI,
        script=[
            (1, "tile_11", {}),
            (0, "tile_00", {}),
            (1, "tile_10", {}),
            (0, "tile_01", {}),
            (1, "tile_12", {}),
        ],
    )
    outcome = await game.play(ctx)
    assert outcome.summary["winner"] == 1
    assert game.board[4] == 1
    assert game.board[0] == 0


async def test_missing_creator_id_falls_back_to_seat_zero() -> None:
    game = _game(settings={"first_move": "creator", "creator_id": 999})
    assert game.current == 0
    game2 = _game(settings={"first_move": "creator"})
    assert game2.current == 0


async def test_random_first_move_depends_on_seed() -> None:
    opened = set()
    for seed in range(40):
        game = TicTacToe(
            _players(),
            {"first_move": "random"},
            random.Random(seed),
        )
        opened.add(game.current)
    assert opened == {0, 1}


async def test_same_seed_is_deterministic_including_replay() -> None:
    moves = X_WINS[0][1]
    game, ctx, outcome = await _play(moves, seed=7)
    again, _ctx2, outcome2 = await _play(moves, seed=7)
    assert [p.seat for p in game.players] == [0, 1]
    assert game.board == again.board
    assert outcome.results == outcome2.results
    replay_game = _game(seed=7)
    frames = await run_replay(replay_game, ctx.recorded, emoji=EMOJI, started_at=None)
    assert frames, "replay produced no frames"
    assert frames[-1].turn_label == "Final"
    final_text = _view_text(frames[-1].view)
    assert "won" in final_text.lower()
    assert "Alice" in final_text
    labels = [f.turn_label for f in frames]
    assert labels[0] == "Move 1"
    assert "Move 6" not in labels
    assert all(b.disabled for b in _buttons(frames[0].view))


async def test_replay_of_draw_says_draw_not_somebody_to_act() -> None:
    _game_obj, ctx, _outcome = await _play(DRAW, seed=3)
    replay_game = _game(seed=3)
    frames = await run_replay(replay_game, ctx.recorded, emoji=EMOJI, started_at=None)
    assert frames[-1].turn_label == "Final"
    blob = _view_text(frames[-1].view).lower()
    assert "draw" in blob
    assert "to act" not in blob


async def test_illegal_occupied_and_out_of_turn_rejected_by_host_context() -> None:
    game = _game()
    ctx = MockContext(
        game,
        emoji=EMOJI,
        script=[(0, "tile_00", {}), (0, "tile_11", {})],
    )
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)
    assert game.board[0] == 0
    assert game.current == 1

    game = _game()
    ctx = MockContext(
        game,
        emoji=EMOJI,
        script=[(0, "tile_00", {}), (1, "tile_00", {})],
    )
    with pytest.raises(ValueError, match="not in allowed"):
        await game.play(ctx)


async def test_malformed_tile_crashes_if_it_reaches_apply_move() -> None:
    """Host source checks normally block this. apply_move itself does not."""
    game = _game()
    from strife.engine.players import Move

    with pytest.raises(IndexError):
        game.apply_move(Move(actor_seat=0, source="tile_99", args={}))


async def test_apply_move_overwrites_occupied_cell() -> None:
    game = _game()
    from strife.engine.players import Move

    game.apply_move(Move(actor_seat=0, source="tile_00", args={}))
    game.apply_move(Move(actor_seat=1, source="tile_00", args={}))
    assert game.board[0] == 1
    assert game.current == 0


async def test_timeout_skip_gives_the_opponent_two_turns() -> None:
    game = _game()
    script = [
        (0, "timeout", {}),
        (1, "tile_00", {}),
        (0, "tile_10", {}),
        (1, "tile_01", {}),
        (0, "tile_11", {}),
        (1, "tile_02", {}),
    ]
    ctx = MockContext(game, emoji=EMOJI, script=script)
    outcome = await game.play(ctx)
    assert outcome.results[1] == Result.WIN
    assert outcome.results[0] == Result.LOSS
    assert game.board[0] == 1 and game.board[3] == 1 and game.board[6] == 1
    assert sum(cell == 1 for cell in game.board) == 3
    assert sum(cell == 0 for cell in game.board) == 2
    replay = _game()
    frames = await run_replay(replay, ctx.recorded, emoji=EMOJI, started_at=None)
    assert frames[-1].turn_label == "Final"
    assert "won" in _view_text(frames[-1].view).lower()


async def test_forfeit_move_does_not_end_play() -> None:
    """take_turn treats forfeit as advance; play() keeps going."""
    game = _game()
    script = [
        (0, "forfeit", {}),
        (1, "tile_00", {}),
        (0, "tile_10", {}),
        (1, "tile_01", {}),
        (0, "tile_11", {}),
        (1, "tile_02", {}),
    ]
    ctx = MockContext(game, emoji=EMOJI, script=script)
    outcome = await game.play(ctx)
    assert outcome.summary["winner"] == 1
    assert outcome.results[0] == Result.LOSS


async def test_bot_move_restores_the_board_and_returns_an_empty_tile() -> None:
    game = _game()
    game.board = [0, None, 1, None, 0, None, None, 1, None]
    game.current = 1
    before = list(game.board)
    from strife.engine.requests import BotRequest

    request = BotRequest(
        seat=1,
        difficulty="hard",
        sources=frozenset(
            f"tile_{c}{r}"
            for r in range(3)
            for c in range(3)
            if game.board[game._idx(c, r)] is None
        ),
        description=None,
    )
    move = await game.bot_move(request)
    assert game.board == before
    assert move.actor_seat == 1
    assert move.source in request.sources
    col, row = int(move.source[5]), int(move.source[6])
    assert before[game._idx(col, row)] is None


def _perfect_value(board: tuple[int | None, ...], seat: int, memo: dict) -> int:
    key = (board, seat)
    if key in memo:
        return memo[key]
    winner = _oracle(list(board))
    if winner == seat:
        memo[key] = 1
        return 1
    if isinstance(winner, int):
        memo[key] = -1
        return -1
    if winner == "draw":
        memo[key] = 0
        return 0
    best = -2
    cells = list(board)
    for idx, cell in enumerate(cells):
        if cell is not None:
            continue
        cells[idx] = seat
        score = -_perfect_value(tuple(cells), 1 - seat, memo)
        cells[idx] = None
        if score > best:
            best = score
    memo[key] = best
    return best


def _legal_positions() -> list[tuple[tuple[int | None, ...], int]]:
    seen: set[tuple[tuple[int | None, ...], int]] = set()
    board: list[int | None] = [None] * 9

    def rec(turn: int) -> None:
        if _oracle(board) is not None:
            return
        key = (tuple(board), turn)
        if key in seen:
            return
        seen.add(key)
        for idx in range(9):
            if board[idx] is not None:
                continue
            board[idx] = turn
            rec(1 - turn)
            board[idx] = None

    rec(0)
    return list(seen)


def _engine_best(game: TicTacToe, seat: int) -> tuple[int, list[tuple[int, int]]]:
    best_score = -2
    best: list[tuple[int, int]] = []
    for row in range(3):
        for col in range(3):
            idx = game._idx(col, row)
            if game.board[idx] is not None:
                continue
            game.board[idx] = seat
            score = _minimax(game, 1 - seat, seat, False)
            game.board[idx] = None
            if score > best_score:
                best_score = score
                best = [(col, row)]
            elif score == best_score:
                best.append((col, row))
    return best_score, best


@pytest.mark.timeout(90)
def test_hard_minimax_matches_perfect_play_on_every_legal_position() -> None:
    memo: dict = {}
    _perfect_value(tuple([None] * 9), 0, memo)
    mismatches = []
    game = _game()
    for packed, seat in _legal_positions():
        game.board = list(packed)
        game.current = seat
        before = list(game.board)
        engine_score, engine_moves = _engine_best(game, seat)
        assert game.board == before, "minimax leaked marks onto the live board"
        perfect_scores = []
        cells = list(packed)
        for col, row in (
            (c, r) for r in range(3) for c in range(3) if packed[r * 3 + c] is None
        ):
            idx = row * 3 + col
            cells[idx] = seat
            value = -_perfect_value(tuple(cells), 1 - seat, memo)
            cells[idx] = None
            perfect_scores.append((value, (col, row)))
        perfect_best = max(score for score, _move in perfect_scores)
        perfect_moves = {move for score, move in perfect_scores if score == perfect_best}
        if engine_score != perfect_best or not set(engine_moves) <= perfect_moves:
            mismatches.append(
                {
                    "board": packed,
                    "seat": seat,
                    "engine_score": engine_score,
                    "engine_moves": engine_moves,
                    "perfect_best": perfect_best,
                    "perfect_moves": sorted(perfect_moves),
                }
            )
            if len(mismatches) >= 5:
                break
    assert mismatches == [], mismatches


def test_medium_takes_a_win_before_a_block_and_blocks() -> None:
    game = _game()
    # X to move, top row XX. and O threatens the left column.
    game.board = [0, 0, None, None, 1, None, None, 1, None]
    game.current = 0
    col, row = choose_move(game, "medium", 0)
    assert (col, row) == (2, 0)
    game.board = [0, None, None, 0, 1, None, None, None, 1]
    col, row = choose_move(game, "medium", 0)
    assert (col, row) == (0, 2)


def test_easy_and_medium_only_play_empty_cells() -> None:
    rng = random.Random(0)
    for difficulty in ("easy", "medium"):
        for seed in range(15):
            game = _game(seed=seed)
            game.bot_rng.seed(seed + 99)
            board = [None] * 9
            turn = 0
            guard = 0
            while _oracle(board) is None and guard < 9:
                guard += 1
                game.board = list(board)
                col, row = choose_move(game, difficulty, turn)
                idx = _idx(col, row)
                assert board[idx] is None, (difficulty, seed, board, col, row)
                assert game.board == board
                board[idx] = turn
                turn = 1 - turn


async def test_fuzz_random_legal_games_match_oracle() -> None:
    rng = random.Random(12345)
    for seed in range(80):
        order = list(range(9))
        rng.shuffle(order)
        moves: list[tuple[int, int]] = []
        board: list[int | None] = [None] * 9
        for idx in order:
            if _oracle(board) is not None:
                break
            board[idx] = len(moves) % 2
            moves.append((idx % 3, idx // 3))
        # The shuffle isn't a legal playout (it fills cells in index order of the
        # permutation, which is legal: each cell once, stop at terminal).
        game, _ctx, outcome = await _play(moves, seed=seed)
        result = _oracle(game.board)
        if result == "draw":
            assert outcome.results[0] == Result.DRAW
            assert outcome.results[1] == Result.DRAW
        else:
            assert outcome.results[result] == Result.WIN
            assert outcome.results[1 - result] == Result.LOSS
            assert outcome.summary["winner"] == result
        counts = [sum(cell == seat for cell in game.board) for seat in (0, 1)]
        assert counts[0] == counts[1] or counts[0] == counts[1] + 1
        assert len([m for m in game.board if m is not None]) == len(moves)


def test_random_seat_order_can_put_either_player_first() -> None:
    from strife.matchmaking.seating import order_players

    seen: set[int] = set()
    for seed in range(40):
        roster = [
            Player(seat=0, user_id=101, display_name="Alice"),
            Player(seat=1, user_id=202, display_name="Bob"),
        ]
        ordered = order_players(roster, "random", random.Random(seed), creator_id=101)
        seen.add(next(p.seat for p in ordered if p.user_id == 101))
    assert seen == {0, 1}


def test_fuzz_permutation_does_not_leave_two_winners() -> None:
    """Stopping at the first line means a finished board has one winner."""
    rng = random.Random(9)
    for _ in range(200):
        order = list(range(9))
        rng.shuffle(order)
        board: list[int | None] = [None] * 9
        turn = 0
        for idx in order:
            if _oracle(board) is not None:
                break
            board[idx] = turn
            turn = 1 - turn
        winners = []
        for seat in (0, 1):
            if _completed_lines(board, seat):
                winners.append(seat)
        assert len(winners) <= 1
