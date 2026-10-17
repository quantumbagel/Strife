"""Coup flow through FakeDiscord: exchange, forfeits, privacy, bots, outcomes."""

from __future__ import annotations

import random

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    forfeit,
    live_game,
    pass_window,
    play_until_finished,
    start_match,
    submit_coup_action,
    wait_finished,
    wait_source,
)
from tests.harness.render import (
    all_public_text,
    enabled_select,
    has_source,
    private_blob,
    text,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_ROLES = ("Duke", "Assassin", "Captain", "Ambassador", "Contessa")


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


def _seat_user(seats: dict[int, int], users: list[FakeUser], seat: int) -> FakeUser:
    for user in users:
        if seats.get(user.id) == seat:
            return user
    raise AssertionError(f"no user for seat {seat}")


async def _board(harness: BotHarness, thread_id: int):
    return await wait_source(harness, thread_id, "peek", "submit_action", "challenge", "pass")


async def _peek_roles(user: FakeUser, board: dict) -> list[str]:
    before = len(user.ephemerals())
    await user.click(board, source="peek")
    await user.harness.wait_for(
        lambda: len(user.ephemerals()) > before,
        message=f"{user.name} peek did not open",
    )
    blob = text(user.ephemerals()[-1])
    roles: list[str] = []
    for role in _ROLES:
        roles.extend([role.lower()] * blob.lower().count(role.lower()))
    return roles


@pytest.mark.asyncio
async def test_exchange_keep_selection_is_applied(harness: BotHarness) -> None:
    """Choosing cards on the exchange panel must be what the player keeps."""
    users = _users(harness, 2)
    thread = await start_match(harness, "coup", creator=harness.alice, joiners=[harness.bob])
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor(harness, thread.id, users)
    other = next(user for user in users if user.id != actor.id)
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

    other_before = len(other.ephemerals())
    public_before = all_public_text(harness, thread.id)
    before = len(actor.ephemerals())
    await actor.click(board, source="exchange_open")
    await harness.wait_for(
        lambda: len(actor.ephemerals()) > before,
        message="exchange panel did not open",
    )
    panel = actor.ephemerals()[-1]
    select = enabled_select(panel, "keep")
    assert select is not None, text(panel)
    labels = [label for label, _value in select.options]
    for role in options:
        assert any(role.title() in label for label in labels), labels
    public_after = all_public_text(harness, thread.id)
    for role in options:
        if role == "ambassador":
            continue
        assert role.title() not in public_after, public_after
        assert role.title() not in public_before, public_before
    assert len(other.ephemerals()) == other_before
    other_private = private_blob(other)
    for role in options:
        if role == "ambassador":
            continue
        assert role.title() not in other_private, other_private

    values = [select.options[i][1] for i in keep_idx]
    select_result = await actor.select(panel, values, custom_id=select.custom_id)
    await actor.click(panel, source="exchange_select")

    async def _resolved() -> bool:
        return any(m["source"] == "exchange_resolve" for m in await harness.moves(match_id))

    await harness.wait_for(_resolved, message="exchange did not resolve")
    logged = [m for m in await harness.moves(match_id) if m["source"] == "exchange_select"]
    assert logged, "no exchange_select move"
    args = logged[-1]["arguments"] or {}
    got = args.get("keep")
    if isinstance(got, str):
        got = [got]
    assert list(got or []) == values, (
        f"panel selection {values} was not stored on the move ({args}); "
        f"hand={list(live_game(harness, thread.id).hands[actor_seat])!r} "
        f"options={options!r}; select reply={select_result.text()!r}"
    )
    expected = [options[i] for i in keep_idx]
    assert list(live_game(harness, thread.id).hands[actor_seat]) == expected


@pytest.mark.asyncio
async def test_forfeit_during_steal_does_not_pay_the_thief(harness: BotHarness) -> None:
    users = _users(harness, 3)
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor(harness, thread.id, users)
    others = [user for user in users if user.id != actor.id]
    target, third = others[0], others[1]
    seats = await harness.player_seats(match_id)
    before = live_game(harness, thread.id).coins[seats[actor.id]]
    target_coins = live_game(harness, thread.id).coins[seats[target.id]]
    await submit_coup_action(actor, board, "steal", target_seat=seats[target.id])
    await wait_source(harness, thread.id, "challenge")
    await forfeit(target, thread.id)
    board = await _board(harness, thread.id)
    if has_source(board, "pass"):
        await third.click(board, source="pass")
    board = await wait_source(
        harness, thread.id, "submit_action", "block_captain", "block_ambassador", timeout=10
    )
    if has_source(board, "block_captain") or has_source(board, "block_ambassador"):
        await third.click(board, source="pass") if has_source(board, "pass") else None
        board = await wait_source(harness, thread.id, "submit_action")
    game = live_game(harness, thread.id)
    assert seats[target.id] not in game.alive
    assert game.coins[seats[actor.id]] == before, (
        f"steal paid {game.coins[seats[actor.id]] - before} of the "
        f"{target_coins} coins {target.name} forfeited back to the treasury"
    )


@pytest.mark.asyncio
async def test_truthful_duke_block_survives_forfeit_during_challenge(
    harness: BotHarness,
) -> None:
    """A player who blocks with a real Duke and then leaves has still blocked."""
    users = _users(harness, 3)
    found = False
    thread = None
    for _attempt in range(6):
        thread = await start_match(
            harness,
            "coup",
            creator=harness.alice,
            joiners=[harness.bob, harness.carol],
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None and thread is not None
        match_id = int(row["id"])
        played = False
        for _turn in range(8):
            live = await harness.match_row(match_id=match_id)
            if live is None or live["status"] != "live":
                break
            board = await wait_source(harness, thread.id, "submit_action", timeout=8)
            actor = _actor(harness, thread.id, users)
            seats = await harness.player_seats(match_id)
            hands = {}
            for user in users:
                hands[user.id] = await _peek_roles(user, board)
            blockers = [
                user
                for user in users
                if user.id != actor.id and "duke" in hands[user.id]
            ]
            if not blockers:
                await submit_coup_action(actor, board, "income")
                continue
            blocker = blockers[0]
            challenger = next(user for user in users if user.id not in {actor.id, blocker.id})
            before = live_game(harness, thread.id).coins[seats[actor.id]]
            challenger_cards = len(
                live_game(harness, thread.id).hands[seats[challenger.id]]
            )
            await submit_coup_action(actor, board, "foreign_aid")
            board = await wait_source(harness, thread.id, "block_duke")
            await blocker.click(board, source="block_duke")
            for user in users:
                if user.id == blocker.id:
                    continue
                payload = harness.discord.get_message(int(board["id"])) or board
                if has_source(payload, "pass"):
                    await user.click(payload, source="pass")
            board = await wait_source(harness, thread.id, "challenge")
            await forfeit(blocker, thread.id)
            board = await _board(harness, thread.id)
            if has_source(board, "challenge"):
                await challenger.click(board, source="challenge")
            for user in (actor,):
                payload = harness.discord.get_message(int(board["id"])) or board
                if has_source(payload, "pass"):
                    await user.click(payload, source="pass")
            board = await wait_source(
                harness,
                thread.id,
                "submit_action",
                "lose_influence_open",
                timeout=10,
            )
            game = live_game(harness, thread.id)
            assert "duke" in game.revealed[seats[blocker.id]], list(
                game.revealed[seats[blocker.id]]
            )
            assert game.coins[seats[actor.id]] == before, game.history[-6:]
            challenger_seat = seats[challenger.id]
            if has_source(board, "lose_influence_open"):
                assert game.current_loser == challenger_seat, game.history[-6:]
            else:
                assert len(game.hands[challenger_seat]) == challenger_cards - 1, {
                    "history": game.history[-6:],
                    "hand": list(game.hands[challenger_seat]),
                }
            found = True
            played = True
            break
        if played:
            break
        await forfeit(harness.alice, thread.id)
        await wait_finished(harness, match_id)
    assert found and thread is not None


@pytest.mark.asyncio
async def test_last_human_forfeit_with_two_bots_has_a_single_winner(
    harness: BotHarness,
) -> None:
    thread = await start_match(harness, "coup", creator=harness.alice, bots=2)
    await wait_source(harness, thread.id, "submit_action", "challenge", "pass", timeout=20)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await forfeit(harness.alice, thread.id)
    finished = await wait_finished(harness, match_id)
    rows = await harness.db.fetch(
        "SELECT seat_index, is_bot, display_name, result FROM match_players "
        "WHERE match_id = $1 ORDER BY seat_index",
        match_id,
    )
    wins = [dict(r) for r in rows if r["result"] == "win"]
    assert len(wins) == 1, {"status": finished["status"], "rows": [dict(r) for r in rows]}


@pytest.mark.asyncio
async def test_lose_influence_can_reveal_the_second_card(harness: BotHarness) -> None:
    users = _users(harness, 2)
    thread = await start_match(harness, "coup", creator=harness.alice, joiners=[harness.bob])
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    for _ in range(16):
        board = await wait_source(harness, thread.id, "submit_action")
        actor = _actor(harness, thread.id, users)
        if live_game(harness, thread.id).coins[seats[actor.id]] >= 7:
            break
        await submit_coup_action(actor, board, "income")
    else:
        pytest.fail("never reached 7 coins")
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor(harness, thread.id, users)
    target = next(user for user in users if user.id != actor.id)
    await submit_coup_action(actor, board, "coup", target_seat=seats[target.id])
    board = await wait_source(harness, thread.id, "lose_influence_open")
    hand = list(live_game(harness, thread.id).hands[seats[target.id]])
    assert len(hand) == 2, hand
    before = len(target.ephemerals())
    await target.click(board, source="lose_influence_open")
    await harness.wait_for(lambda: len(target.ephemerals()) > before)
    panel = target.ephemerals()[-1]
    select = enabled_select(panel, "lose_influence_select")
    assert select is not None
    await target.select(panel, [select.options[1][1]], custom_id=select.custom_id)
    game = live_game(harness, thread.id)
    assert game.revealed[seats[target.id]][-1] == hand[1], {
        "hand": hand,
        "revealed": list(game.revealed[seats[target.id]]),
        "still_holding": list(game.hands[seats[target.id]]),
    }


@pytest.mark.asyncio
async def test_double_submit_and_forged_action_do_not_apply(harness: BotHarness) -> None:
    users = _users(harness, 2)
    thread = await start_match(harness, "coup", creator=harness.alice, joiners=[harness.bob])
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor(harness, thread.id, users)
    before = live_game(harness, thread.id).coins[seats[actor.id]]
    action = enabled_select(board, "action")
    assert action is not None
    forged = await actor.select(board, ["frob"], custom_id=action.custom_id)
    assert harness.shows(forged.text(), "errors.invalid_action"), forged.text()
    assert live_game(harness, thread.id).coins[seats[actor.id]] == before
    await submit_coup_action(actor, board, "income")
    stale = await actor.click(board, source="submit_action")
    assert harness.shows(stale.text(), "common.cannot_act") or harness.shows(
        stale.text(), "common.game_ended"
    ), stale.text()
    game = live_game(harness, thread.id)
    assert game.coins[seats[actor.id]] == before + 1
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


@pytest.mark.asyncio
async def test_exchange_panel_and_replay_do_not_leak_while_live(
    harness: BotHarness,
) -> None:
    users = _users(harness, 2)
    thread = await start_match(harness, "coup", creator=harness.alice, joiners=[harness.bob])
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor(harness, thread.id, users)
    other = next(user for user in users if user.id != actor.id)
    secret = await _peek_roles(actor, board)
    other_peek = await _peek_roles(other, board)
    replay = await actor.slash(
        "strife",
        subcommand="replay",
        match=row["code"],
        channel=harness.games_channel_id,
    )
    blob = replay.text()
    assert harness.shows(blob, "common.replay_still_live"), blob
    for role in secret:
        if role.title() in ("Duke", "Assassin", "Captain", "Ambassador", "Contessa"):
            # Action-menu labels are not in message text. A live replay must not
            # print the peeked hand.
            assert role.title() not in blob or role in other_peek
    outsider = await harness.eve.click(board, source="peek")
    assert harness.shows(outsider.text(), "errors.not_a_player"), outsider.text()


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_two_player_and_full_table_bot_games_have_one_winner(harness: BotHarness) -> None:
    two = await start_match(harness, "coup", creator=harness.alice, bots=1)
    two_row = await harness.match_row(thread_id=two.id)
    assert two_row is not None
    two_id = int(two_row["id"])
    await play_until_finished(
        harness,
        thread_id=two.id,
        humans=[harness.alice],
        rng=random.Random(2),
        budget_seconds=40,
        max_steps=250,
    )
    two_done = await harness.match_row(match_id=two_id)
    assert two_done is not None and two_done["status"] == "completed"
    rows = await harness.db.fetch(
        "SELECT is_bot, result FROM match_players WHERE match_id = $1",
        two_id,
    )
    assert sum(1 for r in rows if r["result"] == "win") == 1

    full = await start_match(harness, "coup", creator=harness.alice, bots=5)
    full_row = await harness.match_row(thread_id=full.id)
    assert full_row is not None
    full_id = int(full_row["id"])
    await play_until_finished(
        harness,
        thread_id=full.id,
        humans=[harness.alice],
        rng=random.Random(6),
        budget_seconds=55,
        max_steps=400,
    )
    full_done = await harness.match_row(match_id=full_id)
    assert full_done is not None and full_done["status"] == "completed", full_done
    rows = await harness.db.fetch(
        "SELECT is_bot, result FROM match_players WHERE match_id = $1",
        full_id,
    )
    assert len(rows) == 6
    assert sum(1 for r in rows if r["result"] == "win") == 1
