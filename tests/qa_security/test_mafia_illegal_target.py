"""Mafia night selects must reject targets the UI did not offer."""

from __future__ import annotations

from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import live_game, start_match
from tests.harness.render import all_public_text, has_source, selects
from tests.harness.users import FakeUser
from tests.qa_security.helpers import button_by_source

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(150)]


async def _kill_control(harness: BotHarness, mafia: FakeUser) -> tuple[dict, Any]:
    def _ready() -> bool:
        for message in mafia.dms():
            for sel in selects(message):
                if sel.source == "kill" and not sel.disabled and sel.custom_id:
                    return True
        return False

    await harness.wait_for(
        _ready, timeout=12.0, message="mafia kill select never arrived in DMs"
    )
    for message in reversed(mafia.dms()):
        for sel in selects(message):
            if sel.source == "kill" and not sel.disabled and sel.custom_id:
                return message, sel
    raise AssertionError("kill select disappeared")


def _mafia_seat(harness: BotHarness, thread_id: int) -> int:
    game = live_game(harness, thread_id)
    seats = [seat for seat, role in game.role.items() if role == "mafia"]
    assert len(seats) == 1, seats
    return int(seats[0])


async def _start(harness: BotHarness):
    users = [harness.alice, harness.bob, harness.carol, harness.dave]
    thread = await start_match(
        harness,
        "mafia",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol, harness.dave],
        settings={"mafia_count": 1, "enable_doctor": False, "enable_detective": False},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    return thread, users, int(row["id"])


async def test_mafia_cannot_kill_self_with_unlisted_select_value(
    harness: BotHarness,
) -> None:
    thread, users, match_id = await _start(harness)
    seat = _mafia_seat(harness, thread.id)
    seats = await harness.player_seats(match_id)
    mafia = next(u for u in users if seats[u.id] == seat)
    message, sel = await _kill_control(harness, mafia)
    offered = {value for _label, value in sel.options}
    assert str(seat) not in offered, f"UI offered self-kill: {sel.options}"
    assert offered, sel.options

    # Stolen night action: a villager submitting the mafia's select must not kill.
    villager = next(u for u in users if u.id != mafia.id)
    victim = next(iter(offered))
    stolen = await villager.click_custom_id(
        message, sel.custom_id, component_type=sel.component_type, values=[victim]
    )
    assert harness.shows(stolen.text(), "common.cannot_act") or harness.shows(
        stolen.text(), "errors.not_a_player"
    ), stolen.text()
    assert (await harness.match_row(match_id=match_id))["status"] == "live"

    # Value is a live seat, but it was not one of the options (the killer).
    forged = await mafia.click_custom_id(
        message,
        sel.custom_id,
        component_type=sel.component_type,
        values=[str(seat)],
    )
    assert harness.shows(forged.text(), "errors.invalid_action"), forged.text()
    await harness.settle()
    public = all_public_text(harness, thread.id)
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert row["status"] == "live", (
        f"self-kill resolved the match: reply={forged.text()!r} public={public[-1200:]}"
    )
    assert "was eliminated" not in public, public[-1200:]
    assert "Town won" not in public, public[-1200:]
    game = live_game(harness, thread.id)
    assert seat in game.alive, f"mafia seat {seat} was eliminated"
    # Seats exist from the start; a live match has no result on any of them.
    results = await harness.player_results(match_id)
    assert set(results) == {user.id for user in users}, results
    assert all(result == "None" for result in results.values()), results


async def _assert_night_still_waiting(
    harness: BotHarness, thread_id: int, match_id: int, seat: int, reply: str
) -> None:
    board = harness.discord.get_message(
        int((await harness.match_row(match_id=match_id))["board_message_id"])
    )
    assert board is not None
    public = all_public_text(harness, thread_id)
    row = await harness.match_row(match_id=match_id)
    assert row is not None and row["status"] == "live", f"{reply}\n{public[-800:]}"
    assert not has_source(board, "vote"), (
        f"night select resolved without a listed target: {reply}\n{public[-800:]}"
    )
    assert "was eliminated" not in public
    game = live_game(harness, thread_id)
    assert game._phase == "night", game._phase
    assert seat in game.alive


async def test_mafia_omitted_select_values_do_not_skip_night(
    harness: BotHarness,
) -> None:
    thread, users, match_id = await _start(harness)
    seat = _mafia_seat(harness, thread.id)
    seats = await harness.player_seats(match_id)
    mafia = next(u for u in users if seats[u.id] == seat)
    message, sel = await _kill_control(harness, mafia)
    omitted = await mafia.click_custom_id(
        message, sel.custom_id, component_type=sel.component_type, values=[]
    )
    await _assert_night_still_waiting(harness, thread.id, match_id, seat, omitted.text())


async def test_mafia_junk_select_value_does_not_skip_night(
    harness: BotHarness,
) -> None:
    thread, users, match_id = await _start(harness)
    seat = _mafia_seat(harness, thread.id)
    seats = await harness.player_seats(match_id)
    mafia = next(u for u in users if seats[u.id] == seat)
    message, sel = await _kill_control(harness, mafia)
    junk = await mafia.click_custom_id(
        message,
        sel.custom_id,
        component_type=sel.component_type,
        values=["not-a-seat"],
    )
    await _assert_night_still_waiting(harness, thread.id, match_id, seat, junk.text())


async def test_mafia_peek_and_night_action_follow_the_clicker(
    harness: BotHarness,
) -> None:
    thread, users, match_id = await _start(harness)
    seat = _mafia_seat(harness, thread.id)
    seats = await harness.player_seats(match_id)
    mafia = next(u for u in users if seats[u.id] == seat)
    villager = next(u for u in users if u.id != mafia.id)
    board_id = int((await harness.match_row(match_id=match_id))["board_message_id"])
    board = harness.discord.get_message(board_id)
    assert board is not None
    peek = button_by_source(board, "peek")

    # Forged seat in the peek payload must not reveal another player's role.
    forged = await villager.click_custom_id(
        board, peek.custom_id, values=[str(seat)]
    )
    assert "Your role: Mafia" not in forged.text(), forged.text()
    assert "Your role: Villager" in forged.text(), forged.text()

    spectator = await harness.eve.click_custom_id(board, peek.custom_id)
    assert harness.shows(spectator.text(), "errors.not_a_player"), spectator.text()
    assert "Your role:" not in spectator.text(), spectator.text()

    night = button_by_source(board, "night_act")
    villager_night = await villager.click(board, custom_id=night.custom_id)
    assert "Choose a target as **Mafia**" not in villager_night.text(), villager_night.text()
    mafia_night = await mafia.click(board, custom_id=night.custom_id)
    assert "Choose a target as **Mafia**" in mafia_night.text(), mafia_night.text()

    public = all_public_text(harness, thread.id)
    assert "Your role: Mafia" not in public
    assert "Choose a target as **Mafia**" not in public
    assert (await harness.match_row(match_id=match_id))["status"] == "live"
