"""Coup forfeit scoring and exchange privacy through fake Discord."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    forfeit,
    live_game,
    pass_window,
    start_match,
    submit_coup_action,
    wait_finished,
    wait_source,
)
from tests.harness.render import all_public_text, buttons, describe, selects, text
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(60)]

_ROLE_TITLES = ("Duke", "Assassin", "Captain", "Ambassador", "Contessa")


def _actor(harness: BotHarness, thread_id: int, users: list[FakeUser]) -> FakeUser:
    session = harness.bot.sessions.get_game(int(thread_id))
    assert session is not None
    uid = session.game.players[session.game.current].user_id
    return next(user for user in users if user.id == uid)


async def test_second_forfeit_does_not_award_the_win_to_the_first_quitter(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    await wait_source(harness, thread.id, "submit_action")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    actor = _actor(harness, thread.id, users)
    quitter = next(user for user in users if user.id != actor.id)

    blob = await forfeit(quitter, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"

    await forfeit(actor, thread.id)
    finished = await wait_finished(harness, match_id)
    results = await harness.player_results(match_id)
    detail = {
        "status": finished["status"],
        "results": results,
        "actor": actor.id,
        "quitter": quitter.id,
    }
    assert results[quitter.id] == "loss", detail
    assert results[actor.id] == "win", detail


async def test_every_earlier_quitter_loses_when_the_last_player_forfeits(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness,
        "coup",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
    )
    await wait_source(harness, thread.id, "submit_action")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    actor = _actor(harness, thread.id, users)
    others = [user for user in users if user.id != actor.id]
    for user in others:
        blob = await forfeit(user, thread.id)
        assert harness.shows(blob, "match.forfeited"), blob
        live = await harness.match_row(match_id=match_id)
        assert live is not None and live["status"] == "live", live["status"]

    await forfeit(actor, thread.id)
    finished = await wait_finished(harness, match_id)
    results = await harness.player_results(match_id)
    detail = {
        "status": finished["status"],
        "results": results,
        "actor": actor.id,
        "quitters": [user.id for user in others],
    }
    for user in others:
        assert results[user.id] == "loss", detail
    assert results[actor.id] == "win", detail


async def test_exchange_cards_stay_on_the_ephemeral_panel(harness: BotHarness) -> None:
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor(harness, thread.id, users)
    opponent = next(user for user in users if user.id != actor.id)
    await submit_coup_action(actor, board, "exchange")
    board = await wait_source(harness, thread.id, "challenge")
    await pass_window(users, board, actor)
    board = await wait_source(harness, thread.id, "exchange_open")

    public = all_public_text(harness, thread.id)
    for role in _ROLE_TITLES:
        assert f"{role} #" not in public, public
    for message in harness.thread_messages(thread.id):
        for sel in selects(message):
            for label, _value in sel.options:
                assert "#" not in str(label), label

    before = len(opponent.ephemerals())
    exchange = next(b for b in buttons(board) if b.source == "exchange_open")
    await opponent.click_custom_id(board, exchange.custom_id or "")

    def _denied() -> bool:
        return len(opponent.ephemerals()) > before

    await harness.wait_for(_denied, message="opponent exchange panel never opened")
    denied = text(opponent.ephemerals()[-1]).lower()
    for role in _ROLE_TITLES:
        assert role.lower() not in denied, denied

    before = len(actor.ephemerals())
    board = harness.discord.get_message(int(board["id"])) or board
    await actor.click(board, source="exchange_open")

    def _opened() -> bool:
        return len(actor.ephemerals()) > before

    await harness.wait_for(_opened, message="actor exchange panel never opened")
    panel = actor.ephemerals()[-1]
    labels = [label for sel in selects(panel) for label, _value in sel.options]
    game = live_game(harness, thread.id)
    hand = game.hands[game.current_actor]
    assert labels, describe(panel)
    assert any(role.title() in label for role in hand for label in labels), (
        labels,
        hand,
    )
    assert all("#" in label for label in labels), labels
