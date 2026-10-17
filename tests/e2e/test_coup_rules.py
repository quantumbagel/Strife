"""Coup regressions exercised through the Discord UI where the host can reach them."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.players import Player, Result
from strife.engine.requests import BotRequest
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.coup.game import Coup
from strife.presentation.emoji import EmojiResolver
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


def _by_seat(raw: dict) -> dict[int, object]:
    return {int(seat): value for seat, value in (raw or {}).items()}


def _duke_seats(game: Coup) -> list[int]:
    return [seat for seat in game.alive if "duke" in game.hands.get(seat, [])]


def _user_for_seat(
    seats: dict[int, int], users: list[FakeUser], seat: int
) -> FakeUser:
    for user in users:
        if seats.get(user.id) == seat:
            return user
    raise AssertionError(f"no user for seat {seat}")


async def _abandon(harness: BotHarness, thread_id: int, users: list[FakeUser]) -> None:
    row = await harness.match_row(thread_id=thread_id)
    if row is None or row["status"] != "live":
        return
    for user in users:
        if harness.bot.sessions.location_of(user.id) is None:
            continue
        try:
            await forfeit(user, thread_id)
        except AssertionError:
            continue
        row = await harness.match_row(thread_id=thread_id)
        if row is None or row["status"] != "live":
            return


async def _board_for_seat(
    harness: BotHarness,
    thread_id: int,
    users: list[FakeUser],
    seats: dict[int, int],
    seat: int,
) -> tuple[dict, FakeUser]:
    board: dict = {}
    actor: FakeUser | None = None
    for _ in range(len(users) + 1):
        board = await wait_source(harness, thread_id, "submit_action")
        actor = _actor(harness, thread_id, users)
        if seats[actor.id] == seat:
            return board, actor
        await submit_coup_action(actor, board, "income")
    raise AssertionError(f"seat {seat} never took a turn")


async def _reveal_one(user: FakeUser, board: dict) -> None:
    payload = user.harness.discord.get_message(int(board["id"])) or board
    if not has_source(payload, "lose_influence_open"):
        return
    before = len(user.ephemerals())
    await user.click(payload, source="lose_influence_open")
    await user.harness.wait_for(
        lambda: len(user.ephemerals()) > before,
        message="lose-influence panel did not open",
    )
    panel = user.ephemerals()[-1]
    select = enabled_select(panel, "lose_influence_select")
    assert select is not None
    await user.select(panel, [select.options[0][1]], custom_id=select.custom_id)


async def _deal_with_a_duke(
    harness: BotHarness, users: list[FakeUser]
) -> tuple[object, dict, int, dict[int, int]]:
    """Start over until some living hand contains a Duke. Returns thread, row, match, seats."""
    for _attempt in range(12):
        thread = await start_match(
            harness,
            "coup",
            creator=users[0],
            joiners=users[1:],
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        match_id = int(row["id"])
        board = await wait_source(harness, thread.id, "submit_action")
        if _duke_seats(live_game(harness, thread.id)):
            seats = await harness.player_seats(match_id)
            return thread, board, match_id, seats
        await _abandon(harness, thread.id, users)
    raise AssertionError("never dealt a duke")


@pytest.mark.timeout(180)
async def test_truthful_claim_stands_if_the_claimant_forfeits(
    harness: BotHarness,
) -> None:
    """Leaving mid-challenge reveals the card. A real Duke still proves the claim."""
    users = _users(harness, 3)
    thread, _board, match_id, seats = await _deal_with_a_duke(harness, users)
    claimant_seat = _duke_seats(live_game(harness, thread.id))[0]
    board, claimant = await _board_for_seat(
        harness, thread.id, users, seats, claimant_seat
    )
    resolves_before = sum(
        1
        for row in await harness.moves(match_id)
        if row["source"] == "action_resolve"
    )
    await submit_coup_action(claimant, board, "tax")
    board = await wait_source(harness, thread.id, "challenge")
    others = [user for user in users if user.id != claimant.id]
    challenger = others[0]
    await forfeit(claimant, thread.id)
    await challenger.click(board, source="challenge")
    await others[1].click(board, source="pass")
    board = await wait_source(harness, thread.id, "lose_influence_open", "submit_action")
    await _reveal_one(challenger, board)

    async def _resolved() -> bool:
        rows = await harness.moves(match_id)
        return (
            sum(1 for row in rows if row["source"] == "action_resolve")
            > resolves_before
            and any(row["source"] == "challenge_resolve" for row in rows)
        )

    await harness.wait_for(_resolved, message="tax challenge did not resolve")
    proved = _log_args(await _move(harness, match_id, "challenge_resolve"))
    assert proved.get("proved") is True
    assert proved.get("shown") == "duke"
    assert proved.get("challenged") == claimant_seat
    resolved = _log_args(await _move(harness, match_id, "action_resolve"))
    hands = _by_seat(resolved["hands"])
    revealed = _by_seat(resolved["revealed"])
    coins = _by_seat(resolved["coins"])
    assert "duke" in revealed[claimant_seat]
    assert coins[claimant_seat] == 0
    assert len(hands[seats[challenger.id]]) == 1


@pytest.mark.timeout(180)
async def test_truthful_duke_block_stands_if_the_blocker_forfeits(
    harness: BotHarness,
) -> None:
    """A Duke revealed by leaving still blocks foreign aid."""
    users = _users(harness, 3)
    thread, board, match_id, seats = await _deal_with_a_duke(harness, users)
    dukes = _duke_seats(live_game(harness, thread.id))
    actor = _actor(harness, thread.id, users)
    actor_seat = seats[actor.id]
    if actor_seat in dukes and len(dukes) == 1:
        await submit_coup_action(actor, board, "income")
        board = await wait_source(harness, thread.id, "submit_action")
        actor = _actor(harness, thread.id, users)
        actor_seat = seats[actor.id]
    blocker_seat = next(seat for seat in dukes if seat != actor_seat)
    blocker = _user_for_seat(seats, users, blocker_seat)
    before = live_game(harness, thread.id).coins[actor_seat]
    resolves_before = sum(
        1
        for row in await harness.moves(match_id)
        if row["source"] == "action_resolve"
    )
    await submit_coup_action(actor, board, "foreign_aid")
    board = await wait_source(harness, thread.id, "block_duke")
    await blocker.click(board, source="block_duke")
    third = next(user for user in users if user.id not in {actor.id, blocker.id})
    if has_source(board, "pass"):
        await third.click(board, source="pass")
    board = await wait_source(harness, thread.id, "challenge")
    await forfeit(blocker, thread.id)
    await third.click(board, source="challenge")
    await actor.click(board, source="pass")
    board = await wait_source(harness, thread.id, "lose_influence_open", "submit_action")
    await _reveal_one(third, board)

    async def _resolved() -> bool:
        rows = await harness.moves(match_id)
        return (
            sum(1 for row in rows if row["source"] == "action_resolve")
            > resolves_before
        )

    await harness.wait_for(_resolved, message="blocked foreign aid did not resolve")
    proved = _log_args(await _move(harness, match_id, "challenge_resolve"))
    assert proved.get("proved") is True
    assert proved.get("shown") == "duke"
    assert proved.get("challenged") == blocker_seat
    resolved = _log_args(await _move(harness, match_id, "action_resolve"))
    assert _by_seat(resolved["coins"])[actor_seat] == before
    assert "duke" in _by_seat(resolved["revealed"])[blocker_seat]
    assert len(_by_seat(resolved["hands"])[seats[third.id]]) == 1


async def test_steal_does_not_pay_a_target_who_forfeits(harness: BotHarness) -> None:
    """Coins a player takes with them when they leave are not paid to the thief."""
    users = _users(harness, 3)
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob, harness.carol]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor(harness, thread.id, users)
    others = [user for user in users if user.id != actor.id]
    target, third = others
    before = live_game(harness, thread.id).coins[seats[actor.id]]
    resolves_before = sum(
        1
        for item in await harness.moves(match_id)
        if item["source"] == "action_resolve"
    )
    await submit_coup_action(actor, board, "steal", target_seat=seats[target.id])
    await wait_source(harness, thread.id, "challenge")
    await forfeit(target, thread.id)
    board = await wait_source(
        harness, thread.id, "pass", "block_captain", "submit_action", timeout=10
    )
    if has_source(board, "pass"):
        await third.click(board, source="pass")
        board = await wait_source(
            harness, thread.id, "submit_action", "block_captain", "block_ambassador"
        )
    if has_source(board, "block_captain") or has_source(board, "block_ambassador"):
        await third.click(board, source="pass")

    async def _resolved() -> bool:
        rows = await harness.moves(match_id)
        return (
            sum(1 for item in rows if item["source"] == "action_resolve")
            > resolves_before
        )

    await harness.wait_for(_resolved, message="steal did not resolve")
    resolved = _log_args(await _move(harness, match_id, "action_resolve"))
    coins = _by_seat(resolved["coins"])
    alive = {int(seat) for seat in resolved["alive"]}
    assert seats[target.id] not in alive
    assert coins[seats[actor.id]] == before
    assert coins[seats[target.id]] == 0


def _tiebreak_game(bots: tuple[bool, bool, bool]) -> Coup:
    players = [
        Player(
            seat,
            None if bots[seat] else 1000 + seat,
            f"P{seat}",
            is_bot=bots[seat],
            bot_difficulty="hard" if bots[seat] else None,
        )
        for seat in range(3)
    ]
    game = Coup(players, {}, random.Random(0))
    game.hands = {
        0: ["duke", "captain"],
        1: ["duke", "assassin"],
        2: ["ambassador", "captain"],
    }
    game.revealed = {0: [], 1: [], 2: []}
    game.deck = [
        "duke",
        "duke",
        "assassin",
        "assassin",
        "captain",
        "ambassador",
        "ambassador",
        "contessa",
        "contessa",
    ]
    game.coins = {0: 2, 1: 2, 2: 2}
    game.alive = {0, 1, 2}
    game.current = 1
    return game


async def _until_script_ends(game: Coup, script: list) -> None:
    emoji = EmojiResolver(load_emoji_config(Path("config/emoji.yaml"))).bind_game(
        "coup"
    )
    ctx = MockContext(game, emoji=emoji, script=script)
    # Keep Player.is_bot as dealt. MockContext must not keep playing as a bot
    # after the script, or the loser would finish the match.
    ctx.is_bot = lambda _seat: False
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)


async def test_lowest_seat_wins_a_challenge_tie_against_a_bot() -> None:
    """A lower-seat bot challenges at the same time as a human. The bot is the challenger.

    Bot challenge rates are random, so a live table cannot force this tie.
    """
    game = _tiebreak_game((True, False, False))
    await _until_script_ends(
        game,
        [
            (1, "submit_action", {"action": "tax"}),
            (0, "challenge", {}),
            (2, "challenge", {}),
        ],
    )
    assert game.current_loser == 0


async def test_lowest_seat_wins_a_block_tie_against_a_bot() -> None:
    """A lower-seat bot blocks at the same time as a human. The bot's block is the one that resolves."""
    game = _tiebreak_game((True, False, False))
    await _until_script_ends(
        game,
        [
            (1, "submit_action", {"action": "foreign_aid"}),
            (0, "block_duke", {}),
            (2, "block_duke", {}),
        ],
    )
    assert game.current_blocker == 0


def _coin_sum(raw: dict) -> int:
    return sum(int(value) for value in _by_seat(raw).values())


@pytest.mark.timeout(180)
async def test_treasury_payments_stop_at_fifty_coins(harness: BotHarness) -> None:
    """Tax draws from the 50-coin treasury and stops once the table holds 50."""
    users = _users(harness, 5)
    thread = await start_match(
        harness,
        "coup",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol, harness.dave, harness.eve],
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    reached_cap = False
    paid_nothing = False
    for _turn in range(16):
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            break
        board = await wait_source(harness, thread.id, "submit_action")
        actor = _actor(harness, thread.id, users)
        if live_game(harness, thread.id).coins[seats[actor.id]] >= 10:
            break
        logged = [
            item
            for item in await harness.moves(match_id)
            if item["source"] == "action_resolve"
        ]
        if logged:
            before = _coin_sum(_log_args(logged[-1])["coins"])
        else:
            before = sum(live_game(harness, thread.id).coins.values())
        resolves_before = len(logged)
        await submit_coup_action(actor, board, "tax")
        board = await wait_source(harness, thread.id, "challenge", "submit_action")
        if has_source(board, "challenge"):
            await pass_window(users, board, actor)

        async def _resolved(resolves_before=resolves_before) -> bool:
            rows = await harness.moves(match_id)
            return (
                sum(1 for item in rows if item["source"] == "action_resolve")
                > resolves_before
            )

        await harness.wait_for(_resolved, message="tax did not resolve")
        after = _coin_sum(
            _log_args(await _move(harness, match_id, "action_resolve"))["coins"]
        )
        assert after <= 50
        if after == 50:
            reached_cap = True
        if before >= 50:
            assert after == before
            paid_nothing = True
            break
    assert reached_cap
    assert paid_nothing


@pytest.mark.timeout(180)
async def test_forced_coup_with_nobody_left_is_not_a_timeout(
    harness: BotHarness,
) -> None:
    """Once the last opponent leaves, a 10-coin turn is not skipped or fined."""
    users = _users(harness, 2)
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    actor: FakeUser | None = None
    for _turn in range(12):
        board = await wait_source(harness, thread.id, "submit_action")
        actor = _actor(harness, thread.id, users)
        if live_game(harness, thread.id).coins[seats[actor.id]] >= 10:
            break
        await submit_coup_action(actor, board, "tax")
        board = await wait_source(harness, thread.id, "challenge", "submit_action")
        if has_source(board, "challenge"):
            await pass_window(users, board, actor)
    assert actor is not None
    assert live_game(harness, thread.id).coins[seats[actor.id]] >= 10
    opponent = next(user for user in users if user.id != actor.id)
    await forfeit(opponent, thread.id)
    finished = await wait_finished(harness, match_id, timeout=25)
    assert finished["status"] == "completed"
    results = await harness.player_results(match_id)
    assert results[actor.id] == "win"
    assert results[opponent.id] == "loss"
    skips = [
        item
        for item in await harness.moves(match_id)
        if item["source"] == "turn_skip"
        and _log_args(item).get("player") == seats[actor.id]
    ]
    assert skips == []


async def test_forfeit_of_the_last_player_returns_an_outcome() -> None:
    """Both removals inside play() end the match instead of raising StopIteration.

    The live host ends the match on the last forfeit before play() sees both
    removals, so Discord cannot reach this path.
    """
    game = Coup(
        [Player(0, 1, "Ada"), Player(1, 2, "Bea")],
        {},
        random.Random(45),
    )
    emoji = EmojiResolver(load_emoji_config(Path("config/emoji.yaml"))).bind_game(
        "coup"
    )
    ctx = MockContext(
        game,
        emoji=emoji,
        script=[
            (1, "forfeit", {"removed": True}),
            (0, "forfeit", {"removed": True}),
        ],
    )
    outcome = await game.play(ctx)
    assert set(outcome.results) == {0, 1}
    assert set(outcome.results.values()) <= {Result.WIN, Result.LOSS}


def _fast_coup(boot):
    return boot(
        defaults={
            "turn_timeout_seconds": 2,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 30,
        },
        games={"coup": {"turn_timeout_seconds": 2}},
    )


def _history(move: dict) -> list:
    return list(_log_args(move).get("history") or [])


@pytest.mark.timeout(60)
async def test_exchange_timeout_logs_a_single_line(boot) -> None:
    """Timing out an exchange keeps the hand and does not also say it happened."""
    harness = await _fast_coup(boot)
    users = _users(harness, 2)
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    deal = _log_args(await _move(harness, match_id, "deal"))
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor(harness, thread.id, users)
    seats = await harness.player_seats(match_id)
    actor_seat = seats[actor.id]
    original = list(_by_seat(deal["hands"])[actor_seat])
    deck_size = len(deal["deck"])
    await submit_coup_action(actor, board, "exchange")
    board = await wait_source(harness, thread.id, "challenge", "exchange_open")
    if has_source(board, "challenge"):
        await pass_window(users, board, actor)

    async def _resolved() -> bool:
        return any(
            item["source"] == "exchange_resolve"
            for item in await harness.moves(match_id)
        )

    await harness.wait_for(_resolved, timeout=15, message="exchange did not time out")
    kept = list(_log_args(await _move(harness, match_id, "exchange_resolve")).get("keep") or [])
    assert kept == original
    resolved = _log_args(await _move(harness, match_id, "action_resolve"))
    assert len(resolved["deck"]) == deck_size
    assert len(_history(await _move(harness, match_id, "action_resolve"))) == 1


@pytest.mark.timeout(90)
async def test_lose_influence_timeout_logs_a_single_reveal(boot) -> None:
    """A timed-out reveal moves one card and records that once."""
    harness = await _fast_coup(boot)
    users = _users(harness, 2)
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    for _turn in range(12):
        board = await wait_source(harness, thread.id, "submit_action")
        actor = _actor(harness, thread.id, users)
        if live_game(harness, thread.id).coins[seats[actor.id]] >= 7:
            break
        await submit_coup_action(actor, board, "tax")
        board = await wait_source(harness, thread.id, "challenge", "submit_action")
        if has_source(board, "challenge"):
            await pass_window(users, board, actor)
    else:
        raise AssertionError("never reached 7 coins")
    logged = [
        item
        for item in await harness.moves(match_id)
        if item["source"] == "action_resolve"
    ]
    before = len(_history(logged[-1])) if logged else 0
    resolves_before = len(logged)
    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor(harness, thread.id, users)
    target = next(user for user in users if user.id != actor.id)
    await submit_coup_action(actor, board, "coup", target_seat=seats[target.id])

    async def _resolved() -> bool:
        rows = await harness.moves(match_id)
        return (
            sum(1 for item in rows if item["source"] == "action_resolve")
            > resolves_before
            and any(item["source"] == "lose_influence_resolve" for item in rows)
        )

    await harness.wait_for(_resolved, timeout=15, message="reveal did not time out")
    resolved = _log_args(await _move(harness, match_id, "action_resolve"))
    assert len(_history(await _move(harness, match_id, "action_resolve"))) == before + 2
    hands = _by_seat(resolved["hands"])
    revealed = _by_seat(resolved["revealed"])
    assert len(hands[seats[target.id]]) == 1
    assert len(revealed[seats[target.id]]) == 1
