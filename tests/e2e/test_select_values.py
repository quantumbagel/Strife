"""String selects accept only values that were rendered for the pending input."""

from __future__ import annotations

from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import live_game, start_match, submit_coup_action, wait_source
from tests.harness.render import enabled_select, has_source, selects
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_SLOW = {
    "defaults": {
        "turn_timeout_seconds": 30,
        "turn_warning_seconds": 10,
        "play_hang_seconds": 45,
    },
    "games": {
        "mafia": {"turn_timeout_seconds": 30},
        "coup": {"turn_timeout_seconds": 30},
    },
}


def _args(move: dict[str, Any]) -> dict[str, Any]:
    raw = move["arguments"]
    return dict(raw or {})


async def _sources(harness: BotHarness, match_id: int) -> list[str]:
    return [str(move["source"]) for move in await harness.moves(match_id)]


def _kill_control(
    users: list[FakeUser],
) -> tuple[FakeUser, dict[str, Any], Any] | None:
    for user in users:
        for message in reversed(user.dms()):
            for sel in selects(message):
                if (
                    sel.source == "kill"
                    and sel.custom_id
                    and not sel.disabled
                    and sel.options
                ):
                    return user, message, sel
    return None


async def _board(harness: BotHarness, thread_id: int) -> dict[str, Any] | None:
    row = await harness.match_row(thread_id=thread_id)
    if row is None or not row["board_message_id"]:
        return None
    return harness.discord.get_message(int(row["board_message_id"]))


async def test_unoffered_select_values_do_not_resolve_the_phase(boot) -> None:
    """A night kill or day vote outside the rendered menu is not a move."""
    harness = await boot(**_SLOW)
    users = [harness.alice, harness.bob, harness.carol, harness.dave]
    thread = await start_match(
        harness,
        "mafia",
        creator=harness.alice,
        joiners=users[1:],
        settings={
            "mafia_count": 1,
            "enable_doctor": False,
            "enable_detective": False,
        },
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    async def _ready() -> bool:
        board = await _board(harness, thread.id)
        return board is not None and has_source(board, "night_act") and (
            _kill_control(users) is not None
        )

    await harness.wait_for(_ready, timeout=12.0, message="mafia kill select never opened")
    found = _kill_control(users)
    assert found is not None
    mafia, message, sel = found
    offered = {value for _label, value in sel.options}
    seats = await harness.player_seats(match_id)
    own_seat = str(seats[mafia.id])
    assert own_seat not in offered, sel.options
    assert offered, sel.options

    for values in ([own_seat], [], ["not-a-seat"], sorted(offered)[:1] * 2):
        reply = await mafia.click_custom_id(
            message,
            sel.custom_id,
            component_type=sel.component_type,
            values=values,
        )
        assert harness.shows(reply.text(), "errors.invalid_action"), reply.text()
        live = await harness.match_row(match_id=match_id)
        assert live is not None and live["status"] == "live"
        board = await _board(harness, thread.id)
        assert board is not None and not has_source(board, "vote")
        logged = await _sources(harness, match_id)
        assert "kill" not in logged, logged
        assert "night_outcome" not in logged, logged

    target = sorted(offered)[0]
    await mafia.select(message, [target], custom_id=sel.custom_id)
    board = await wait_source(harness, thread.id, "vote")

    async def _killed() -> bool:
        for move in await harness.moves(match_id):
            if move["source"] == "night_outcome":
                return _args(move).get("victim") == int(target)
        return False

    await harness.wait_for(_killed, timeout=8.0, message="offered kill never resolved")

    vote = enabled_select(board, "vote")
    assert vote is not None and vote.custom_id
    vote_values = {value for _label, value in vote.options}
    assert target not in vote_values, vote.options
    assert "skip" in vote_values, vote.options
    for values in ([target], [], ["not-a-seat"]):
        reply = await mafia.click_custom_id(
            board,
            vote.custom_id,
            component_type=vote.component_type,
            values=values,
        )
        assert harness.shows(reply.text(), "errors.invalid_action"), reply.text()
        board = harness.discord.get_message(int(board["id"])) or board
        assert has_source(board, "vote")
        assert "day_outcome" not in await _sources(harness, match_id)

    await mafia.select(board, ["skip"], custom_id=vote.custom_id)

    async def _voted() -> bool:
        for move in await harness.moves(match_id):
            if move["source"] != "vote":
                continue
            if _args(move).get("value") == "skip" and int(move["actor_seat"]) == seats[mafia.id]:
                return True
        return False

    await harness.wait_for(_voted, timeout=8.0, message="listed skip vote was not stored")
    assert "day_outcome" not in await _sources(harness, match_id)


async def test_unoffered_query_select_does_not_choose_a_card(boot) -> None:
    """Coup's lose-influence menu is on a query panel, and still rejects junk."""
    harness = await boot(**_SLOW)
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    board = await wait_source(harness, thread.id, "submit_action")
    actor_seat = live_game(harness, thread.id).current
    actor = next(user for user in users if seats[user.id] == actor_seat)
    other = next(user for user in users if user.id != actor.id)
    await submit_coup_action(actor, board, "tax")
    board = await wait_source(harness, thread.id, "challenge")
    await other.click(board, source="challenge")
    board = await wait_source(harness, thread.id, "lose_influence_open")
    loser_seat = live_game(harness, thread.id).current_loser
    assert loser_seat is not None
    loser = next(user for user in users if seats[user.id] == loser_seat)
    before = len(loser.ephemerals())
    await loser.click(board, source="lose_influence_open")
    await harness.wait_for(
        lambda: len(loser.ephemerals()) > before,
        message="lose-influence menu never opened",
    )
    panel = loser.ephemerals()[-1]
    sel = enabled_select(panel, "lose_influence_select")
    assert sel is not None and sel.custom_id and sel.options
    offered = [value for _label, value in sel.options]
    assert "99" not in offered, sel.options

    for values in (["99"], []):
        reply = await loser.click_custom_id(
            panel,
            sel.custom_id,
            component_type=sel.component_type,
            values=values,
        )
        assert harness.shows(reply.text(), "errors.invalid_action"), reply.text()
        logged = await _sources(harness, match_id)
        assert "lose_influence_select" not in logged, logged
        assert "lose_influence_resolve" not in logged, logged
        live = await harness.match_row(match_id=match_id)
        assert live is not None and live["status"] == "live"

    panel = harness.discord.get_message(int(panel["id"])) or panel
    await loser.select(panel, [offered[0]], custom_id=sel.custom_id)

    async def _chosen() -> bool:
        for move in await harness.moves(match_id):
            if move["source"] != "lose_influence_select":
                continue
            return _args(move).get("value") == offered[0]
        return False

    await harness.wait_for(_chosen, timeout=8.0, message="offered card was not accepted")
