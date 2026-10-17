"""Chess regressions exercised through Discord.

Game status lines are not in text.toml. Turn ownership is checked with
``common.cannot_act``; match status and stored results carry the rest.
A few cases set a position no short Discord game can reach; those call
``play()`` directly and say so.
"""

from __future__ import annotations

import random
from pathlib import Path

import chess
import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.players import Player
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.chess.game import Chess
from strife.presentation.emoji import EmojiResolver
from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.users import FakeUser

_EMOJI = EmojiResolver(load_emoji_config(Path("config/emoji.yaml"))).bind_game(
    "chess"
)

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_ITALIAN = ("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5")
_QUEENSIDE = ("d4", "d5", "Nc3", "Nc6", "Bf4", "Bf5", "Qd2", "Qd7")
_KNIGHT_DANCE = ("Nf3", "Nf6", "Ng1", "Ng8", "Nf3", "Nf6", "Ng1", "Ng8")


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
