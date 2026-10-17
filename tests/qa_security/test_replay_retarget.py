"""Replay open must use the signed match, not a client-supplied id."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import live_game, start_match, wait_source
from tests.harness.render import buttons, text
from tests.qa_security.helpers import (
    button_by_source,
    decode,
    message_with_source,
    modal_text_values,
    select_by_source,
)

def _results_open(harness: BotHarness, match_id: int):
    """Results card is posted in the parent games channel, not the match thread."""
    for channel_id in (harness.games_channel_id,):
        for message in reversed(harness.discord.messages_in(channel_id)):
            for button in buttons(message):
                if button.source != "open" or not button.custom_id or button.disabled:
                    continue
                route = decode(harness, button.custom_id)
                if int(route.resource_id) == int(match_id):
                    return message, button, route
    raise AssertionError(f"no View Replay button for match {match_id}")


pytestmark = [pytest.mark.e2e, pytest.mark.timeout(180)]


async def _finish_spyfall(harness: BotHarness):
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    board = await wait_source(harness, thread.id, "guess_location")
    game = live_game(harness, thread.id)
    location = str(game.location)
    spy_seat = int(game.spy)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(int(row["id"]))
    spy = next(u for u in users if seats[u.id] == spy_seat)
    loc = select_by_source(board, "location")
    await spy.select(board, [location], custom_id=loc.custom_id)
    board = harness.discord.get_message(int(board["id"])) or board
    await spy.click(board, source="guess_location")

    async def _done() -> bool:
        current = await harness.match_row(match_id=int(row["id"]))
        return current is not None and current["status"] == "completed"

    await harness.wait_for(_done, timeout=20.0, message="spyfall did not finish")
    finished = await harness.match_row(match_id=int(row["id"]))
    assert finished is not None
    return finished, location, spy


async def test_replay_open_ignores_client_match_ids(harness: BotHarness) -> None:
    finished, location, spy = await _finish_spyfall(harness)
    secret = f"**Location:** {location}"
    spy_id = int(finished["id"])

    # Legitimate open of the spyfall replay does reveal the secret. The attack
    # below must not be able to reach that reveal without this match's code.
    legit = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=finished["code"],
        channel=harness.games_channel_id,
    )
    assert secret in legit.text(), legit.text()[:1500]
    assert spy.mention in legit.text()

    ttt = await start_match(
        harness, "tictactoe", creator=harness.dave, joiners=[harness.eve]
    )
    opening = message_with_source(harness.discord.messages_in(ttt.id), "tile_00")
    tile = button_by_source(opening, "tile_00")
    await harness.dave.click(opening, custom_id=tile.custom_id)
    board = harness.discord.get_message(int(opening["id"])) or opening
    tile = button_by_source(board, "tile_11")
    await harness.eve.click(board, custom_id=tile.custom_id)
    board = harness.discord.get_message(int(opening["id"])) or board
    tile = button_by_source(board, "tile_01")
    await harness.dave.click(board, custom_id=tile.custom_id)
    board = harness.discord.get_message(int(opening["id"])) or board
    tile = button_by_source(board, "tile_12")
    await harness.eve.click(board, custom_id=tile.custom_id)
    board = harness.discord.get_message(int(opening["id"])) or board
    tile = button_by_source(board, "tile_02")
    await harness.dave.click(board, custom_id=tile.custom_id)

    ttt_row = await harness.match_row(thread_id=ttt.id)
    assert ttt_row is not None

    async def _ttt_done() -> bool:
        current = await harness.match_row(match_id=int(ttt_row["id"]))
        return current is not None and current["status"] == "completed"

    await harness.wait_for(_ttt_done, timeout=15.0, message="tic-tac-toe did not finish")

    async def _replay_button() -> bool:
        try:
            _results_open(harness, int(ttt_row["id"]))
            return True
        except AssertionError:
            return False

    await harness.wait_for(
        _replay_button, timeout=15.0, message="View Replay button never appeared"
    )
    results, opener, route = _results_open(harness, int(ttt_row["id"]))
    assert route.source == "open", route
    assert route.payload.get("fresh") is True, route.payload

    # Digit strings are match codes, not primary keys.
    by_str = await harness.eve.click_custom_id(
        results, opener.custom_id, values=[str(spy_id)]
    )
    assert secret not in by_str.text(), by_str.text()[:2000]

    # Integer id: MatchRepository.get treats ints as primary keys.
    by_int = await harness.dave.click_custom_id(
        results, opener.custom_id, values=[spy_id]
    )
    int_blob = by_int.text()
    assert secret not in int_blob, int_blob[:2000]
    assert spy.mention not in int_blob, int_blob[:2000]


async def test_replay_jump_modal_rechecks_owner(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = message_with_source(harness.discord.messages_in(thread.id), "tile_00")
    moves = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))
    players = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(moves):
        tile = button_by_source(board, f"tile_{col}{row}")
        await players[i % 2].click(board, custom_id=tile.custom_id)
        board = harness.discord.get_message(int(board["id"])) or board
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None

    async def _done() -> bool:
        current = await harness.match_row(match_id=int(row["id"]))
        return current is not None and current["status"] == "completed"

    await harness.wait_for(_done, timeout=15.0, message="match did not finish")
    finished = await harness.match_row(thread_id=thread.id)
    assert finished is not None

    async def _ready() -> bool:
        try:
            _results_open(harness, int(finished["id"]))
            return True
        except AssertionError:
            return False

    await harness.wait_for(_ready, timeout=15.0, message="replay button missing")
    results, opener, _route = _results_open(harness, int(finished["id"]))
    opened = await harness.alice.click(results, custom_id=opener.custom_id)
    pager = opened.view()
    before = text(pager)
    assert "Action 1/" in before, before
    jump = button_by_source(pager, "jump")
    modal_result = await harness.alice.click(pager, custom_id=jump.custom_id)
    assert modal_result.modal, modal_result

    # Bob was a player, but the pager is Alice's. Nav buttons record an owner.
    stolen_nav = next(
        (b for b in buttons(pager) if b.source == "next" and b.custom_id),
        None,
    )
    if stolen_nav is not None and not stolen_nav.disabled:
        denied = await harness.bob.click_custom_id(pager, stolen_nav.custom_id)
        assert harness.shows(denied.text(), "common.replay_owner_only"), denied.text()

    submitted = await harness.bob.submit_modal(
        modal_result, **modal_text_values(modal_result.modal, "2")
    )
    bob_blob = submitted.text()
    alice_pager = harness.discord.get_message(int(pager["id"])) or pager
    alice_after = text(alice_pager)
    assert "Action 2/" not in bob_blob, bob_blob[:1500]
    assert alice_after == before or "Action 1/" in alice_after, alice_after
    # Junk must not crash the pager.
    junk = await harness.alice.submit_modal(
        modal_result, **modal_text_values(modal_result.modal, "nope")
    )
    assert harness.bot.sessions is not None
    assert "Traceback" not in junk.text()
