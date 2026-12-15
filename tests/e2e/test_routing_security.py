"""Signed replay and routing controls stay bound to their resource."""

from __future__ import annotations

import re

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    click_tile,
    create_lobby,
    start_match,
    wait_source,
    wait_spyfall_secrets,
)
from tests.harness.render import (
    buttons,
    custom_id_for,
    enabled_select,
    find_board,
    modal_fields,
    refresh_message,
    text,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(180)]

_WIN = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))


def _resource_id(custom_id: str) -> int | None:
    _prefix, sep, rest = custom_id.partition(":")
    if not sep:
        return None
    rid, slash, _body = rest.partition("/")
    if not slash:
        return None
    try:
        return int(rid)
    except ValueError:
        return None


def _replay_button(harness: BotHarness, match_id: int) -> tuple[dict, object]:
    for message in reversed(harness.discord.messages_in(harness.games_channel_id)):
        for button in buttons(message):
            if button.source != "open" or not button.custom_id or button.disabled:
                continue
            if _resource_id(button.custom_id) == int(match_id):
                return message, button
    raise AssertionError(f"no replay button for match {match_id}")


async def _finish_spyfall(harness: BotHarness) -> tuple[dict, str, FakeUser]:
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    spy, location = await wait_spyfall_secrets(harness, users)
    board = await wait_source(harness, thread.id, "guess_location")
    loc = enabled_select(board, "location")
    assert loc is not None and loc.custom_id
    await spy.select(board, [location], custom_id=loc.custom_id)
    board = refresh_message(harness, board)
    await spy.click(board, source="guess_location")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    return await harness.wait_status(row, "completed"), location, spy


async def _finish_ttt(
    harness: BotHarness, creator: FakeUser, joiner: FakeUser
) -> dict:
    thread = await start_match(
        harness, "tictactoe", creator=creator, joiners=[joiner]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    players = (creator, joiner)
    for i, (col, row) in enumerate(_WIN):
        board = await click_tile(players[i % 2], board, col, row)
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None
    return await harness.wait_status(match, "completed")


async def test_view_replay_ignores_client_match_ids(harness: BotHarness) -> None:
    spyfall, location, spy = await _finish_spyfall(harness)
    tictactoe = await _finish_ttt(harness, harness.dave, harness.eve)

    async def _button() -> bool:
        try:
            _replay_button(harness, int(tictactoe["id"]))
        except AssertionError:
            return False
        return True

    await harness.wait_for(_button, timeout=15.0, message="replay button never appeared")
    results, opener = _replay_button(harness, int(tictactoe["id"]))
    assert opener.custom_id

    # A digit string is a code, not a primary key. An int used to be.
    for values in ([str(int(spyfall["id"]))], [int(spyfall["id"])]):
        opened = await harness.dave.click_custom_id(
            results, opener.custom_id, values=values
        )
        blob = opened.text()
        assert harness.shows(blob, "replay.title", code=tictactoe["code"]), blob
        assert not harness.shows(blob, "replay.title", code=spyfall["code"]), blob
        assert location not in blob, blob[:2000]
        assert spy.mention not in blob, blob[:2000]


def _enabled_tiles(message: dict) -> list[str]:
    return [
        button.source
        for button in buttons(message)
        if button.source and button.source.startswith("tile_") and not button.disabled
    ]


async def _win_ttt(
    harness: BotHarness,
    thread_id: int,
    board: dict,
    players: tuple[FakeUser, FakeUser],
) -> dict:
    for i, (col, row) in enumerate(_WIN):
        board = await click_tile(players[i % 2], board, col, row)
    match = await harness.match_row(thread_id=thread_id)
    assert match is not None
    return await harness.wait_status(match, "completed")


async def test_dead_game_custom_id_does_not_disable_a_live_board(
    harness: BotHarness,
) -> None:
    old = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    opening = find_board(harness, old.id, source_prefix="tile_", count=9)
    dead_id = custom_id_for(opening, "tile_22")
    await _win_ttt(harness, old.id, opening, (harness.alice, harness.bob))
    assert harness.bot.sessions is not None
    await harness.wait_for(
        lambda: harness.bot.sessions.get_game(old.id) is None,
        timeout=10.0,
        message="finished session was not unregistered",
    )

    own = await harness.alice.click_custom_id(opening, dead_id)
    assert harness.shows(own.text(), "common.game_ended"), own.text()

    live = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    board = find_board(harness, live.id, source_prefix="tile_", count=9)
    before = _enabled_tiles(board)
    assert before
    row = await harness.match_row(thread_id=live.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    moves_before = len(await harness.moves(match_id))

    forged = await harness.eve.click_custom_id(board, dead_id)
    assert harness.shows(forged.text(), "common.game_ended"), forged.text()
    updated = refresh_message(harness, board)
    after = _enabled_tiles(updated)
    still = await harness.match_row(match_id=match_id)
    assert still is not None and still["status"] == "live"
    assert after == before, [(b.source, b.disabled) for b in buttons(updated)]
    assert len(await harness.moves(match_id)) == moves_before

    await click_tile(harness.carol, updated, 0, 0)
    assert len(await harness.moves(match_id)) == moves_before + 1


async def test_forfeit_custom_id_does_not_disable_another_match(
    harness: BotHarness,
) -> None:
    alice_game = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    victim = await start_match(
        harness, "tictactoe", creator=harness.carol, joiners=[harness.dave]
    )
    victim_board = find_board(harness, victim.id, source_prefix="tile_", count=9)
    before = _enabled_tiles(victim_board)
    assert before
    victim_row = await harness.match_row(thread_id=victim.id)
    assert victim_row is not None
    victim_id = int(victim_row["id"])
    moves_before = len(await harness.moves(victim_id))

    blocked = await harness.alice.slash("play", game="tictactoe")
    feedback = blocked.view()
    forfeit_id = custom_id_for(feedback, "forfeit")

    prompt = await harness.alice.click_custom_id(victim_board, forfeit_id)
    assert harness.shows(prompt.text(), "forfeit.title"), prompt.text()
    confirm_id = custom_id_for(prompt.view(), "confirm")
    copied = await harness.alice.click_custom_id(victim_board, confirm_id)
    assert harness.shows(copied.text(), "common.button_expired")
    result = await harness.alice.click(prompt.view(), source="confirm")
    assert harness.shows(result.text(), "match.forfeited"), result.text()
    updated = refresh_message(harness, victim_board)
    assert _enabled_tiles(updated) == before
    still = await harness.match_row(match_id=victim_id)
    assert still is not None and still["status"] == "live"
    assert len(await harness.moves(victim_id)) == moves_before

    alice_row = await harness.match_row(thread_id=alice_game.id)
    assert alice_row is not None
    await harness.wait_status(alice_row, "abandoned")


async def test_dead_lobby_custom_id_does_not_disable_a_live_board(
    harness: BotHarness,
) -> None:
    card = await create_lobby(harness, harness.alice)
    join_id = custom_id_for(card, "join")
    harness.discord.fail_next(
        "DELETE", "/channels/{channel_id}/messages/{message_id}", status=404
    )
    ended = await harness.alice.slash("strife", subcommand="lobby end")
    assert harness.shows(ended.text(), "lobby.closed"), ended.text()
    surviving = refresh_message(harness, card)
    assert any(
        button.source == "join" and not button.disabled for button in buttons(surviving)
    )

    dead = await harness.bob.click_custom_id(surviving, join_id)
    assert harness.shows(dead.text(), "lobby.already_dead"), dead.text()
    closed = refresh_message(harness, surviving)
    assert not any(
        button.source == "join" and not button.disabled for button in buttons(closed)
    )

    live = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, live.id, source_prefix="tile_", count=9)
    before = _enabled_tiles(board)
    assert before
    forged = await harness.carol.click_custom_id(board, join_id)
    assert harness.shows(forged.text(), "lobby.already_dead"), forged.text()
    updated = refresh_message(harness, board)
    assert _enabled_tiles(updated) == before
    row = await harness.match_row(thread_id=live.id)
    assert row is not None and row["status"] == "live"


def _frame(harness: BotHarness, blob: str) -> tuple[int, int] | None:
    pattern = (
        harness.t("replay.action_label")
        .replace("{current}", r"(\d+)")
        .replace("{total}", r"(\d+)")
    )
    match = re.search(pattern, blob)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


async def test_replay_jump_modal_rechecks_owner(harness: BotHarness) -> None:
    finished = await _finish_ttt(harness, harness.alice, harness.bob)

    async def _button() -> bool:
        try:
            _replay_button(harness, int(finished["id"]))
        except AssertionError:
            return False
        return True

    await harness.wait_for(
        _button, timeout=15.0, message="replay button never appeared"
    )
    results, opener = _replay_button(harness, int(finished["id"]))
    assert opener.custom_id
    opened = await harness.alice.click(results, custom_id=opener.custom_id)
    pager = opened.view()
    before = _frame(harness, text(pager))
    assert before is not None and before[0] == 1 and before[1] >= 2, text(pager)

    jump = await harness.alice.click(pager, source="jump")
    assert jump.modal
    stolen = await harness.bob.submit_modal(jump, **modal_fields(jump.modal, "2"))
    assert harness.shows(stolen.text(), "common.replay_owner_only"), stolen.text()
    assert _frame(harness, stolen.text()) != (2, before[1])
    alice_pager = refresh_message(harness, pager)
    assert _frame(harness, text(alice_pager)) == before

    await harness.alice.submit_modal(jump, **modal_fields(jump.modal, "2"))
    moved = refresh_message(harness, alice_pager)
    assert _frame(harness, text(moved)) == (2, before[1])


async def test_replay_owner_only_help(harness: BotHarness) -> None:
    finished = await _finish_ttt(harness, harness.alice, harness.bob)

    async def _button() -> bool:
        try:
            _replay_button(harness, int(finished["id"]))
        except AssertionError:
            return False
        return True

    await harness.wait_for(
        _button, timeout=15.0, message="replay button never appeared"
    )
    results, opener = _replay_button(harness, int(finished["id"]))
    assert opener.custom_id
    opened = await harness.alice.click(results, custom_id=opener.custom_id)
    pager = opened.view()
    nxt = next(
        button
        for button in buttons(pager)
        if button.source == "next" and button.custom_id and not button.disabled
    )
    denied = await harness.bob.click_custom_id(pager, nxt.custom_id)
    blob = denied.text()
    assert harness.shows(blob, "common.replay_owner_only"), blob
    assert harness.shows(blob, "common_help.replay_owner_only"), blob
