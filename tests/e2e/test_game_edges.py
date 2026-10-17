"""Edge cases through Discord: bots, timeouts, forfeits, stale clicks, replays."""

from __future__ import annotations

from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    apply_lobby_settings,
    forfeit,
    live_game,
    open_settings,
    open_settings_tab,
    pass_window,
    start_match,
    submit_coup_action,
    wait_finished,
    wait_source,
)
from tests.harness.render import (
    all_public_text,
    buttons,
    describe,
    find_lobby,
    has_source,
    refresh_message,
    selects,
    text,
    walk_components,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

# --- file-local helpers (revision stale-clicks, bot seating, replay) ---


def _revision_custom_id(harness: BotHarness, message_id: int, source: str) -> str:
    stored = harness.discord.messages.get(int(message_id))
    if stored is None:
        raise AssertionError(f"no stored message {message_id}")
    frames = list(stored.revisions or []) + [stored.payload]
    for frame in frames:
        for button in buttons(frame):
            if button.source == source and button.custom_id:
                return button.custom_id
    raise AssertionError(f"no revision custom_id for source={source!r}")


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


async def _step_replay(user: FakeUser, view: dict[str, Any]) -> dict[str, Any]:
    payload = user.harness.discord.get_message(int(view["id"])) or view
    nxt = next(
        (
            b
            for b in buttons(payload)
            if b.source == "next" and not b.disabled and b.custom_id
        ),
        None,
    )
    if nxt is None:
        return payload
    await user.click(payload, source="next")
    return user.harness.discord.get_message(int(payload["id"])) or payload


async def _add_bots_at(
    creator: FakeUser, lobby: dict[str, Any], difficulty: str, count: int
) -> dict[str, Any]:
    view = await open_settings(creator, lobby)
    view = await open_settings_tab(creator, view, "general")
    for _ in range(count):
        view = creator.harness.discord.get_message(int(view["id"])) or view
        bot_select = next(
            (
                sel
                for sel in selects(view)
                if sel.source == "bot_add" and not sel.disabled
            ),
            None,
        )
        if bot_select is None:
            raise AssertionError(f"no bot_add select:\n{describe(view)}")
        values = {value for _label, value in bot_select.options}
        if difficulty not in values:
            raise AssertionError(f"difficulty {difficulty!r} not in {sorted(values)}")
        await creator.select(view, [difficulty], source="bot_add")
    return refresh_message(creator.harness, lobby)


async def _start_with_bots(
    harness: BotHarness,
    game_key: str,
    *,
    difficulty: str,
    n_bots: int,
    settings: dict[str, Any] | None = None,
) -> Any:
    channel_id = harness.games_channel_id
    before = {
        ch.id
        for ch in harness.discord.channels.values()
        if ch.parent_id == channel_id and ch.type in (10, 11, 12)
    }
    await harness.alice.slash("play", game=game_key, channel=channel_id)
    await harness.wait_for(
        lambda: any(
            b.source == "join"
            for m in harness.discord.messages_in(channel_id)
            for b in buttons(m)
        ),
        timeout=8.0,
        message=f"lobby for {game_key} missing",
    )
    lobby = find_lobby(harness, source="join", channel_id=channel_id)
    lobby = await _add_bots_at(harness.alice, lobby, difficulty, n_bots)
    if settings:
        lobby = await apply_lobby_settings(harness.alice, lobby, settings)
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    await harness.wait_for(
        lambda: any(
            ch.id not in before
            and ch.parent_id == channel_id
            and ch.type in (10, 11, 12)
            for ch in harness.discord.channels.values()
        ),
        timeout=12.0,
        message=f"{game_key} thread missing",
    )
    thread = harness.discord.newest_thread(channel_id)
    if thread is None:
        raise AssertionError(f"no thread for {game_key}")
    return thread


def _actor_from_mentions(
    harness: BotHarness, thread_id: int, users: list[FakeUser]
) -> FakeUser:
    session = harness.bot.sessions.get_game(int(thread_id))
    if session is not None:
        current = getattr(session.game, "current", None)
        if current is not None:
            uid = session.game.players[current].user_id
            for user in users:
                if user.id == uid:
                    return user
        alive = getattr(session.game, "alive", None)
        if alive:
            uid = session.game.players[min(alive)].user_id
            for user in users:
                if user.id == uid:
                    return user
    for message in reversed(harness.thread_messages(thread_id)):
        blob = text(message)
        marker = blob.find("to act")
        if marker < 0:
            marker = blob.find("to bid")
        if marker < 0:
            continue
        window = blob[:marker]
        for user in users:
            if user.mention in window:
                return user
    raise AssertionError(
        f"no current actor:\n{all_public_text(harness, thread_id)[-1500:]}"
    )


def _ld_board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    for message in reversed(harness.thread_messages(thread_id)):
        if any(b.source == "bid" for b in buttons(message)):
            return message
    raise AssertionError("no liar's dice bid board")


async def _ld_bid(user: FakeUser, thread_id: int, quantity: int, value: int) -> None:
    board = _ld_board(user.harness, thread_id)
    qty = next(s for s in selects(board) if s.source == "quantity" and s.options)
    val = next(s for s in selects(board) if s.source == "value" and s.options)
    q_opt = next(
        (v for lab, v in qty.options if v == str(quantity) or lab == str(quantity)),
        None,
    )
    v_opt = next(
        (v for lab, v in val.options if v == str(value) or lab.endswith(str(value))),
        None,
    )
    if q_opt is None or v_opt is None:
        raise AssertionError(f"bid {quantity}x{value} missing:\n{describe(board)}")
    await user.select(board, [q_opt], source="quantity")
    board = user.harness.discord.get_message(int(board["id"])) or board
    await user.select(board, [v_opt], source="value")
    board = user.harness.discord.get_message(int(board["id"])) or board
    await user.click(board, source="bid")


async def _set_int_setting(
    creator: FakeUser, lobby: dict[str, Any], needle: str, value: int
) -> None:
    view = await open_settings(creator, lobby)
    view = await open_settings_tab(creator, view, "rules")
    target = None
    for button in buttons(view):
        if button.disabled or not button.custom_id:
            continue
        label = (button.label or "").casefold()
        if needle in label and button.source == "opt_modal":
            target = button
            break
    assert target is not None, f"no int modal for {needle!r}:\n{describe(view)}"
    clicked = await creator.click(view, custom_id=target.custom_id)
    assert clicked.modal, f"{needle} did not open a modal"
    fields: dict[str, str] = {}
    for item in walk_components(clicked.modal.get("components") or []):
        cid = item.get("custom_id")
        if cid and int(item.get("type") or 0) == 4:
            fields[cid] = str(value)
    await creator.submit_modal(clicked, **fields)


async def _assert_replay_steps(
    user: FakeUser, code: str, *, step: bool = True
) -> dict[str, Any]:
    """Open *code*'s replay, check it starts on action 1, and step to action 2."""
    harness = user.harness
    view, blob = await _open_replay(user, code, harness.games_channel_id)
    assert code in blob
    assert harness.shows(blob, "replay.action_label", current=1), blob
    if not step:
        return view
    stepped = await _step_replay(user, view)
    stepped_blob = text(stepped)
    assert harness.shows(stepped_blob, "replay.action_label", current=2), stepped_blob
    return stepped


def _legal_chess_uci(harness: BotHarness, thread_id: int) -> str:
    session = harness.bot.sessions.get_game(int(thread_id))
    board = getattr(getattr(session, "game", None), "board", None)
    if board is None:
        raise AssertionError("chess board missing from session")
    legal = list(board.legal_moves)
    if not legal:
        raise AssertionError("no legal chess moves")
    return legal[0].uci()


# ---------------------------------------------------------------------------
# Spyfall / Mafia — bots act, then the table ends and replays
# ---------------------------------------------------------------------------


@pytest.mark.timeout(90)
async def test_spyfall_hard_bots_act_then_forfeit_replays(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 20,
            "turn_warning_seconds": 5,
            "play_hang_seconds": 40,
        },
        games={"spyfall": {"turn_timeout_seconds": 20}},
    )
    thread = await _start_with_bots(harness, "spyfall", difficulty="hard", n_bots=3)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    human_seats = set(seats.values())

    async def _bot_moved() -> bool:
        return any(
            m["kind"] == "game"
            and m["actor_seat"] is not None
            and m["actor_seat"] not in human_seats
            for m in await harness.moves(match_id)
        )

    await harness.wait_for(_bot_moved, timeout=12.0, message="spyfall bots never acted")
    blob = await forfeit(harness.alice, thread.id)
    finished = await wait_finished(harness, match_id)
    # Hard bots can end the round themselves just before the forfeit lands.
    if harness.shows(blob, "errors.game_ending"):
        assert finished["status"] == "completed"
    else:
        assert harness.shows(blob, "match.forfeited"), blob
        assert finished["status"] == "abandoned"
        results = await harness.player_results(match_id)
        assert results[harness.alice.id] == "loss"
    # Bot discussion moves may not add frames, so the replay can be a single one.
    await _assert_replay_steps(harness.alice, finished["code"], step=False)


async def _dealt_role(harness: BotHarness, match_id: int, user_id: int) -> str:
    async def _ready() -> bool:
        return any(
            move["source"] == "roles_assigned" for move in await harness.moves(match_id)
        )

    await harness.wait_for(_ready, timeout=8.0, message="roles_assigned was not logged")
    move = next(
        item
        for item in await harness.moves(match_id)
        if item["source"] == "roles_assigned"
    )
    raw = (move["arguments"] or {}).get("roles") or {}
    by_seat = {int(seat): str(role) for seat, role in raw.items()}
    seats = await harness.player_seats(match_id)
    role = by_seat.get(seats[user_id])
    assert role, raw
    return role


@pytest.mark.timeout(150)
async def test_mafia_hard_bots_take_night_roles_then_thread_delete_replays(
    boot,
) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 25,
            "turn_warning_seconds": 8,
            "play_hang_seconds": 45,
        },
        games={"mafia": {"turn_timeout_seconds": 25}},
    )
    settings = {
        "mafia_count": 1,
        "enable_doctor": True,
        "enable_detective": True,
    }
    # Hard mafia kills the detective before day. Once she is dead every seat
    # is a bot, so the match can finish before the thread is deleted.
    for _attempt in range(8):
        thread = await _start_with_bots(
            harness,
            "mafia",
            difficulty="hard",
            n_bots=5,
            settings=settings,
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None and row["status"] == "live"
        match_id = int(row["id"])
        seats = await harness.player_seats(match_id)
        alice_seat = seats[harness.alice.id]
        if await _dealt_role(harness, match_id, harness.alice.id) == "detective":
            await forfeit(harness.alice, thread.id)
            await wait_finished(harness, match_id)
            continue

        # Alice may hold a night role; act so the night doesn't wait on her timeout.
        board = await wait_source(harness, thread.id, "night_act", "peek")
        if has_source(board, "night_act"):
            before = len(harness.alice.ephemerals())
            await harness.alice.click(board, source="night_act")
            await harness.wait_for(
                lambda before=before: len(harness.alice.ephemerals()) > before,
                message="night action panel never opened",
            )
            panel = harness.alice.ephemerals()[-1]
            # The night button is on the public board. A villager's panel has
            # no target select; only a night role needs to answer.
            selectable = [s for s in selects(panel) if not s.disabled and s.options]
            if selectable:
                sel = selectable[0]
                await harness.alice.select(
                    panel, [sel.options[0][1]], custom_id=sel.custom_id
                )

        async def _night_resolved(match_id: int = match_id) -> bool:
            return any(
                m["source"] == "night_outcome" for m in await harness.moves(match_id)
            )

        await harness.wait_for(
            _night_resolved, timeout=16.0, message="mafia night never resolved"
        )
        moves = await harness.moves(match_id)
        bot_night = [
            m
            for m in moves
            if m["source"] in {"kill", "protect", "investigate"}
            and m["actor_seat"] != alice_seat
        ]
        assert bot_night, (
            f"bots never took a night action: {[m['source'] for m in moves]}"
        )
        harness.discord.user_delete_channel(thread.id)
        finished = await wait_finished(harness, match_id)
        assert finished["status"] == "abandoned"
        await _assert_replay_steps(harness.alice, finished["code"])
        return
    raise AssertionError("alice was the detective on every hard-bot deal")


# ---------------------------------------------------------------------------
# Coup — forfeit during request, exchange, lose-influence, stale click
# ---------------------------------------------------------------------------


async def test_coup_last_opponent_forfeits_during_actor_request(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "submit_action")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    actor = _actor_from_mentions(harness, thread.id, users)
    opponent = next(u for u in users if u.id != actor.id)
    stale_id = next(
        b.custom_id
        for b in buttons(board)
        if b.source == "submit_action" and b.custom_id
    )
    blob = await forfeit(opponent, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    finished = await wait_finished(harness, match_id)
    assert finished["status"] == "completed"
    results = await harness.player_results(match_id)
    assert results[opponent.id] == "loss"
    assert results[actor.id] == "win"
    stale = await actor.click_custom_id(board, stale_id)
    assert harness.shows(stale.text(), "common.game_ended"), stale.text()
    await _assert_replay_steps(harness.alice, finished["code"])


async def test_coup_second_forfeit_does_not_award_the_first_quitter(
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
    actor = _actor_from_mentions(harness, thread.id, users)
    quitter = next(user for user in users if user.id != actor.id)

    blob = await forfeit(quitter, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"

    await forfeit(actor, thread.id)
    finished = await wait_finished(harness, match_id)
    results = await harness.player_results(match_id)
    assert finished["status"] == "completed", (finished["status"], results)
    assert results[quitter.id] == "loss", results
    assert results[actor.id] == "win", results


async def test_coup_earlier_quitters_lose_when_the_last_player_forfeits(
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
    actor = _actor_from_mentions(harness, thread.id, users)
    others = [user for user in users if user.id != actor.id]
    for user in others:
        blob = await forfeit(user, thread.id)
        assert harness.shows(blob, "match.forfeited"), blob
        live = await harness.match_row(match_id=match_id)
        assert live is not None and live["status"] == "live"

    await forfeit(actor, thread.id)
    finished = await wait_finished(harness, match_id)
    results = await harness.player_results(match_id)
    assert finished["status"] == "completed", (finished["status"], results)
    for user in others:
        assert results[user.id] == "loss", results
    assert results[actor.id] == "win", results


async def test_coup_last_human_forfeit_with_two_bots_has_one_winner(
    harness: BotHarness,
) -> None:
    thread = await start_match(harness, "coup", creator=harness.alice, bots=2)

    async def _live() -> bool:
        current = await harness.match_row(thread_id=thread.id)
        return current is not None and current["status"] == "live"

    await harness.wait_for(_live, message="coup never went live")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    blob = await forfeit(harness.alice, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    finished = await wait_finished(harness, match_id)
    players = await harness.db.fetch(
        "SELECT seat_index, is_bot, result FROM match_players "
        "WHERE match_id = $1 ORDER BY seat_index",
        match_id,
    )
    wins = [player for player in players if player["result"] == "win"]
    assert finished["status"] == "abandoned", finished["status"]
    assert len(wins) == 1, [
        (player["seat_index"], player["is_bot"], player["result"]) for player in players
    ]
    assert wins[0]["is_bot"] is True
    human = next(player for player in players if not player["is_bot"])
    assert human["result"] == "loss"


async def test_coup_exchange_forfeit_and_stale_submit(harness: BotHarness) -> None:
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "submit_action")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    actor = _actor_from_mentions(harness, thread.id, users)
    opponent = next(u for u in users if u.id != actor.id)
    old_submit = next(
        b.custom_id
        for b in buttons(board)
        if b.source == "submit_action" and b.custom_id
    )
    await submit_coup_action(actor, board, "exchange")
    board = await wait_source(harness, thread.id, "challenge")
    await pass_window(users, board, actor)
    board = await wait_source(harness, thread.id, "exchange_open")
    rejected = await opponent.click_custom_id(board, old_submit)
    assert harness.shows(rejected.text(), "common.cannot_act"), rejected.text()
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    blob = await forfeit(actor, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    finished = await wait_finished(harness, match_id)
    assert finished["status"] == "completed"
    results = await harness.player_results(match_id)
    assert results[actor.id] == "loss"
    assert results[opponent.id] == "win"
    await _assert_replay_steps(actor, finished["code"])


async def test_coup_lose_influence_forfeit_mid_choice(harness: BotHarness) -> None:
    users = [harness.alice, harness.bob]
    thread = await start_match(
        harness, "coup", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "submit_action")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    for _ in range(16):
        board = await wait_source(harness, thread.id, "submit_action")
        actor = _actor_from_mentions(harness, thread.id, users)
        game = live_game(harness, thread.id)
        if game.coins[seats[actor.id]] >= 7:
            break
        await submit_coup_action(actor, board, "income")
    else:
        pytest.fail("never reached 7 coins")

    target = next(u for u in users if u.id != actor.id)
    await submit_coup_action(actor, board, "coup", target_seat=seats[target.id])
    await wait_source(harness, thread.id, "lose_influence_open", timeout=10.0)
    blob = await forfeit(target, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    finished = await wait_finished(harness, match_id)
    assert finished["status"] == "completed"
    results = await harness.player_results(match_id)
    assert results[target.id] == "loss"
    assert results[actor.id] == "win"


# ---------------------------------------------------------------------------
# Liar's Dice — timeout opening bid, last-bidder forfeit, max-bid stale click
# ---------------------------------------------------------------------------


async def test_liars_dice_timeout_injects_opening_bid(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 3,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 20,
            "turn_timeout_consequence": "skip",
        },
        games={
            "liars_dice": {
                "turn_timeout_seconds": 3,
                "turn_timeout_consequence": "skip",
            }
        },
    )
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"dice_count": 2},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _bid_logged() -> bool:
        return any(m["source"] == "bid" for m in await harness.moves(match_id))

    await harness.wait_for(
        _bid_logged, timeout=15.0, message="timeout never injected an opening bid"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    moves = await harness.moves(match_id)
    timeouts = [m for m in moves if m["source"] == "timeout"]
    bids = [m for m in moves if m["source"] == "bid"]
    assert timeouts, [m["source"] for m in moves]
    assert bids[0]["turn_index"] > timeouts[0]["turn_index"]
    args = bids[0]["arguments"] or {}
    assert int(args["quantity"]) >= 1
    assert 1 <= int(args["value"]) <= 6


async def test_liars_dice_last_bidder_forfeit_max_bid_stale_and_replay(
    harness: BotHarness,
) -> None:
    users = [harness.alice, harness.bob, harness.carol]
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob, harness.carol],
        settings={"dice_count": 2},
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    board = await wait_source(harness, thread.id, "bid")
    early_bid_id = _revision_custom_id(harness, int(board["id"]), "bid")
    actor = _actor_from_mentions(harness, thread.id, users)
    await _ld_bid(actor, thread.id, 1, 2)
    blob = await forfeit(actor, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob

    async def _forfeit_logged() -> bool:
        return any(m["source"] == "forfeit" for m in await harness.moves(match_id))

    await harness.wait_for(
        _forfeit_logged, timeout=8.0, message="last-bidder forfeit never logged"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    remaining = [u for u in users if u.id != actor.id]
    nxt = _actor_from_mentions(harness, thread.id, remaining)
    # The bidder has left, so this raise is void and the round is re-rolled.
    await _ld_bid(nxt, thread.id, 4, 6)

    async def _reopened() -> bool:
        moves = await harness.moves(match_id)
        starts = [m for m in moves if m["source"] == "round_start"]
        accepted = [m for m in moves if m["source"] == "bid" and m["actor_seat"] is None]
        if len(starts) < 2 or len(accepted) != 1:
            return False
        try:
            fresh = _ld_board(harness, thread.id)
        except AssertionError:
            return False
        qty = next(
            (
                sel
                for sel in selects(fresh)
                if sel.source == "quantity" and not sel.disabled and sel.options
            ),
            None,
        )
        if qty is None:
            return False
        numbers = [int(value) for _label, value in qty.options if str(value).isdigit()]
        return bool(numbers) and max(numbers) == 4

    await harness.wait_for(
        _reopened, message="leaving bidder's round was not re-rolled"
    )
    # Two players with two dice each: four sixes is the maximum bid.
    await _ld_bid(nxt, thread.id, 4, 6)

    async def _max_bid() -> bool:
        try:
            fresh = _ld_board(harness, thread.id)
        except AssertionError:
            return False
        bid_btn = next((b for b in buttons(fresh) if b.source == "bid"), None)
        challenge_btn = next(
            (b for b in buttons(fresh) if b.source == "challenge"), None
        )
        return bool(
            bid_btn
            and bid_btn.disabled
            and challenge_btn
            and not challenge_btn.disabled
        )

    await harness.wait_for(_max_bid, message="max bid never locked Submit Bid")
    board = _ld_board(harness, thread.id)
    bid_btn = next(b for b in buttons(board) if b.source == "bid")
    challenge = next(b for b in buttons(board) if b.source == "challenge")
    assert bid_btn.disabled
    assert not challenge.disabled
    caller = _actor_from_mentions(harness, thread.id, remaining)
    await caller.click_custom_id(board, early_bid_id)
    await harness.settle()
    # The stale Bid reaches the game, which refuses to raise a maximum bid.
    board = _ld_board(harness, thread.id)
    assert "The bid is already at the maximum. Call Liar!" in text(board)
    assert next(b for b in buttons(board) if b.source == "bid").disabled
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = _ld_board(harness, thread.id)
    caller = _actor_from_mentions(harness, thread.id, remaining)
    await caller.click(board, source="challenge")
    harness.discord.user_delete_channel(thread.id)
    finished = await wait_finished(harness, match_id)
    assert finished["status"] == "abandoned"
    await _assert_replay_steps(remaining[0], finished["code"])


async def test_liars_dice_quitter_loses_when_the_other_player_times_out(boot) -> None:
    harness = await boot(
        games={"liars_dice": {"turn_timeout_seconds": 2}},
        defaults={"turn_timeout_seconds": 2, "play_hang_seconds": 20},
    )
    humans = [harness.alice, harness.bob]
    thread = await start_match(
        harness,
        "liars_dice",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"dice_count": 2, "wild_ones": False},
    )
    await harness.wait_for(
        lambda: any(
            button.source == "bid"
            for message in harness.thread_messages(thread.id)
            for button in buttons(message)
        ),
        message="liar's dice board never offered a bid",
    )
    bidder = _actor_from_mentions(harness, thread.id, humans)
    await _ld_bid(bidder, thread.id, 1, 2)
    await harness.wait_for(
        lambda: _actor_from_mentions(harness, thread.id, humans).id != bidder.id,
        message="turn never left the bidder",
    )
    waiter = _actor_from_mentions(harness, thread.id, humans)
    reply = await forfeit(bidder, thread.id)
    assert harness.shows(reply, "match.forfeited"), reply
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    finished = await harness.wait_status(
        match_id, "completed", "abandoned", timeout=15
    )
    results = await harness.player_results(match_id)
    assert finished["status"] == "completed", (finished["status"], finished["outcome"])
    assert results.get(waiter.id) == "win", results
    assert results.get(bidder.id) == "loss", results


# ---------------------------------------------------------------------------
# Chess — Chess960, clocks + increment, illegal move, three-check, capture bot
# ---------------------------------------------------------------------------


async def test_chess960_clocks_illegal_move_and_replay(harness: BotHarness) -> None:
    await harness.alice.slash("play", game="chess", channel=harness.games_channel_id)
    lobby = find_lobby(harness, source="join", channel_id=harness.games_channel_id)
    await harness.bob.click(lobby, source="join")
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await _set_int_setting(harness.alice, lobby, "clock", 1)
    await _set_int_setting(harness.alice, lobby, "increment", 1)
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    lobby = await apply_lobby_settings(
        harness.alice, lobby, {"variant": "chess960", "color": "white"}
    )
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.alice.click(lobby, source="ready")
    lobby = harness.discord.get_message(int(lobby["id"])) or lobby
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="chess960 thread missing",
    )
    thread = harness.discord.newest_thread(harness.games_channel_id)
    assert thread is not None
    await harness.wait_for(
        lambda: "01:00" in all_public_text(harness, thread.id),
        message="chess960 clock never rendered",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    settings = row["settings"] or {}
    assert settings["variant"] == "chess960"
    assert int(settings["clock_minutes"]) == 1
    assert int(settings["increment_seconds"]) == 1
    blob = all_public_text(harness, thread.id)
    assert "01:00" in blob
    assert "(+1s)" in blob
    match_id = int(row["id"])
    refused = "Invalid or illegal move: 'zzzz'. Try again."

    def _board_text() -> str:
        return text(harness.discord.get_message(int(row["board_message_id"])) or {})

    await harness.alice.slash("chess", subcommand="move", move="zzzz", channel=thread.id)
    await harness.wait_for(
        lambda: refused in _board_text(),
        message="illegal chess960 move never refused on the board",
    )
    uci = _legal_chess_uci(harness, thread.id)
    await harness.alice.slash("chess", subcommand="move", move=uci, channel=thread.id)
    await harness.wait_for(
        lambda: refused not in _board_text(),
        message="legal chess960 move never cleared the refusal",
    )
    blob = await forfeit(harness.alice, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    finished = await wait_finished(harness, match_id)
    assert finished["status"] == "abandoned"
    results = await harness.player_results(match_id)
    assert results[harness.alice.id] == "loss"
    assert results[harness.bob.id] == "win"
    await _assert_replay_steps(harness.alice, finished["code"])


async def test_chess_capture_priority_bot_answers_a_move(harness: BotHarness) -> None:
    bot_thread = await _start_with_bots(
        harness,
        "chess",
        difficulty="capture-priority",
        n_bots=1,
        settings={"color": "white"},
    )
    bot_row = await harness.match_row(thread_id=bot_thread.id)
    assert bot_row is not None and bot_row["status"] == "live"
    match_id = int(bot_row["id"])
    alice_seat = (await harness.player_seats(match_id))[harness.alice.id]
    await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=bot_thread.id
    )

    async def _bot_moved() -> bool:
        return any(
            m["kind"] == "game" and m["actor_seat"] != alice_seat
            for m in await harness.moves(match_id)
        )

    await harness.wait_for(
        _bot_moved, timeout=8.0, message="capture-priority bot never moved"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"


# ---------------------------------------------------------------------------
# Connect Four / API Test — timeout skip, forfeit, replay
# ---------------------------------------------------------------------------


async def test_connect_four_timeout_skip_then_forfeit_replays(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 3,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 20,
            "turn_timeout_consequence": "skip",
        },
        games={
            "connect_four": {
                "turn_timeout_seconds": 3,
                "turn_timeout_consequence": "skip",
            }
        },
    )
    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])

    async def _skipped() -> bool:
        return any(m["source"] == "timeout" for m in await harness.moves(match_id))

    await harness.wait_for(
        _skipped, timeout=15.0, message="connect four skip never logged"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = await wait_source(harness, thread.id, "col_3")
    actor = _actor_from_mentions(harness, thread.id, [harness.alice, harness.bob])
    await actor.click(board, source="col_3")
    assert any(m["source"] == "col_3" for m in await harness.moves(match_id))
    blob = await forfeit(actor, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    finished = await wait_finished(harness, match_id)
    assert finished["status"] == "abandoned"
    await _assert_replay_steps(harness.alice, finished["code"])


@pytest.mark.xfail(
    strict=True,
    reason="API Test plugin keeps a two-player match running after a forfeit; "
    "the remaining seat times out and both seats lose",
)
async def test_api_test_phase1_click_forfeit_and_replay(boot) -> None:
    harness = await boot(games={"test": {"enabled": True}})
    thread = await start_match(
        harness, "test", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "btn_primary")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])
    users = [harness.alice, harness.bob]
    actor = _actor_from_mentions(harness, thread.id, users)
    other = next(u for u in users if u.id != actor.id)
    await actor.click(board, source="btn_primary")
    assert any(m["source"] == "btn_primary" for m in await harness.moves(match_id))
    # The acting seat's forfeit interrupts its pending phase-1 input.
    blob = await forfeit(actor, thread.id)
    assert harness.shows(blob, "match.forfeited"), blob
    finished = await wait_finished(harness, match_id)
    assert finished["status"] == "abandoned"
    results = await harness.player_results(match_id)
    assert results[actor.id] == "loss"
    assert results[other.id] == "win"
    await _assert_replay_steps(other, finished["code"])
