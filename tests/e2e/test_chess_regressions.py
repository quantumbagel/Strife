"""Chess regressions exercised through Discord.

Game status lines are not in text.toml. Turn ownership is checked with
``common.cannot_act``; match status and stored results carry the rest.
A few cases set a position no short Discord game can reach; those call
``play()`` directly and say so.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg
import chess
import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.context import noop_turn_deadline
from strife.engine.players import Move, Player, Result
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.chess.game import Chess
from strife.presentation.emoji import EmojiResolver
from tests.harness.bot import BotHarness
from tests.harness.driver import live_game, start_match
from tests.harness.render import all_public_text, refresh_message, text
from tests.harness.users import FakeUser

_EMOJI = EmojiResolver(load_emoji_config(Path("config/emoji.yaml"))).bind_game("chess")

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_ITALIAN = ("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5")
_QUEENSIDE = ("d4", "d5", "Nc3", "Nc6", "Bf4", "Bf5", "Qd2", "Qd7")
_KNIGHT_DANCE = ("Nf3", "Nf6", "Ng1", "Ng8", "Nf3", "Nf6", "Ng1", "Ng8")
_FOOLS = ("f3", "e5", "g4", "Qh4")


async def _move(user: FakeUser, thread_id: int, notation: str):
    return await user.slash("chess", "move", channel=thread_id, move=notation)


async def _play(
    thread_id: int,
    sans: tuple[str, ...],
    *,
    white: FakeUser,
    black: FakeUser,
) -> None:
    actors = (white, black)
    for index, san in enumerate(sans):
        await _move(actors[index % 2], thread_id, san)


async def _open(harness: BotHarness):
    return await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white"},
    )


async def test_lowercase_bb3_moves_the_bishop(harness: BotHarness) -> None:
    thread = await _open(harness)
    await _play(thread.id, _ITALIAN, white=harness.alice, black=harness.bob)
    await _move(harness.alice, thread.id, "bb3")
    black = await _move(harness.bob, thread.id, "a6")
    assert not harness.shows(black.text(), "common.cannot_act"), black.text()
    # Ba4 is legal from b3 and not from c4. If bb3 pushed the pawn, White is
    # still to move and Black is refused.
    await _move(harness.alice, thread.id, "Ba4")
    reply = await _move(harness.bob, thread.id, "a5")
    assert not harness.shows(reply.text(), "common.cannot_act"), reply.text()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"


async def test_uppercase_bishop_capture_is_not_a_pawn_capture(
    harness: BotHarness,
) -> None:
    thread = await _open(harness)
    await _play(thread.id, ("b4", "c5"), white=harness.alice, black=harness.bob)
    await _move(harness.alice, thread.id, "Bxc5")
    refused = await _move(harness.bob, thread.id, "e5")
    assert harness.shows(refused.text(), "common.cannot_act"), refused.text()
    await _move(harness.alice, thread.id, "bxc5")
    still_white = await _move(harness.alice, thread.id, "e3")
    assert harness.shows(still_white.text(), "common.cannot_act"), still_white.text()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"


async def test_lowercase_kingside_castling(harness: BotHarness) -> None:
    thread = await _open(harness)
    await _play(thread.id, _ITALIAN, white=harness.alice, black=harness.bob)
    await _move(harness.alice, thread.id, "o-o")
    reply = await _move(harness.bob, thread.id, "a6")
    assert not harness.shows(reply.text(), "common.cannot_act"), reply.text()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"


async def test_lowercase_queenside_castling(harness: BotHarness) -> None:
    thread = await _open(harness)
    await _play(thread.id, _QUEENSIDE, white=harness.alice, black=harness.bob)
    await _move(harness.alice, thread.id, "o-o-o")
    reply = await _move(harness.bob, thread.id, "a6")
    assert not harness.shows(reply.text(), "common.cannot_act"), reply.text()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"


async def test_huge_illegal_move_does_not_abandon_the_match(
    harness: BotHarness,
) -> None:
    thread = await _open(harness)
    submitted = await _move(harness.alice, thread.id, "A" * 4500)
    assert not harness.shows(submitted.text(), "match.session_crashed"), (
        submitted.text()
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    await _move(harness.alice, thread.id, "e4")
    reply = await _move(harness.bob, thread.id, "e5")
    assert not harness.shows(reply.text(), "common.cannot_act"), reply.text()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"


def _clocked_game(*, increment: int) -> Chess:
    players = [
        Player(seat=0, user_id=1, display_name="White"),
        Player(seat=1, user_id=2, display_name="Black"),
    ]
    return Chess(
        players,
        {
            "clock_minutes": 1,
            "increment_seconds": increment,
            "color": "white",
            "creator_id": 1,
        },
        random.Random(0),
    )


def test_flagged_move_is_not_played_and_gains_no_increment() -> None:
    """A timestamp after the flag cannot be submitted through Discord.

    The live deadline usually blocks it. This calls ``apply_move`` directly.
    """
    start = datetime(2026, 1, 1, tzinfo=UTC)
    for increment in (0, 10):
        game = _clocked_game(increment=increment)
        game.last_move_time = start
        mover = game.current
        game.apply_move(
            Move(
                actor_seat=mover,
                source="e2e4",
                created_at=start + timedelta(seconds=90),
            )
        )
        assert game.board.move_stack == []
        assert game.current == mover
        assert game.clocks[mover] <= 0


class _ClockFeed:
    """Scripted moves with explicit timestamps. ``started_at`` is visible to play."""

    def __init__(self, started_at: datetime, stamps: list[tuple[int, str, datetime]]):
        self.started_at = started_at
        self._stamps = list(stamps)
        self.emoji = _EMOJI
        self.is_replay = False
        self.turn_timeout_seconds = None

    def turn_deadline(self, seconds: float | None = None):
        return noop_turn_deadline(seconds)

    def paused_seconds(self, start: datetime, end: datetime) -> float:
        return 0.0

    def is_bot(self, seat: int) -> bool:
        return False

    async def update(self, view) -> None:
        return None

    async def send_private(self, seat: int, view) -> None:
        return None

    async def respond_query(self, view) -> None:
        return None

    async def record_event(self, source: str, arguments: dict) -> None:
        return None

    async def request_input(self, view, *, actor: int, sources=None, **kwargs) -> Move:
        if not self._stamps:
            raise ScriptExhausted(f"no stamp for seat {actor}")
        seat, text, when = self._stamps.pop(0)
        assert seat == actor, (seat, actor, text)
        return Move(
            actor_seat=seat,
            source="move",
            args={"move": text},
            created_at=when,
        )


async def test_resume_gap_is_not_charged_to_the_player_to_move() -> None:
    """The two-hour gap stands in for a restarted match's rewound timestamps."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    game = _clocked_game(increment=0)
    feed = _ClockFeed(
        start,
        [
            (0, "e4", start + timedelta(seconds=10)),
            (1, "e5", start + timedelta(hours=2)),
            (0, "Nf3", start + timedelta(hours=2, seconds=2)),
        ],
    )
    try:
        outcome = await game.play(feed)
    except ScriptExhausted:
        outcome = None
    assert 40 <= game.clocks[0] <= 55, game.clocks
    assert game.clocks[1] > 30, game.clocks
    assert outcome is None or outcome.summary.get("reason") != "timeout"


async def _rewind_live_clocks(db_url: str, _config_dir, _plugins_dir) -> None:
    conn = await asyncpg.connect(db_url)
    try:
        await conn.execute(
            """
            UPDATE matches
            SET started_at = started_at - interval '2 hours'
            WHERE status = 'live'
            """
        )
        await conn.execute(
            """
            UPDATE moves
            SET created_at = created_at - interval '2 hours'
            WHERE match_id IN (SELECT id FROM matches WHERE status = 'live')
            """
        )
    finally:
        await conn.close()


def _black_clock_seconds(blob: str) -> int | None:
    match = re.search(r"Black: `(\d+):(\d+)`", blob)
    if match is None:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


async def test_clock_resume_does_not_charge_downtime(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"color": "white", "clock": 1},
    )
    await _move(harness.alice, thread.id, "e4")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    assert int(row["settings"]["clock_minutes"]) == 1

    await harness.restart(before_boot=_rewind_live_clocks)
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread.id), "match.session_resumed"
        ),
        timeout=10.0,
        message="clocked chess never resumed",
    )
    await _move(harness.bob, thread.id, "e5")
    await _move(harness.alice, thread.id, "Nf3")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    shown = _black_clock_seconds(all_public_text(harness, thread.id))
    game = live_game(harness, thread.id)
    black = game.clocks[1 - game.white_seat]
    assert shown is not None and shown > 30, (shown, black)
    assert black > 30


def _humans() -> list[Player]:
    return [
        Player(seat=0, user_id=1, display_name="White"),
        Player(seat=1, user_id=2, display_name="Black"),
    ]


@pytest.mark.parametrize("clock_minutes", [0, 1])
async def test_system_timeout_does_not_replay_the_same_position(
    clock_minutes: int,
) -> None:
    """A system timeout cannot be sent as a Discord move.

    The host turns a crashed bot into that move and hands it to ``play``.
    """
    game = Chess(_humans(), {"clock_minutes": clock_minutes}, random.Random(1))
    ctx = MockContext(game, emoji=_EMOJI, script=[(0, "timeout", {})])
    try:
        outcome = await game.play(ctx)
    except ScriptExhausted as exc:
        outcome = None
        exhausted = str(exc)
    else:
        exhausted = ""

    if clock_minutes:
        assert outcome is not None
        assert outcome.summary.get("reason") == "timeout"
        assert outcome.results[0] is Result.LOSS
        assert outcome.results[1] is Result.WIN
        assert game.clocks[0] == 0
    else:
        assert outcome is None
        # Untimed, a legal move is played for the timed-out seat, so the
        # board's side to move and the seat to act stay in step.
        assert "seat 1" in exhausted
        assert game.current == 1
        assert len(game.board.move_stack) == 1
        assert game.board.turn == chess.BLACK


async def test_crashing_bot_on_a_clock_ends_the_match() -> None:
    """Raising from ``bot_move`` is not something a Discord client can do."""
    players = [
        Player(0, None, "White", is_bot=True, bot_difficulty="random"),
        Player(1, None, "Black", is_bot=True, bot_difficulty="random"),
    ]
    game = Chess(players, {"clock_minutes": 1}, random.Random(1))

    async def _boom(_request):
        raise RuntimeError("bot exploded")

    game.bot_move = _boom
    ctx = MockContext(game, emoji=_EMOJI)
    logging.getLogger("strife.engine.testing").setLevel(logging.CRITICAL)
    try:
        outcome = await asyncio.wait_for(game.play(ctx), 5)
    finally:
        logging.getLogger("strife.engine.testing").setLevel(logging.NOTSET)
    assert outcome.summary.get("reason") == "timeout"
    assert outcome.results[0] is Result.LOSS
    assert outcome.results[1] is Result.WIN


async def test_checkmate_board_and_replay_show_the_final_position(
    harness: BotHarness,
) -> None:
    thread = await _open(harness)
    await _play(thread.id, _FOOLS, white=harness.alice, black=harness.bob)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "completed")
    outcome = finished["outcome"] or {}
    summary = outcome.get("summary") or outcome
    assert summary.get("reason") == "checkmate"
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.bob.id] == "win"
    assert results[harness.alice.id] == "loss"

    board = harness.discord.get_message(int(finished["board_message_id"]))
    assert board is not None
    names = [str(att.get("filename") or "") for att in board.get("attachments") or []]
    assert "board_4.png" in names, names
    assert "to act" not in text(board).lower()

    replay = await harness.alice.slash(
        "strife", subcommand="replay", match=finished["code"]
    )
    view = replay.view()
    await harness.alice.click(view, source="last")
    view = refresh_message(harness, view)
    stored = harness.discord.messages[int(view["id"])]
    assert "board_4.png" in stored.attachment_filenames


async def test_checkmate_render_and_replay_include_the_final_position() -> None:
    """``play()`` has to publish the mated board before it returns.

    The Discord test above only sees the message after the host edits it.
    """
    rendered: list[str] = []
    real = Chess.render

    def spy(self, ctx, **kwargs):
        rendered.append(self.board.fen())
        return real(self, ctx, **kwargs)

    Chess.render = spy
    try:
        game = Chess(_humans(), {}, random.Random(1))
        ctx = MockContext(
            game,
            emoji=_EMOJI,
            script=[
                (index % 2, "move", {"move": san}) for index, san in enumerate(_FOOLS)
            ],
        )
        outcome = await game.play(ctx)
        assert outcome.summary.get("reason") == "checkmate"
        assert rendered[-1] == game.board.fen()
        assert ctx.updates[-1].files[0].filename == "board_4.png"

        rendered.clear()
        replay = Chess(_humans(), {}, random.Random(1))
        frames = await run_replay(
            replay, list(ctx.recorded), emoji=_EMOJI, started_at=None
        )
        assert rendered[-1] == replay.board.fen()
        assert frames[-1].view.files[0].filename == "board_4.png"
    finally:
        Chess.render = real


async def test_threefold_waits_for_the_repeating_move(harness: BotHarness) -> None:
    thread = await _open(harness)
    await _play(
        thread.id,
        _KNIGHT_DANCE[:-1],
        white=harness.alice,
        black=harness.bob,
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    reply = await _move(harness.bob, thread.id, "Nc6")
    assert not harness.shows(reply.text(), "common.cannot_act"), reply.text()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"


async def test_fifty_move_count_does_not_take_a_mate() -> None:
    """Halfmove 99 still has a mate. No Discord setup reaches that FEN quickly."""
    players = [
        Player(seat=0, user_id=101, display_name="Alice"),
        Player(seat=1, user_id=202, display_name="Bob"),
    ]
    game = Chess(players, {"color": "white", "creator_id": 101}, random.Random(1))
    game.board = chess.Board("k7/8/KQ6/8/8/8/8/8 w - - 99 80")
    game.current = game.white_seat
    ctx = MockContext(
        game,
        emoji=_EMOJI,
        script=[(game.white_seat, "move", {"move": "Qd8#"})],
    )
    try:
        outcome = await game.play(ctx)
    except ScriptExhausted:
        outcome = None
    assert outcome is not None
    assert outcome.summary["reason"] == "checkmate"
    assert outcome.summary["winner"] == game.white_seat


async def test_en_passant_suffix_is_accepted(harness: BotHarness) -> None:
    thread = await _open(harness)
    await _play(
        thread.id, ("e4", "a6", "e5", "d5"), white=harness.alice, black=harness.bob
    )
    await _move(harness.alice, thread.id, "exd6 e.p.")
    reply = await _move(harness.bob, thread.id, "a5")
    assert not harness.shows(reply.text(), "common.cannot_act"), reply.text()
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
