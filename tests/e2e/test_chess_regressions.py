"""Chess regressions exercised through Discord.

Game status lines are not in text.toml. Turn ownership is checked with
``common.cannot_act``; match status and stored results carry the rest.
"""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_ITALIAN = ("e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5")
_QUEENSIDE = ("d4", "d5", "Nc3", "Nc6", "Bf4", "Bf5", "Qd2", "Qd7")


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
