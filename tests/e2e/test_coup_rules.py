"""Coup regressions exercised through the Discord UI where the host can reach them."""

from __future__ import annotations

import random

import pytest

from strife.engine.players import Player
from strife.engine.requests import BotRequest
from strife.games.coup.game import Coup
from tests.harness.bot import BotHarness
from tests.harness.driver import (
    live_game,
    pass_window,
    start_match,
    submit_coup_action,
    wait_source,
)
from tests.harness.render import enabled_select, has_source
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


def _users(harness: BotHarness, count: int) -> list[FakeUser]:
    pool = [harness.alice, harness.bob, harness.carol, harness.dave, harness.eve]
    return pool[:count]


def _actor(harness: BotHarness, thread_id: int, users: list[FakeUser]) -> FakeUser:
    game = live_game(harness, thread_id)
    uid = game.players[game.current].user_id
    for user in users:
        if user.id == uid:
            return user
    raise AssertionError(f"no user for current seat {game.current}")


def _log_args(move: dict) -> dict:
    return dict(move["arguments"] or {})


async def _move(harness: BotHarness, match_id: int, source: str) -> dict:
    found = [row for row in await harness.moves(match_id) if row["source"] == source]
    assert found, f"no {source} move"
    return found[-1]


async def test_exchange_keep_selection_is_stored(harness: BotHarness) -> None:
    """The cards chosen on the exchange panel are the ones that stay in hand."""
    users = _users(harness, 2)
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor(harness, thread.id, users)
    await submit_coup_action(actor, board, "exchange")
    board = await wait_source(harness, thread.id, "challenge", "exchange_open")
    if has_source(board, "challenge"):
        await pass_window(users, board, actor)
        board = await wait_source(harness, thread.id, "exchange_open")

    seats = await harness.player_seats(match_id)
    actor_seat = seats[actor.id]
    game = live_game(harness, thread.id)
    options = list(game.exchange_options[actor_seat])
    keep_n = len(game.hands[actor_seat])
    keep_idx = list(range(len(options) - keep_n, len(options)))

    before = len(actor.ephemerals())
    await actor.click(board, source="exchange_open")
    await harness.wait_for(
        lambda: len(actor.ephemerals()) > before,
        message="exchange panel did not open",
    )
    panel = actor.ephemerals()[-1]
    select = enabled_select(panel, "keep")
    assert select is not None
    values = [select.options[i][1] for i in keep_idx]
    await actor.select(panel, values, custom_id=select.custom_id)
    panel = harness.discord.get_message(int(panel["id"])) or panel
    await actor.click(panel, source="exchange_select")

    async def _resolved() -> bool:
        return any(
            item["source"] == "exchange_resolve" for item in await harness.moves(match_id)
        )

    await harness.wait_for(_resolved, message="exchange did not resolve")
    logged = _log_args(await _move(harness, match_id, "exchange_select"))
    got = logged.get("keep")
    if isinstance(got, str):
        got = [got]
    assert list(got or []) == values
    expected = [options[i] for i in keep_idx]
    resolved = _log_args(await _move(harness, match_id, "exchange_resolve"))
    assert list(resolved.get("keep") or []) == expected


async def test_bot_exchange_keep_uses_each_copy_of_a_role() -> None:
    """Duplicate roles in an exchange keep must not collapse to one index.

    ``choose_move`` never picks Exchange, so a seated bot never reaches this
    mapping through Discord. The host still asks ``bot_move`` once the phase
    is already exchange.
    """
    game = Coup(
        [Player(0, 1, "Ada"), Player(1, 2, "Bea")],
        {},
        random.Random(0),
    )
    game.state_phase = "exchange"
    game.hands[0] = ["captain", "contessa"]
    game.exchange_options[0] = ["duke", "duke", "captain", "ambassador"]
    move = await game.bot_move(
        BotRequest(
            seat=0,
            difficulty="hard",
            sources=frozenset({"exchange_select"}),
        )
    )
    assert move.source == "exchange_select"
    assert move.args["keep"] == ["0", "1"]
