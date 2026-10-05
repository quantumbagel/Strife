"""Coup and Spyfall rules through the real Discord UI (humans, no planted state)."""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.fake_discord import InteractionResult
from tests.harness.render import buttons, describe, selects, text
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

_COUP_ROLES = ("Duke", "Assassin", "Captain", "Ambassador", "Contessa")
_SPYFALL_LOCATIONS = (
    "Airplane",
    "Bank",
    "Beach",
    "Casino",
    "Cathedral",
    "Circus Tent",
    "Embassy",
    "Hospital",
    "Hotel",
    "Military Base",
    "Movie Studio",
    "Ocean Liner",
    "Passenger Train",
    "Pirate Ship",
    "Polar Station",
    "Police Station",
    "Restaurant",
    "School",
    "Service Station",
    "Space Station",
    "Submarine",
    "Supermarket",
    "Theater",
    "University",
    "Zoo",
)

_FINISHED = frozenset({"completed", "abandoned", "cancelled", "errored"})


# --- shared helpers (file-local; peek/DM discovery, never assumed seats) ---


def _ix_blob(user: FakeUser, result: InteractionResult) -> str:
    payloads = [p for p in (result.message, *result.followups) if p]
    payloads.extend(user.ephemerals()[-6:])
    return "\n".join(text(p) for p in payloads if p)


def _thread_blob(harness: BotHarness, thread_id: int) -> str:
    return "\n".join(text(m) for m in harness.thread_messages(thread_id))


def _humans(*users: FakeUser) -> list[FakeUser]:
    return list(users)


def _other(users: list[FakeUser], user: FakeUser) -> FakeUser:
    for candidate in users:
        if candidate.id != user.id:
            return candidate
    raise AssertionError("no other human")


def _others(users: list[FakeUser], user: FakeUser) -> list[FakeUser]:
    return [u for u in users if u.id != user.id]


def _has_source(message: dict[str, Any], source: str, *, enabled: bool = True) -> bool:
    for button in buttons(message):
        if button.source == source:
            return (not button.disabled) if enabled else True
    for sel in selects(message):
        if sel.source == source:
            return (not sel.disabled) if enabled else True
    return False


def _board_dump(harness: BotHarness, thread_id: int) -> str:
    chunks = [describe(m) for m in harness.thread_messages(thread_id)]
    return "\n---\n".join(chunks) or "(empty thread)"


async def _match_board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    row = await harness.match_row(thread_id=thread_id)
    if row is None or not row["board_message_id"]:
        raise AssertionError(f"no board_message_id for thread {thread_id}")
    payload = harness.discord.get_message(int(row["board_message_id"]))
    if payload is None:
        raise AssertionError("board message missing")
    return payload


async def _wait_source(
    harness: BotHarness,
    thread_id: int,
    *sources: str,
    timeout: float = 8.0,
) -> dict[str, Any]:
    wanted = set(sources)

    async def _ready() -> bool:
        row = await harness.match_row(thread_id=thread_id)
        if row is None:
            return False
        if row["status"] != "live":
            return True
        payload = harness.discord.get_message(int(row["board_message_id"] or 0))
        if payload is None:
            return False
        return any(_has_source(payload, source) for source in wanted)

    await harness.wait_for(
        _ready,
        timeout=timeout,
        message=f"never saw sources {wanted!r}\n{_board_dump(harness, thread_id)}",
    )
    return await _match_board(harness, thread_id)


def _actor_user(
    harness: BotHarness, board: dict[str, Any], users: list[FakeUser]
) -> FakeUser:
    blob = text(board)
    marker = blob.find("to act")
    if marker >= 0:
        window = blob[:marker]
        for user in users:
            if user.mention in window:
                return user
    session = harness.bot.sessions.get_game(int(board["channel_id"]))
    if session is not None:
        current = session.game.current
        uid = session.game.players[current].user_id
        for user in users:
            if user.id == uid:
                return user
    raise AssertionError(f"could not see whose turn it is:\n{blob}")


async def _peek_roles(user: FakeUser, board: dict[str, Any]) -> list[str]:
    before = len(user.ephemerals())
    await user.click(board, source="peek")
    await user.harness.wait_for(
        lambda: len(user.ephemerals()) > before,
        message=f"{user.name} peek did not open",
    )
    blob = text(user.ephemerals()[-1])
    roles: list[str] = []
    for role in _COUP_ROLES:
        roles.extend([role.lower()] * blob.count(role))
    return roles


async def _peek_all(
    users: list[FakeUser], board: dict[str, Any]
) -> dict[int, list[str]]:
    return {user.id: await _peek_roles(user, board) for user in users}


def _select_enabled(message: dict[str, Any], source: str):
    for sel in selects(message):
        if sel.source == source and not sel.disabled and sel.custom_id:
            return sel
    return None


async def _select_source(
    user: FakeUser, board: dict[str, Any], source: str, values: list[str]
) -> dict[str, Any]:
    payload = user.harness.discord.get_message(int(board["id"])) or board
    sel = _select_enabled(payload, source)
    if sel is None:
        raise AssertionError(
            f"no enabled select source={source!r}:\n{describe(payload)}"
        )
    await user.select(payload, values, custom_id=sel.custom_id)
    return user.harness.discord.get_message(int(board["id"])) or payload


async def _submit_action(
    user: FakeUser,
    board: dict[str, Any],
    action: str,
    target_seat: int | None = None,
) -> dict[str, Any]:
    payload = await _select_source(user, board, "action", [action])
    if target_seat is not None:
        payload = user.harness.discord.get_message(int(payload["id"])) or payload
        if _select_enabled(payload, "target") is not None:
            payload = await _select_source(user, payload, "target", [str(target_seat)])
    payload = user.harness.discord.get_message(int(payload["id"])) or payload
    await user.click(payload, source="submit_action")
    return user.harness.discord.get_message(int(payload["id"])) or payload


async def _respond_window(
    users: list[FakeUser],
    board: dict[str, Any],
    actor: FakeUser,
    *,
    challenge: FakeUser | None = None,
    block: tuple[FakeUser, str] | None = None,
) -> None:
    """Answer an until=all reaction window. Everyone except *actor* must click."""
    blockers = {block[0].id: block[1]} if block is not None else {}
    challengers = {challenge.id} if challenge is not None else set()
    for user in _others(users, actor):
        payload = user.harness.discord.get_message(int(board["id"])) or board
        row = await user.harness.match_row(thread_id=int(payload["channel_id"]))
        if row is None or row["status"] != "live":
            return
        if user.id in blockers and _has_source(payload, blockers[user.id]):
            await user.click(payload, source=blockers[user.id])
            continue
        if user.id in challengers and _has_source(payload, "challenge"):
            await user.click(payload, source="challenge")
            continue
        if _has_source(payload, "pass"):
            await user.click(payload, source="pass")


async def _forfeit(user: FakeUser, thread_id: int) -> str:
    result = await user.slash("strife", subcommand="forfeit", channel=thread_id)
    return _ix_blob(user, result)


async def _wait_finished(
    harness: BotHarness, match_id: int, *, timeout: float = 12.0
) -> Any:
    async def _done() -> bool:
        row = await harness.match_row(match_id=match_id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_done, timeout=timeout, message="match stayed live")
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    return row


async def _forfeit_until_done(
    harness: BotHarness,
    thread_id: int,
    users: list[FakeUser],
    match_id: int,
    *,
    timeout: float = 12.0,
) -> Any:
    row = await harness.match_row(match_id=match_id)
    if row is None or row["status"] != "live":
        return row
    try:
        board = await _match_board(harness, thread_id)
        actor = _actor_user(harness, board, users)
        await _forfeit(actor, thread_id)
    except AssertionError:
        pass
    row = await harness.match_row(match_id=match_id)
    if row is not None and row["status"] != "live":
        return row
    for user in users:
        loc = harness.bot.sessions.location_of(user.id)
        if loc is None:
            continue
        try:
            await _forfeit(user, thread_id)
        except AssertionError:
            continue
        row = await harness.match_row(match_id=match_id)
        if row is not None and row["status"] != "live":
            return row
    return await _wait_finished(harness, match_id, timeout=timeout)


async def _player_results(harness: BotHarness, match_id: int) -> dict[int, str]:
    rows = await harness.db.fetch(
        "SELECT user_id, result FROM match_players "
        "WHERE match_id = $1 AND user_id IS NOT NULL",
        match_id,
    )
    return {int(r["user_id"]): r["result"] for r in rows}


async def _open_replay(
    user: FakeUser, code: str, channel: int
) -> tuple[dict[str, Any], str]:
    result = await user.slash(
        "strife", subcommand="replay", match=code, channel=channel
    )
    payloads = [p for p in (result.message, *result.followups, *user.ephemerals()) if p]
    blob = "\n".join(text(p) for p in payloads)
    view = payloads[-1] if payloads else None
    if view is None:
        raise AssertionError(f"replay produced no view:\n{blob}")
    current = user.harness.discord.get_message(int(view["id"])) or view
    return current, blob + "\n" + text(current)


def _private_blob(user: FakeUser) -> str:
    return "\n".join(text(m) for m in (*user.dms(), *user.ephemerals()))


def _spyfall_spy_and_location(
    users: list[FakeUser],
) -> tuple[FakeUser, str]:
    spy = None
    location = None
    for user in users:
        blob = _private_blob(user)
        if "the spy" in blob.lower() and "secret location" not in blob.lower():
            spy = user
            continue
        match = re.search(r"Secret location:\s*\*\*(.+?)\*\*", blob)
        if match:
            location = match.group(1).strip()
    if spy is None or location is None:
        raise AssertionError(
            "spy/location not in DMs:\n"
            + "\n".join(f"{u.name}: {_private_blob(u)}" for u in users)
        )
    return spy, location


async def _wait_spyfall_secrets(
    harness: BotHarness, users: list[FakeUser]
) -> tuple[FakeUser, str]:
    def _ready() -> bool:
        try:
            _spyfall_spy_and_location(users)
        except AssertionError:
            return False
        return True

    await harness.wait_for(_ready, timeout=8.0, message="spyfall DMs never arrived")
    return _spyfall_spy_and_location(users)


async def _start_coup(
    harness: BotHarness, joiners: list[FakeUser]
) -> tuple[Any, dict[str, Any], Any]:
    thread = await start_match(harness, "coup", creator=harness.alice, joiners=joiners)
    board = await _wait_source(harness, thread.id, "submit_action")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    return thread, board, row


async def _start_spyfall(
    harness: BotHarness, joiners: list[FakeUser], *, bots: int = 0
) -> tuple[Any, dict[str, Any], Any]:
    thread = await start_match(
        harness,
        "spyfall",
        creator=harness.alice,
        joiners=joiners,
        bots=bots,
    )
    board = await _wait_source(harness, thread.id, "pass", "accuse")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    return thread, board, row


def _game(harness: BotHarness, thread_id: int):
    session = harness.bot.sessions.get_game(int(thread_id))
    if session is None:
        raise AssertionError(f"no live session for thread {thread_id}")
    return session.game


def _seat_user(seats: dict[int, int], users: list[FakeUser], seat: int) -> FakeUser:
    for user in users:
        if seats.get(user.id) == seat:
            return user
    raise AssertionError(f"no user for seat {seat}")


async def _lose_card(user: FakeUser, board: dict[str, Any], *, index: int = 0) -> None:
    payload = user.harness.discord.get_message(int(board["id"])) or board
    if not _has_source(payload, "lose_influence_open"):
        return
    before = len(user.ephemerals())
    await user.click(payload, source="lose_influence_open")
    await user.harness.wait_for(
        lambda: len(user.ephemerals()) > before,
        message="lose-influence query never opened",
    )
    ephemeral = user.ephemerals()[-1]
    sel = _select_enabled(ephemeral, "lose_influence_select")
    if sel is None:
        raise AssertionError(f"no lose_influence_select:\n{describe(ephemeral)}")
    value = sel.options[index][1] if index < len(sel.options) else sel.options[0][1]
    await user.select(ephemeral, [value], custom_id=sel.custom_id)


async def _farm_coup_coins(
    harness: BotHarness,
    thread_id: int,
    users: list[FakeUser],
    seats: dict[int, int],
    match_id: int,
    min_coins: int,
) -> dict[str, Any]:
    payload = await _match_board(harness, thread_id)
    for _ in range(12):
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            return payload
        payload = await _wait_source(harness, thread_id, "submit_action")
        actor = _actor_user(harness, payload, users)
        game = _game(harness, thread_id)
        if game.coins[seats[actor.id]] >= min_coins:
            return payload
        await _submit_action(actor, payload, "tax")
        payload = await _wait_source(harness, thread_id, "challenge", "submit_action")
        if _has_source(payload, "challenge"):
            await _respond_window(users, payload, actor)
            payload = await _wait_source(
                harness,
                thread_id,
                "lose_influence_open",
                "submit_action",
            )
            if _has_source(payload, "lose_influence_open"):
                loser_id = _game(harness, thread_id).current_loser
                if loser_id is not None:
                    await _lose_card(_seat_user(seats, users, loser_id), payload)
    return await _match_board(harness, thread_id)


async def _keep_exchange(
    user: FakeUser, board: dict[str, Any], *, count: int | None = None
) -> None:
    payload = user.harness.discord.get_message(int(board["id"])) or board
    before = len(user.ephemerals())
    await user.click(payload, source="exchange_open")
    await user.harness.wait_for(
        lambda: len(user.ephemerals()) > before,
        message="exchange query never opened",
    )
    ephemeral = user.ephemerals()[-1]
    sel = _select_enabled(ephemeral, "keep")
    if sel is None:
        raise AssertionError(f"no keep select:\n{describe(ephemeral)}")
    n = count if count is not None else sel.min_values
    values = [opt[1] for opt in sel.options[:n]]
    await user.select(ephemeral, values, custom_id=sel.custom_id)
    ephemeral = user.harness.discord.get_message(int(ephemeral["id"])) or ephemeral
    await user.click(ephemeral, source="exchange_select")


# ---------------------------------------------------------------------------
# Coup
# ---------------------------------------------------------------------------


async def test_coup_income_and_foreign_aid_unblocked_then_duke_block(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob)
    thread, board, row = await _start_coup(harness, [harness.bob])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    actor = _actor_user(harness, board, users)
    game = _game(harness, thread.id)
    before = game.coins[seats[actor.id]]

    await _submit_action(actor, board, "income")
    board = await _wait_source(harness, thread.id, "submit_action")
    game = _game(harness, thread.id)
    assert game.coins[seats[actor.id]] == before + 1
    blob = _thread_blob(harness, thread.id)
    assert "income" in blob.lower()

    actor = _actor_user(harness, board, users)
    before = game.coins[seats[actor.id]]
    await _submit_action(actor, board, "foreign_aid")
    board = await _wait_source(harness, thread.id, "block_duke", "pass")
    await _respond_window(users, board, actor)
    board = await _wait_source(harness, thread.id, "submit_action")
    game = _game(harness, thread.id)
    assert game.coins[seats[actor.id]] == before + 2

    actor = _actor_user(harness, board, users)
    before = game.coins[seats[actor.id]]
    blocker = _other(users, actor)
    await _submit_action(actor, board, "foreign_aid")
    board = await _wait_source(harness, thread.id, "block_duke")
    await _respond_window(users, board, actor, block=(blocker, "block_duke"))
    board = await _wait_source(harness, thread.id, "challenge", "submit_action")
    if _has_source(board, "challenge"):
        await _respond_window(users, board, blocker)
        board = await _wait_source(harness, thread.id, "submit_action")
    game = _game(harness, thread.id)
    assert game.coins[seats[actor.id]] == before
    assert (
        "block" in _thread_blob(harness, thread.id).lower()
        or game.current_block_claim is None
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_coup_duke_block_challenge_truthful(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob)
    for _attempt in range(8):
        thread, board, row = await _start_coup(harness, [harness.bob])
        match_id = int(row["id"])
        hands = await _peek_all(users, board)
        actor = _actor_user(harness, board, users)
        blocker = _other(users, actor)
        if "duke" not in hands[blocker.id]:
            await _forfeit_until_done(harness, thread.id, users, match_id)
            continue
        await _submit_action(actor, board, "foreign_aid")
        board = await _wait_source(harness, thread.id, "block_duke")
        await _respond_window(users, board, actor, block=(blocker, "block_duke"))
        board = await _wait_source(harness, thread.id, "challenge")
        await _respond_window(users, board, blocker, challenge=actor)
        board = await _wait_source(
            harness, thread.id, "lose_influence_open", "submit_action"
        )
        blob = _thread_blob(harness, thread.id)
        assert "proved" in blob.lower()
        if _has_source(board, "lose_influence_open"):
            await _lose_card(actor, board)
        live = await harness.match_row(match_id=match_id)
        assert live is not None
        return
    raise AssertionError("never dealt a duke to the foreign-aid blocker")


async def test_coup_duke_block_challenge_bluff(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob)
    for _attempt in range(8):
        thread, board, row = await _start_coup(harness, [harness.bob])
        match_id = int(row["id"])
        seats = await harness.player_seats(match_id)
        hands = await _peek_all(users, board)
        actor = _actor_user(harness, board, users)
        blocker = _other(users, actor)
        if "duke" in hands[blocker.id]:
            await _forfeit_until_done(harness, thread.id, users, match_id)
            continue
        game = _game(harness, thread.id)
        before = game.coins[seats[actor.id]]
        await _submit_action(actor, board, "foreign_aid")
        board = await _wait_source(harness, thread.id, "block_duke")
        await _respond_window(users, board, actor, block=(blocker, "block_duke"))
        board = await _wait_source(harness, thread.id, "challenge")
        await _respond_window(users, board, blocker, challenge=actor)
        board = await _wait_source(
            harness, thread.id, "lose_influence_open", "submit_action"
        )
        blob = _thread_blob(harness, thread.id)
        assert "lied" in blob.lower()
        if _has_source(board, "lose_influence_open"):
            await _lose_card(blocker, board)
        board = await _wait_source(harness, thread.id, "submit_action")
        game = _game(harness, thread.id)
        if seats[actor.id] in game.alive:
            assert game.coins[seats[actor.id]] == before + 2
        live = await harness.match_row(match_id=match_id)
        assert live is not None
        return
    raise AssertionError("never dealt a non-duke foreign-aid blocker")


async def test_coup_tax_challenge_truthful_and_bluff(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob)
    seen_proved = False
    seen_lied = False
    for _attempt in range(8):
        thread, board, row = await _start_coup(harness, [harness.bob])
        match_id = int(row["id"])
        hands = await _peek_all(users, board)
        actor = _actor_user(harness, board, users)
        challenger = _other(users, actor)
        had_duke = "duke" in hands[actor.id]
        await _submit_action(actor, board, "tax")
        board = await _wait_source(harness, thread.id, "challenge")
        await _respond_window(users, board, actor, challenge=challenger)
        board = await _wait_source(
            harness, thread.id, "lose_influence_open", "submit_action"
        )
        blob = _thread_blob(harness, thread.id)
        if had_duke:
            assert "proved" in blob.lower()
            seen_proved = True
            loser = challenger
        else:
            assert "lied" in blob.lower()
            seen_lied = True
            loser = actor
        if _has_source(board, "lose_influence_open"):
            await _lose_card(loser, board)
            board = await _wait_source(harness, thread.id, "submit_action")
        live = await harness.match_row(match_id=match_id)
        if live is not None and live["status"] == "live":
            await _forfeit_until_done(harness, thread.id, users, match_id)
        if seen_proved and seen_lied:
            return
    raise AssertionError(
        f"never saw both tax challenge outcomes (proved={seen_proved} lied={seen_lied})"
    )


async def test_coup_steal_captain_ambassador_blocks_and_challenge(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob)
    thread, board, row = await _start_coup(harness, [harness.bob])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)

    actor = _actor_user(harness, board, users)
    target = _other(users, actor)
    game = _game(harness, thread.id)
    actor_before = game.coins[seats[actor.id]]
    target_before = game.coins[seats[target.id]]
    await _submit_action(actor, board, "steal", target_seat=seats[target.id])
    board = await _wait_source(harness, thread.id, "challenge")
    await _respond_window(users, board, actor)
    board = await _wait_source(harness, thread.id, "block_captain", "submit_action")
    if _has_source(board, "block_captain"):
        await _respond_window(users, board, actor, block=(target, "block_captain"))
        board = await _wait_source(harness, thread.id, "challenge", "submit_action")
        if _has_source(board, "challenge"):
            await _respond_window(users, board, target)
            board = await _wait_source(harness, thread.id, "submit_action")
    game = _game(harness, thread.id)
    assert game.coins[seats[actor.id]] == actor_before
    assert game.coins[seats[target.id]] == target_before

    actor = _actor_user(harness, board, users)
    target = _other(users, actor)
    actor_before = game.coins[seats[actor.id]]
    await _submit_action(actor, board, "steal", target_seat=seats[target.id])
    board = await _wait_source(harness, thread.id, "challenge")
    await _respond_window(users, board, actor)
    board = await _wait_source(harness, thread.id, "block_ambassador", "submit_action")
    if _has_source(board, "block_ambassador"):
        await _respond_window(users, board, actor, block=(target, "block_ambassador"))
        board = await _wait_source(harness, thread.id, "challenge", "submit_action")
        if _has_source(board, "challenge"):
            await _respond_window(users, board, target)
            board = await _wait_source(harness, thread.id, "submit_action")
    game = _game(harness, thread.id)
    assert game.coins[seats[actor.id]] == actor_before

    hands = await _peek_all(users, board)
    actor = _actor_user(harness, board, users)
    challenger = _other(users, actor)
    had_captain = "captain" in hands[actor.id]
    await _submit_action(actor, board, "steal", target_seat=seats[challenger.id])
    board = await _wait_source(harness, thread.id, "challenge")
    await _respond_window(users, board, actor, challenge=challenger)
    board = await _wait_source(
        harness,
        thread.id,
        "lose_influence_open",
        "block_captain",
        "submit_action",
    )
    blob = _thread_blob(harness, thread.id)
    if had_captain:
        assert "proved" in blob.lower()
    else:
        assert "lied" in blob.lower()
    if _has_source(board, "lose_influence_open"):
        loser = challenger if had_captain else actor
        await _lose_card(loser, board)
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    assert live["status"] in {"live", *_FINISHED}


@pytest.mark.timeout(90)
async def test_coup_assassinate_contessa_block_challenge_and_refund(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob)
    saw_contessa = False
    saw_refund = False
    for _attempt in range(12):
        thread, board, row = await _start_coup(harness, [harness.bob])
        match_id = int(row["id"])
        seats = await harness.player_seats(match_id)
        board = await _farm_coup_coins(harness, thread.id, users, seats, match_id, 3)
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            continue
        actor = _actor_user(harness, board, users)
        target = _other(users, actor)
        game = _game(harness, thread.id)
        if game.coins[seats[actor.id]] < 3:
            await _forfeit_until_done(harness, thread.id, users, match_id)
            continue
        hands = await _peek_all(users, board)
        actor_cards = hands[actor.id]
        target_has_contessa = "contessa" in hands[target.id]
        actor_has_assassin = "assassin" in actor_cards

        if not saw_contessa and target_has_contessa:
            await _submit_action(
                actor, board, "assassinate", target_seat=seats[target.id]
            )
            board = await _wait_source(harness, thread.id, "challenge")
            await _respond_window(users, board, actor)
            board = await _wait_source(harness, thread.id, "block_contessa")
            await _respond_window(users, board, actor, block=(target, "block_contessa"))
            board = await _wait_source(harness, thread.id, "challenge")
            await _respond_window(users, board, target, challenge=actor)
            board = await _wait_source(
                harness, thread.id, "lose_influence_open", "submit_action"
            )
            blob = _thread_blob(harness, thread.id)
            assert "proved" in blob.lower()
            if _has_source(board, "lose_influence_open"):
                loser_seat = _game(harness, thread.id).current_loser
                if loser_seat is not None:
                    await _lose_card(_seat_user(seats, users, loser_seat), board)
            saw_contessa = True
        elif not saw_refund and not actor_has_assassin and len(actor_cards) >= 2:
            coins_before = game.coins[seats[actor.id]]
            await _submit_action(
                actor, board, "assassinate", target_seat=seats[target.id]
            )
            board = await _wait_source(harness, thread.id, "challenge")
            await _respond_window(users, board, actor, challenge=target)
            board = await _wait_source(harness, thread.id, "lose_influence_open")
            blob = _thread_blob(harness, thread.id)
            assert "lied" in blob.lower()
            await _lose_card(actor, board)
            board = await _wait_source(harness, thread.id, "submit_action")
            game = _game(harness, thread.id)
            assert seats[actor.id] in game.alive
            assert game.coins[seats[actor.id]] == coins_before
            saw_refund = True
        else:
            await _forfeit_until_done(harness, thread.id, users, match_id)
            continue

        live = await harness.match_row(match_id=match_id)
        if live is not None and live["status"] == "live":
            await _forfeit_until_done(harness, thread.id, users, match_id)
        if saw_contessa and saw_refund:
            return
    raise AssertionError(
        f"never hit both assassinate paths (contessa={saw_contessa} refund={saw_refund})"
    )


async def test_coup_assassinate_unblocked_removes_influence(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob)
    thread, board, row = await _start_coup(harness, [harness.bob])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    board = await _farm_coup_coins(harness, thread.id, users, seats, match_id, 3)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    actor = _actor_user(harness, board, users)
    target = _other(users, actor)
    game = _game(harness, thread.id)
    assert game.coins[seats[actor.id]] >= 3
    target_cards_before = len(game.hands[seats[target.id]])
    await _submit_action(actor, board, "assassinate", target_seat=seats[target.id])
    board = await _wait_source(harness, thread.id, "challenge")
    await _respond_window(users, board, actor)
    board = await _wait_source(harness, thread.id, "block_contessa")
    await _respond_window(users, board, actor)
    board = await _wait_source(
        harness, thread.id, "lose_influence_open", "submit_action"
    )
    if _has_source(board, "lose_influence_open"):
        await _lose_card(target, board)
    live = await harness.match_row(match_id=match_id)
    public = _thread_blob(harness, thread.id).lower()
    assert "assassin" in public
    if live is not None and live["status"] == "live":
        game = _game(harness, thread.id)
        assert len(game.hands[seats[target.id]]) < target_cards_before
    else:
        results = await _player_results(harness, match_id)
        assert results[actor.id] == "win"
        assert results[target.id] == "loss"


async def test_coup_foreign_aid_three_player_unblocked(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_coup(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    actor = _actor_user(harness, board, users)
    game = _game(harness, thread.id)
    before = game.coins[seats[actor.id]]
    await _submit_action(actor, board, "foreign_aid")
    board = await _wait_source(harness, thread.id, "block_duke")
    await _respond_window(users, board, actor)
    board = await _wait_source(harness, thread.id, "submit_action")
    game = _game(harness, thread.id)
    assert game.coins[seats[actor.id]] == before + 2
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_coup_exchange_keep_and_empty_keep_fallback(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob)
    thread, board, row = await _start_coup(harness, [harness.bob])
    match_id = int(row["id"])
    actor = _actor_user(harness, board, users)
    await _submit_action(actor, board, "exchange")
    board = await _wait_source(harness, thread.id, "challenge")
    await _respond_window(users, board, actor)
    board = await _wait_source(harness, thread.id, "exchange_open")
    wrong = _other(users, actor)
    before = len(wrong.ephemerals())
    await wrong.click(board, source="exchange_open")
    await harness.wait_for(
        lambda: len(wrong.ephemerals()) > before,
        message="wrong-seat exchange query never opened",
    )
    assert "cannot act" in text(wrong.ephemerals()[-1]).lower()

    before_ephem = len(actor.ephemerals())
    await actor.click(board, source="exchange_open")
    await harness.wait_for(
        lambda: len(actor.ephemerals()) > before_ephem,
        message="actor exchange query never opened",
    )
    ephemeral = actor.ephemerals()[-1]
    await actor.click(ephemeral, source="exchange_select")
    board = await _wait_source(harness, thread.id, "submit_action", "exchange_open")
    if _has_source(board, "exchange_open"):
        await _keep_exchange(actor, board)
        board = await _wait_source(harness, thread.id, "submit_action")
    blob = _thread_blob(harness, thread.id)
    assert "exchanged" in blob.lower()
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    game = _game(harness, thread.id)
    actor_seat = (await harness.player_seats(match_id))[actor.id]
    assert len(game.hands[actor_seat]) >= 1


async def test_coup_forced_coup_on_timeout_and_replay(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 2,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 30,
        },
        games={"coup": {"turn_timeout_seconds": 2}},
    )
    users = _humans(harness.alice, harness.bob)
    thread, board, row = await _start_coup(harness, [harness.bob])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)

    for _ in range(16):
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            break
        board = await _wait_source(harness, thread.id, "submit_action")
        actor = _actor_user(harness, board, users)
        game = _game(harness, thread.id)
        if game.coins[seats[actor.id]] >= 10:
            break
        await _submit_action(actor, board, "tax")
        board = await _wait_source(harness, thread.id, "challenge", "submit_action")
        if _has_source(board, "challenge"):
            await _respond_window(users, board, actor)
            board = await _wait_source(
                harness, thread.id, "lose_influence_open", "submit_action"
            )
            if _has_source(board, "lose_influence_open"):
                loser_seat = _game(harness, thread.id).current_loser
                if loser_seat is not None:
                    await _lose_card(_seat_user(seats, users, loser_seat), board)

    board = await _wait_source(harness, thread.id, "submit_action")
    actor = _actor_user(harness, board, users)
    game = _game(harness, thread.id)
    assert game.coins[seats[actor.id]] >= 10
    action_sel = _select_enabled(board, "action")
    assert action_sel is not None
    assert [value for _label, value in action_sel.options] == ["coup"]
    target = _other(users, actor)
    await _submit_action(actor, board, "coup", target_seat=seats[target.id])
    board = await _wait_source(
        harness, thread.id, "lose_influence_open", "submit_action", timeout=10.0
    )
    blob = _thread_blob(harness, thread.id)
    assert "coup" in blob.lower()
    if _has_source(board, "lose_influence_open"):
        loser_seat = _game(harness, thread.id).current_loser
        if loser_seat is not None:
            await _lose_card(_seat_user(seats, users, loser_seat), board)

    live = await harness.match_row(match_id=match_id)
    if live is not None and live["status"] == "live":
        live = await _forfeit_until_done(harness, thread.id, users, match_id)
    assert live is not None
    assert live["status"] in _FINISHED
    view, replay_blob = await _open_replay(
        harness.alice, live["code"], harness.games_channel_id
    )
    assert harness.shows(replay_blob, "replay.action_label") or "Action " in replay_blob
    if any(b.source == "next" and not b.disabled for b in buttons(view)):
        await harness.alice.click(view, source="next")
        view = harness.discord.get_message(int(view["id"])) or view
        assert "Action " in text(view) or any(buttons(view))


@pytest.mark.timeout(70)
async def test_coup_turn_timeout_skips_and_takes_a_coin(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 1,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 20,
            "turn_timeout_consequence": "skip",
        },
        games={
            "coup": {
                "turn_timeout_seconds": 1,
                "turn_timeout_consequence": "skip",
            }
        },
    )
    users = _humans(harness.alice, harness.bob)
    thread, board, row = await _start_coup(harness, [harness.bob])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    actor = _actor_user(harness, board, users)
    game = _game(harness, thread.id)
    before = game.coins[seats[actor.id]]
    assert before > 0

    async def _advanced() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            return True
        payload = harness.discord.get_message(
            int((await _match_board(harness, thread.id))["id"])
        )
        if payload is None:
            return False
        try:
            nxt = _actor_user(harness, payload, users)
        except AssertionError:
            return False
        return nxt.id != actor.id

    await harness.wait_for(_advanced, timeout=36.0, message="turn skip never advanced")
    game = _game(harness, thread.id)
    assert game.coins[seats[actor.id]] == before - 1
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    nxt = _actor_user(harness, await _match_board(harness, thread.id), users)
    assert nxt.id != actor.id


async def test_coup_challenge_window_timeout_lets_tax_through(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 12,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 40,
        },
        games={"coup": {"turn_timeout_seconds": 12}},
    )
    users = _humans(harness.alice, harness.bob)
    thread, board, row = await _start_coup(harness, [harness.bob])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    actor = _actor_user(harness, board, users)
    game = _game(harness, thread.id)
    before = game.coins[seats[actor.id]]
    await _submit_action(actor, board, "tax")
    await _wait_source(harness, thread.id, "challenge")

    async def _resolved() -> bool:
        payload = await _match_board(harness, thread.id)
        return _has_source(payload, "submit_action")

    await harness.wait_for(
        _resolved, timeout=14.0, message="challenge timeout never closed"
    )
    game = _game(harness, thread.id)
    if seats[actor.id] in game.alive:
        assert game.coins[seats[actor.id]] == before + 3
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


async def test_coup_submit_without_action_or_target_and_query_guards(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_coup(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    actor = _actor_user(harness, board, users)
    game = _game(harness, thread.id)
    coins_before = dict(game.coins)
    await actor.click(board, source="submit_action")
    board = await _wait_source(harness, thread.id, "submit_action")
    game = _game(harness, thread.id)
    assert game.coins == coins_before
    assert game.current == seats[actor.id]

    await _submit_action(actor, board, "steal")
    board = await _wait_source(harness, thread.id, "submit_action", "challenge")
    game = _game(harness, thread.id)
    if _has_source(board, "submit_action") and not _has_source(board, "challenge"):
        assert game.coins == coins_before
        assert game.current == seats[actor.id]
        await _submit_action(actor, board, "income")
    else:
        await _respond_window(users, board, actor)
        board = await _wait_source(harness, thread.id, "block_captain", "submit_action")
        if _has_source(board, "pass"):
            await _respond_window(users, board, actor)

    eve = await harness.eve.click(await _match_board(harness, thread.id), source="peek")
    eve_blob = _ix_blob(harness.eve, eve).lower()
    assert (
        harness.shows(_ix_blob(harness.eve, eve), "errors.not_a_player")
        or harness.shows(_ix_blob(harness.eve, eve), "common.cannot_act")
        or "not a player" in eve_blob
        or "cannot act" in eve_blob
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert seats[actor.id] in _game(harness, thread.id).alive


async def test_coup_lose_influence_choice_elimination_and_empty_peek(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_coup(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)

    eliminated: FakeUser | None = None
    saw_choice = False
    for _ in range(16):
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            break
        game = _game(harness, thread.id)
        dead = [u for u in users if seats[u.id] not in game.alive]
        if dead:
            eliminated = dead[0]
            break
        board = await _wait_source(
            harness,
            thread.id,
            "submit_action",
            "lose_influence_open",
            timeout=10.0,
        )
        game = _game(harness, thread.id)
        dead = [u for u in users if seats[u.id] not in game.alive]
        if dead:
            eliminated = dead[0]
            break
        if _has_source(board, "lose_influence_open"):
            loser_seat = game.current_loser
            if loser_seat is None:
                break
            loser = _seat_user(seats, users, loser_seat)
            wrong = _other(users, loser)
            wrong_before = len(wrong.ephemerals())
            await wrong.click(board, source="lose_influence_open")
            await harness.wait_for(
                lambda n=wrong_before, u=wrong: len(u.ephemerals()) > n,
                message="wrong-seat lose-influence query never opened",
            )
            assert "cannot act" in text(wrong.ephemerals()[-1]).lower()
            await _lose_card(loser, board, index=0)
            saw_choice = True
            continue
        actor = _actor_user(harness, board, users)
        if game.coins[seats[actor.id]] >= 10:
            target = next(u for u in _others(users, actor) if seats[u.id] in game.alive)
            await _submit_action(actor, board, "coup", target_seat=seats[target.id])
            continue
        await _submit_action(actor, board, "tax")
        board = await _wait_source(
            harness, thread.id, "challenge", "lose_influence_open", "submit_action"
        )
        if _has_source(board, "challenge"):
            await _respond_window(
                users, board, actor, challenge=_others(users, actor)[0]
            )

    assert eliminated is not None, "never eliminated a seat via influence loss"
    assert saw_choice, "never chose a card in a 2-influence lose window"
    board = await _match_board(harness, thread.id)
    peek = await _peek_roles(eliminated, board)
    assert peek == []
    blob = text(eliminated.ephemerals()[-1]).lower()
    assert "no active" in blob or "cards" in blob
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    forfeit_blob = await _forfeit(eliminated, thread.id)
    assert harness.shows(forfeit_blob, "match.forfeited")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    remaining = [u for u in users if u.id != eliminated.id]
    finished = await _forfeit_until_done(harness, thread.id, remaining, match_id)
    assert finished["status"] in _FINISHED
    results = await _player_results(harness, match_id)
    assert results[eliminated.id] == "loss"


async def test_coup_forfeit_mid_steal_still_resolves(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob)
    thread, board, row = await _start_coup(harness, [harness.bob])
    match_id = int(row["id"])
    actor = _actor_user(harness, board, users)
    target = _other(users, actor)
    await _submit_action(actor, board, "steal")
    await _wait_source(harness, thread.id, "challenge")
    blob = await _forfeit(target, thread.id)
    assert harness.shows(blob, "match.forfeited")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] in _FINISHED
    results = await _player_results(harness, match_id)
    assert results[actor.id] == "win"
    assert results[target.id] == "loss"
    public = _thread_blob(harness, thread.id).lower()
    assert "stole" in public or "won" in public


async def test_coup_double_challenge_lowest_seat_wins(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_coup(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    actor = _actor_user(harness, board, users)
    challengers = _others(users, actor)
    hands = await _peek_all(users, board)
    had_duke = "duke" in hands[actor.id]
    lowest = min(seats[c.id] for c in challengers)
    await _submit_action(actor, board, "tax")
    board = await _wait_source(harness, thread.id, "challenge")
    for challenger in challengers:
        payload = harness.discord.get_message(int(board["id"])) or board
        await challenger.click(payload, source="challenge")
    board = await _wait_source(
        harness, thread.id, "lose_influence_open", "submit_action"
    )
    game = _game(harness, thread.id)
    if _has_source(board, "lose_influence_open"):
        loser_seat = game.current_loser
        assert loser_seat is not None
        if had_duke:
            assert loser_seat == lowest
        else:
            assert loser_seat == seats[actor.id]
        await _lose_card(_seat_user(seats, users, loser_seat), board)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert len(_game(harness, thread.id).alive) >= 2


async def test_coup_bot_takes_its_turn(harness: BotHarness) -> None:
    thread = await start_match(harness, "coup", creator=harness.alice, bots=1)
    board = await _wait_source(harness, thread.id, "submit_action", "peek")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _bot_moved() -> bool:
        moves = await harness.moves(match_id)
        seats = await harness.player_seats(match_id)
        alice_seat = seats.get(harness.alice.id)
        return any(
            m["actor_seat"] is not None
            and m["actor_seat"] != alice_seat
            and m["kind"] != "system"
            for m in moves
        )

    if _has_source(board, "submit_action"):
        lead = text(board)
        cut = lead.find("to act")
        if cut >= 0 and harness.alice.mention in lead[:cut]:
            await _submit_action(harness.alice, board, "income")
    await harness.wait_for(_bot_moved, timeout=10.0, message="bot never acted")
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    assert live["status"] in {"live", *_FINISHED}


# ---------------------------------------------------------------------------
# Spyfall
# ---------------------------------------------------------------------------


async def test_spyfall_spy_guesses_location_correctly_and_replay(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    spy, location = await _wait_spyfall_secrets(harness, users)
    board = await _match_board(harness, thread.id)
    before = len(spy.ephemerals())
    await spy.click(board, source="peek")
    await harness.wait_for(
        lambda: len(spy.ephemerals()) > before, message="spy peek never opened"
    )
    peek_blob = text(spy.ephemerals()[-1]).lower()
    assert "spy" in peek_blob
    assert "secret location" not in peek_blob
    await spy.click(board, source="guess_location")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = await _match_board(harness, thread.id)
    await _select_source(spy, board, "location", [location])
    board = harness.discord.get_message(int(board["id"])) or board
    await spy.click(board, source="guess_location")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] == "completed"
    results = await _player_results(harness, match_id)
    assert results[spy.id] == "win"
    for villager in _others(users, spy):
        assert results[villager.id] == "loss"
    public = _thread_blob(harness, thread.id)
    assert location in public
    assert "spy" in public.lower()
    view, replay_blob = await _open_replay(
        harness.alice, finished["code"], harness.games_channel_id
    )
    assert location in replay_blob or location in text(view)
    assert spy.mention in replay_blob or "Spy" in replay_blob
    if any(b.source == "next" and not b.disabled for b in buttons(view)):
        await harness.alice.click(view, source="next")
        view = harness.discord.get_message(int(view["id"])) or view
        assert location in text(view) or "Spy" in text(view) or "Round" in text(view)


async def test_spyfall_spy_guesses_wrong_villagers_win(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    spy, location = await _wait_spyfall_secrets(harness, users)
    wrong = next(loc for loc in _SPYFALL_LOCATIONS if loc != location)
    villager = _others(users, spy)[0]
    await villager.click(board, source="guess_location")
    board = await _match_board(harness, thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    await _select_source(spy, board, "location", [wrong])
    board = harness.discord.get_message(int(board["id"])) or board
    await spy.click(board, source="guess_location")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] == "completed"
    results = await _player_results(harness, match_id)
    assert results[spy.id] == "loss"
    for villager in _others(users, spy):
        assert results[villager.id] == "win"
    public = _thread_blob(harness, thread.id)
    assert location in public
    assert wrong in public or "wrong" in public.lower()


async def test_spyfall_unanimous_guilty_on_spy_villagers_win(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    spy, _location = await _wait_spyfall_secrets(harness, users)
    accuser = _others(users, spy)[0]
    await _select_source(accuser, board, "target", [str(seats[spy.id])])
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="accuse")
    board = await _wait_source(harness, thread.id, "vote_guilty")
    denied = await spy.click(board, source="vote_guilty")
    denied_blob = _ix_blob(spy, denied).lower()
    assert (
        harness.shows(_ix_blob(spy, denied), "common.cannot_act")
        or "cannot act" in denied_blob
        or "not allowed" in denied_blob
    )
    for voter in _others(users, spy):
        payload = harness.discord.get_message(int(board["id"])) or board
        await voter.click(payload, source="vote_guilty")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] == "completed"
    results = await _player_results(harness, match_id)
    assert results[spy.id] == "loss"
    for villager in _others(users, spy):
        assert results[villager.id] == "win"
    assert "spy" in _thread_blob(harness, thread.id).lower()
    view, replay_blob = await _open_replay(
        harness.alice, finished["code"], harness.games_channel_id
    )
    assert spy.mention in replay_blob or "Spy" in replay_blob
    found_vote_frame = False
    for _ in range(8):
        view = harness.discord.get_message(int(view["id"])) or view
        blob = text(view)
        if "vote" in blob.lower() or "accusation" in blob.lower() or "Guilty" in blob:
            found_vote_frame = True
            break
        nxt = next(
            (b for b in buttons(view) if b.source == "next" and not b.disabled),
            None,
        )
        if nxt is None:
            break
        await harness.alice.click(view, source="next")
    assert found_vote_frame, text(view)


async def test_spyfall_unanimous_guilty_on_innocent_spy_wins(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    spy, _location = await _wait_spyfall_secrets(harness, users)
    accused = _others(users, spy)[0]
    accuser = spy if spy.id != accused.id else _others(users, accused)[0]
    await _select_source(accuser, board, "target", [str(seats[accused.id])])
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="accuse")
    board = await _wait_source(harness, thread.id, "vote_guilty")
    for voter in _others(users, accused):
        payload = harness.discord.get_message(int(board["id"])) or board
        await voter.click(payload, source="vote_guilty")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] == "completed"
    results = await _player_results(harness, match_id)
    assert results[spy.id] == "win"
    assert results[accused.id] == "loss"
    public = _thread_blob(harness, thread.id).lower()
    assert "innocent" in public or spy.mention.lower() in public


async def test_spyfall_failed_vote_blocks_second_accusation_from_same_player(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    _spy, _location = await _wait_spyfall_secrets(harness, users)
    accuser = users[0]
    accused = _other(users, accuser)
    await _select_source(accuser, board, "target", [str(seats[accused.id])])
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="accuse")
    board = await _wait_source(harness, thread.id, "vote_innocent")
    first_voter = True
    for voter in _others(users, accused):
        payload = harness.discord.get_message(int(board["id"])) or board
        source = "vote_guilty" if first_voter else "vote_innocent"
        first_voter = False
        await voter.click(payload, source=source)
    board = await _wait_source(harness, thread.id, "accuse")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    game = _game(harness, thread.id)
    assert game.accused_player is None
    before_turn = game.turn
    other_target = next(u for u in users if u.id not in {accuser.id, accused.id})
    await _select_source(accuser, board, "target", [str(seats[other_target.id])])
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="accuse")
    board = await _wait_source(harness, thread.id, "accuse", "vote_guilty")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    game = _game(harness, thread.id)
    assert game.accused_player is None
    assert game.turn == before_turn
    assert _has_source(board, "accuse")
    blob = _thread_blob(harness, thread.id).lower()
    assert "failed" in blob or "guilty" in blob


async def test_spyfall_pass_advances_round(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, _row = await _start_spyfall(harness, [harness.bob, harness.carol])
    game = _game(harness, thread.id)
    before = game.turn
    for user in users:
        payload = harness.discord.get_message(int(board["id"])) or board
        live = await harness.match_row(thread_id=thread.id)
        if live is None or live["status"] != "live":
            break
        if _has_source(payload, "pass"):
            try:
                await user.click(payload, source="pass")
            except AssertionError:
                continue
    await harness.wait_for(
        lambda: _game(harness, thread.id).turn == before + 1,
        timeout=8.0,
        message="pass round never advanced turn",
    )
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"


async def test_spyfall_discussion_timeouts_award_spy(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 1,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 20,
        },
        games={"spyfall": {"turn_timeout_seconds": 1}},
    )
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, _board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    spy, location = await _wait_spyfall_secrets(harness, users)
    finished = await _wait_finished(harness, match_id, timeout=12.0)
    assert finished["status"] == "completed"
    results = await _player_results(harness, match_id)
    assert results[spy.id] == "win"
    for villager in _others(users, spy):
        assert results[villager.id] == "loss"
    public = _thread_blob(harness, thread.id).lower()
    assert "spy" in public
    assert location.lower() in public or "limit" in public or "timer" in public


async def test_spyfall_spy_forfeit_villagers_win(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, _board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    spy, _location = await _wait_spyfall_secrets(harness, users)
    blob = await _forfeit(spy, thread.id)
    assert harness.shows(blob, "match.forfeited")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] in _FINISHED
    results = await _player_results(harness, match_id)
    assert results[spy.id] == "loss"
    for villager in _others(users, spy):
        assert results[villager.id] == "win"


async def test_spyfall_last_villager_forfeit_spy_wins(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, _board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    spy, _location = await _wait_spyfall_secrets(harness, users)
    villagers = _others(users, spy)
    blob = await _forfeit(villagers[0], thread.id)
    assert harness.shows(blob, "match.forfeited")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    await _forfeit(villagers[1], thread.id)
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] in _FINISHED
    results = await _player_results(harness, match_id)
    assert results[spy.id] == "win"
    assert results[villagers[0].id] == "loss"
    assert results[villagers[1].id] == "loss"


async def test_spyfall_accused_forfeit_cancels_vote(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    spy, _location = await _wait_spyfall_secrets(harness, users)
    accused = _others(users, spy)[0]
    accuser = spy
    await _select_source(accuser, board, "target", [str(seats[accused.id])])
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="accuse")
    board = await _wait_source(harness, thread.id, "vote_guilty")
    blob = await _forfeit(accused, thread.id)
    assert harness.shows(blob, "match.forfeited")
    remaining = [u for u in users if u.id != accused.id]
    for voter in remaining:
        payload = harness.discord.get_message(int(board["id"])) or board
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            break
        if _has_source(payload, "vote_innocent"):
            await voter.click(payload, source="vote_innocent")
    board = await _wait_source(harness, thread.id, "accuse", timeout=10.0)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    game = _game(harness, thread.id)
    assert game.accused_player is None
    assert seats[accused.id] not in game.alive
    assert _has_source(board, "accuse")


async def test_spyfall_accuser_forfeit_cancels_vote(harness: BotHarness) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    _spy, _location = await _wait_spyfall_secrets(harness, users)
    accuser = users[0]
    accused = _other(users, accuser)
    await _select_source(accuser, board, "target", [str(seats[accused.id])])
    board = harness.discord.get_message(int(board["id"])) or board
    await accuser.click(board, source="accuse")
    await _wait_source(harness, thread.id, "vote_guilty")
    await _forfeit(accuser, thread.id)
    remaining_voter = next(u for u in users if u.id not in {accuser.id, accused.id})
    board = await _match_board(harness, thread.id)
    if _has_source(board, "vote_innocent"):
        await remaining_voter.click(board, source="vote_innocent")
    board = await _wait_source(harness, thread.id, "accuse", timeout=10.0)
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    if live["status"] == "live":
        game = _game(harness, thread.id)
        assert game.accused_player is None
        assert _has_source(board, "accuse")


async def test_spyfall_accuse_self_and_missing_target_stay_in_discussion(
    harness: BotHarness,
) -> None:
    users = _humans(harness.alice, harness.bob, harness.carol)
    thread, board, row = await _start_spyfall(harness, [harness.bob, harness.carol])
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    actor = users[0]
    await actor.click(board, source="accuse")
    board = await _wait_source(harness, thread.id, "accuse")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    assert _has_source(board, "accuse")
    assert not _has_source(board, "vote_guilty")

    await _select_source(actor, board, "target", [str(seats[actor.id])])
    board = harness.discord.get_message(int(board["id"])) or board
    await actor.click(board, source="accuse")
    board = await _wait_source(harness, thread.id, "accuse")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    game = _game(harness, thread.id)
    assert game.accused_player is None
    assert _has_source(board, "accuse")

    villager_or_spy = users[1]
    await villager_or_spy.click(board, source="guess_location")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    peek = await villager_or_spy.click(board, source="peek")
    peek_blob = _ix_blob(villager_or_spy, peek)
    assert "spy" in peek_blob.lower() or "location" in peek_blob.lower()
