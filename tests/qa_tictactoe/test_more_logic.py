"""More adversarial tic-tac-toe / TurnBasedGame checks. No Discord."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.log import LogEntryKind
from strife.engine.players import Move, Player, Result
from strife.engine.replay import run_replay
from strife.engine.requests import BotRequest
from strife.engine.testing import MockContext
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


def _players(difficulties: tuple[str | None, str | None] = (None, None)) -> list[Player]:
    roster = []
    for seat, (name, user_id) in enumerate((("Alice", 101), ("Bob", 202))):
        difficulty = difficulties[seat]
        roster.append(
            Player(
                seat=seat,
                user_id=None if difficulty else user_id,
                display_name=name,
                is_bot=difficulty is not None,
                bot_difficulty=difficulty,
            )
        )
    return roster


def _game(
    seed: int = 1,
    *,
    settings: dict | None = None,
    players: list[Player] | None = None,
) -> TicTacToe:
    roster = players or _players()
    creator = next(player.user_id for player in roster if player.user_id is not None)
    cfg: dict = {"first_move": "creator", "creator_id": creator}
    if settings:
        cfg.update(settings)
    return TicTacToe(roster, cfg, random.Random(seed))


def _oracle(board: list[int | None]) -> int | None | str:
    for line in LINES:
        vals = [board[i] for i in line]
        if vals[0] is not None and vals[0] == vals[1] == vals[2]:
            return vals[0]
    if all(cell is not None for cell in board):
        return "draw"
    return None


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


def _painted(view) -> list[str]:
    return sorted(button.source for button in _buttons(view) if button.emoji)


async def test_forfeit_outcome_is_rendered_as_a_normal_win() -> None:
    game = _game()
    outcome = game.forfeit_end_outcome(0, "forfeit")
    assert outcome.results == {0: Result.LOSS, 1: Result.WIN}
    assert "forfeit" in outcome.description.lower()
    ctx = MockContext(game, emoji=EMOJI, script=[])
    view = await game.final_view(ctx, outcome)
    assert view is not None
    blob = _view_text(view)
    # An empty board is not a three-in-a-row. Say who forfeited.
    assert "forfeit" in blob.lower(), blob
    assert "won" not in blob.lower(), blob
    assert _painted(view) == []
    assert all(button.disabled for button in _buttons(view))


async def test_replay_of_a_cancelled_match_stays_on_to_act() -> None:
    moves = [
        Move(actor_seat=0, source="tile_11", args={}, kind=LogEntryKind.GAME, turn_index=0),
        Move(actor_seat=1, source="tile_00", args={}, kind=LogEntryKind.GAME, turn_index=1),
        Move(
            actor_seat=None,
            source="game_end",
            args={"reason": "forfeit", "cancelled": True},
            kind=LogEntryKind.SYSTEM,
            turn_index=2,
        ),
    ]
    frames = await run_replay(_game(seed=4), moves, emoji=EMOJI, started_at=None)
    assert frames[-1].turn_label == "Final"
    blob = _view_text(frames[-1].view)
    assert "to act" not in blob, blob
    assert "forfeit" in blob.lower() or "game over" in blob.lower(), blob
    assert _painted(frames[-1].view) == ["tile_00", "tile_11"]


async def test_minimax_search_exposes_trial_marks_to_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game = _game()
    game.board = [0, None, None, None, None, None, None, None, None]
    game.current = 1
    seen: dict[str, object] = {}
    # Plugin uninstall/reload (e2e tests in the same worker) replaces the
    # strife.games.tictactoe.* entries in sys.modules, so importing the bot
    # module here could yield a different module than the one this TicTacToe
    # class calls into. Patch the namespace its choose_move really runs in.
    bot_globals = TicTacToe.bot_move.__globals__["choose_move"].__globals__
    original = bot_globals["_minimax"]

    def spy(board_game, seat, bot, maximizing):
        if "painted" not in seen:
            ctx = MockContext(board_game, emoji=EMOJI, script=[])
            seen["board"] = list(board_game.board)
            seen["painted"] = _painted(board_game.render(ctx))
        return original(board_game, seat, bot, maximizing)

    monkeypatch.setitem(bot_globals, "_minimax", spy)
    move = await game.bot_move(
        BotRequest(
            seat=1,
            difficulty="hard",
            sources=frozenset(
                f"tile_{col}{row}"
                for row in range(3)
                for col in range(3)
                if game.board[row * 3 + col] is None
            ),
        )
    )

    assert game.board == [0, None, None, None, None, None, None, None, None]
    assert move.source.startswith("tile_")
    # Search must not publish uncommitted marks. Only Alice's logged X exists.
    assert "painted" in seen, "minimax spy never ran: patched the wrong module"
    painted = seen["painted"]
    assert painted == ["tile_00"], (seen.get("board"), painted)


async def test_timeout_replay_frames_match_placed_marks() -> None:
    script = [
        (0, "timeout", {}),
        (1, "tile_00", {}),
        (0, "tile_10", {}),
        (1, "tile_01", {}),
        (0, "tile_11", {}),
        (1, "tile_02", {}),
    ]
    game = _game()
    ctx = MockContext(game, emoji=EMOJI, script=script)
    outcome = await game.play(ctx)
    assert outcome.results[1] == Result.WIN
    frames = await run_replay(_game(), ctx.recorded, emoji=EMOJI, started_at=None)
    applied: list[str] = []
    expected: list[list[str]] = []
    for _seat, source, _args in script:
        expected.append(sorted(applied))
        if source.startswith("tile_"):
            applied.append(source)
    assert len(frames) == len(expected) + 1, [frame.turn_label for frame in frames]
    for frame, marks in zip(frames[:-1], expected, strict=True):
        assert _painted(frame.view) == marks, (frame.turn_label, _painted(frame.view), marks)
        assert "to act" in _view_text(frame.view)
    assert frames[-1].turn_label == "Final"
    assert _painted(frames[-1].view) == sorted(applied)
    assert "won" in _view_text(frames[-1].view).lower()
    labels = [frame.turn_label for frame in frames]
    assert labels.count("Move 1") == 2, labels
    assert "timeout" not in _view_text(frames[0].view).lower()
    assert "timeout" not in _view_text(frames[1].view).lower()
    assert "Alice" in _view_text(frames[0].view)
    assert "Bob" in _view_text(frames[1].view)


async def test_hard_bot_never_loses_a_full_game() -> None:
    losses = []
    for seed in range(2):
        pairings = (("hard", "easy"), ("easy", "hard"), ("hard", "hard"))
        for left, right in pairings:
            roster = _players((left, right))
            game = TicTacToe(roster, {"first_move": "random"}, random.Random(seed + 3))
            game.bot_rng.seed(1000 + seed)
            ctx = MockContext(game, emoji=EMOJI, script=[])
            outcome = await game.play(ctx)
            result = _oracle(list(game.board))
            tiles = [move for move in ctx.recorded if str(move.source).startswith("tile_")]
            assert len({move.source for move in tiles}) == len(tiles)
            if result == "draw":
                assert outcome.results[0] == Result.DRAW
                assert outcome.results[1] == Result.DRAW
            else:
                assert outcome.results[int(result)] == Result.WIN
                assert outcome.results[1 - int(result)] == Result.LOSS
            if left == "hard" and right == "hard":
                if result != "draw":
                    losses.append((seed, result, list(game.board)))
            else:
                hard_seat = 0 if left == "hard" else 1
                if outcome.results[hard_seat] == Result.LOSS:
                    losses.append((seed, left, right, list(game.board)))
    assert losses == [], losses


async def test_fuzz_easy_games_match_the_oracle() -> None:
    for seed in range(25):
        game = TicTacToe(
            _players(("easy", "easy")),
            {"first_move": "random"},
            random.Random(seed),
        )
        game.bot_rng.seed(seed)
        opening = 0 if game.marks[0] == "x" else 1
        ctx = MockContext(game, emoji=EMOJI, script=[])
        outcome = await game.play(ctx)
        tiles = [move for move in ctx.recorded if str(move.source).startswith("tile_")]
        assert [move.actor_seat for move in tiles] == [
            opening if i % 2 == 0 else 1 - opening for i in range(len(tiles))
        ]
        assert len({move.source for move in tiles}) == len(tiles)
        result = _oracle(list(game.board))
        if result == "draw":
            assert outcome.results[0] == Result.DRAW
            assert outcome.results[1] == Result.DRAW
        else:
            assert outcome.results[int(result)] == Result.WIN
