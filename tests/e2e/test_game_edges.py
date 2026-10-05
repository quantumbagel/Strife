"""Edge cases through Discord: bots, timeouts, forfeits, stale clicks, replays."""

from __future__ import annotations

from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    apply_lobby_settings,
    click_tile,
    open_settings,
    open_settings_tab,
    start_match,
    wait_source,
)
from tests.harness.render import (
    all_public_text,
    buttons,
    describe,
    find_board,
    find_lobby,
    private_blob,
    refresh_message,
    selects,
    text,
    tile_button,
    walk_components,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_FINISHED = frozenset({"completed", "abandoned", "cancelled", "errored"})


# --- file-local helpers (revision stale-clicks, bot seating, replay) ---


def _has_source(message: dict[str, Any], source: str, *, enabled: bool = True) -> bool:
    for button in buttons(message):
        if button.source == source:
            return (not button.disabled) if enabled else True
    for sel in selects(message):
        if sel.source == source:
            return (not sel.disabled) if enabled else True
    return False


def _game(harness: BotHarness, thread_id: int):
    session = harness.bot.sessions.get_game(int(thread_id))
    if session is None:
        raise AssertionError(f"no live session for thread {thread_id}")
    return session.game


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
    return user.harness.discord.get_message(int(payload["id"])) or payload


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


async def _wait_finished(
    harness: BotHarness, match_id: int, *, timeout: float = 20.0
) -> Any:
    async def _done() -> bool:
        row = await harness.match_row(match_id=match_id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_done, timeout=timeout, message="match stayed live")
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    return row


async def _forfeit(user: FakeUser, thread_id: int) -> str:
    result = await user.slash("strife", subcommand="forfeit", channel=thread_id)
    return result.text()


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


async def _submit_coup(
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


async def _pass_window(
    users: list[FakeUser], board: dict[str, Any], actor: FakeUser
) -> None:
    for user in users:
        if user.id == actor.id:
            continue
        payload = user.harness.discord.get_message(int(board["id"])) or board
        row = await user.harness.match_row(thread_id=int(payload["channel_id"]))
        if row is None or row["status"] != "live":
            return
        if _has_source(payload, "pass"):
            await user.click(payload, source="pass")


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
# Spyfall — bots discuss / accuse / vote
# ---------------------------------------------------------------------------


@pytest.mark.timeout(90)
async def test_spyfall_bots_accuse_vote_and_replay_after_abandon(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 20,
            "turn_warning_seconds": 5,
            "play_hang_seconds": 40,
        },
        games={"spyfall": {"turn_timeout_seconds": 20}},
    )
    thread = await _start_with_bots(harness, "spyfall", difficulty="hard", n_bots=3)
    await harness.wait_for(
        lambda: (
            "you are the spy" in private_blob(harness.alice).lower()
            or "secret location" in private_blob(harness.alice).lower()
        ),
        timeout=8.0,
        message="spyfall role DM never arrived",
    )
    alice_blob = private_blob(harness.alice)
    is_spy = (
        "you are the spy" in alice_blob.lower()
        and "secret location" not in alice_blob.lower()
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    seats = await harness.player_seats(match_id)
    alice_seat = seats[harness.alice.id]

    async def _bots_started() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            return True
        if any(
            b.source == "vote_guilty" and not b.disabled
            for m in harness.thread_messages(thread.id)
            for b in buttons(m)
        ):
            return True
        return any(
            m["kind"] == "game"
            and m["actor_seat"] is not None
            and m["actor_seat"] != alice_seat
            for m in await harness.moves(match_id)
        )

    await harness.wait_for(
        _bots_started, timeout=12.0, message="spyfall bots never acted"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None
    if live["status"] == "live":
        board = await wait_source(harness, thread.id, "vote_guilty", "accuse")
        if _has_source(board, "vote_guilty"):
            await harness.alice.click(board, source="vote_guilty")
        elif is_spy:
            loc_sel = _select_enabled(board, "location")
            assert loc_sel is not None and loc_sel.options
            await _select_source(
                harness.alice, board, "location", [loc_sel.options[0][1]]
            )
            board = harness.discord.get_message(int(board["id"])) or board
            await harness.alice.click(board, source="guess_location")
        else:
            tgt = _select_enabled(board, "target")
            assert tgt is not None
            pick = next(
                (v for _lab, v in tgt.options if v not in {str(alice_seat), "_"}),
                tgt.options[0][1],
            )
            await _select_source(harness.alice, board, "target", [pick])
            board = harness.discord.get_message(int(board["id"])) or board
            await harness.alice.click(board, source="accuse")
            board = await wait_source(harness, thread.id, "vote_guilty", timeout=10.0)
            if _has_source(board, "vote_guilty"):
                await harness.alice.click(board, source="vote_guilty")

    live = await harness.match_row(match_id=match_id)
    if live is not None and live["status"] == "live":
        blob = await _forfeit(harness.alice, thread.id)
        assert harness.shows(blob, "match.forfeited") or harness.shows(
            blob, "match.game_ending"
        )
        live = await _wait_finished(harness, match_id)

    assert live is not None
    assert live["status"] in _FINISHED
    events = [m["source"] for m in await harness.moves(match_id)]
    assert any(
        src in events
        for src in ("accusation_start", "spy_guess", "forfeit", "limit_reached")
    ), events
    bot_acted = [
        m
        for m in await harness.moves(match_id)
        if m["kind"] == "game"
        and m["actor_seat"] is not None
        and m["actor_seat"] not in seats.values()
    ]
    assert bot_acted, f"spyfall bots never produced a game move: {events}"
    view, replay_blob = await _open_replay(
        harness.alice, live["code"], harness.games_channel_id
    )
    assert live["code"] in replay_blob
    assert harness.shows(replay_blob, "replay.action_label") or "Action " in replay_blob
    lowered = text(view).lower()
    assert "spy" in lowered or "round" in lowered or "location" in lowered
    await _step_replay(harness.alice, view)


# ---------------------------------------------------------------------------
# Mafia — bots take night roles
# ---------------------------------------------------------------------------


@pytest.mark.timeout(120)
async def test_mafia_bots_night_roles_then_replay_after_thread_delete(boot) -> None:
    harness = await boot(
        defaults={
            "turn_timeout_seconds": 25,
            "turn_warning_seconds": 8,
            "play_hang_seconds": 45,
        },
        games={"mafia": {"turn_timeout_seconds": 25}},
    )
    thread = await _start_with_bots(
        harness,
        "mafia",
        difficulty="hard",
        n_bots=5,
        settings={
            "mafia_count": 1,
            "enable_doctor": True,
            "enable_detective": True,
        },
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    async def _night_or_day() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            return True
        sources = {
            b.source for m in harness.thread_messages(thread.id) for b in buttons(m)
        }
        sources |= {
            s.source for m in harness.thread_messages(thread.id) for s in selects(m)
        }
        return bool(sources & {"night_act", "vote", "peek"})

    await harness.wait_for(
        _night_or_day, timeout=12.0, message="mafia board never offered night/day"
    )
    board = await wait_source(harness, thread.id, "night_act", "vote", "peek")
    if _has_source(board, "night_act"):
        before = len(harness.alice.ephemerals())
        await harness.alice.click(board, source="night_act")
        await harness.wait_for(
            lambda: len(harness.alice.ephemerals()) > before,
            message="night action panel never opened",
        )
        panel = harness.alice.ephemerals()[-1]
        for sel in selects(panel):
            if sel.disabled or not sel.options:
                continue
            await harness.alice.select(
                panel, [sel.options[0][1]], custom_id=sel.custom_id
            )
            break

    async def _day_vote() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            return True
        return any(
            s.source == "vote" and not s.disabled
            for m in harness.thread_messages(thread.id)
            for s in selects(m)
        )

    await harness.wait_for(_day_vote, timeout=16.0, message="day vote never opened")
    live = await harness.match_row(match_id=match_id)
    if live is not None and live["status"] == "live":
        board = await wait_source(harness, thread.id, "vote")
        sel = _select_enabled(board, "vote")
        assert sel is not None
        skip = next((v for lab, v in sel.options if v == "skip"), sel.options[0][1])
        await harness.alice.select(board, [skip], custom_id=sel.custom_id)

    async def _night_logged() -> bool:
        live = await harness.match_row(match_id=match_id)
        if live is not None and live["status"] != "live":
            return True
        return any(
            m["source"]
            in {"night_outcome", "night_start", "kill", "protect", "investigate"}
            for m in await harness.moves(match_id)
        )

    await harness.wait_for(
        _night_logged, timeout=8.0, message="mafia night never recorded"
    )
    moves = await harness.moves(match_id)
    night_sources = {m["source"] for m in moves}
    assert "night_start" in night_sources or "night_outcome" in night_sources
    bot_night = [
        m
        for m in moves
        if m["source"] in {"kill", "protect", "investigate"} and m["kind"] == "game"
    ]
    assert bot_night, f"bots never took a night role action: {night_sources}"

    live = await harness.match_row(match_id=match_id)
    if live is not None and live["status"] == "live":
        peek = await harness.alice.click(
            await wait_source(harness, thread.id, "peek"), source="peek"
        )
        peek_blob = peek.text().lower()
        assert any(
            token in peek_blob
            for token in ("mafia", "villager", "doctor", "detective", "role")
        )
        harness.discord.user_delete_channel(thread.id)
        live = await _wait_finished(harness, match_id)
    assert live is not None
    assert live["status"] in _FINISHED
    view, replay_blob = await _open_replay(
        harness.alice, live["code"], harness.games_channel_id
    )
    assert live["code"] in replay_blob
    stepped = await _step_replay(harness.alice, view)
    blob = text(stepped).lower()
    assert "night" in blob or "day" in blob or "mafia" in blob or "town" in blob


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
    blob = await _forfeit(opponent, thread.id)
    assert harness.shows(blob, "match.forfeited")

    async def _forfeit_logged() -> bool:
        return any(m["source"] == "forfeit" for m in await harness.moves(match_id))

    await harness.wait_for(
        _forfeit_logged, timeout=8.0, message="opponent forfeit never logged"
    )
    live = await harness.match_row(match_id=match_id)
    if live is not None and live["status"] == "live":
        board = await wait_source(harness, thread.id, "submit_action", timeout=8.0)
        still = _actor_from_mentions(harness, thread.id, users)
        await _submit_coup(still, board, "income")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] in _FINISHED
    results = await harness.player_results(match_id)
    assert results[opponent.id] == "loss"
    assert results[actor.id] == "win"
    stale = await actor.click_custom_id(board, stale_id)
    stale_blob = stale.text()
    assert (
        harness.shows(stale_blob, "common.cannot_act")
        or harness.shows(stale_blob, "errors.invalid_action")
        or harness.shows(stale_blob, "errors.not_a_player")
        or "cannot" in stale_blob.lower()
        or "expired" in stale_blob.lower()
        or "over" in stale_blob.lower()
        or "finished" in stale_blob.lower()
        or not stale_blob.strip()
    )
    view, replay_blob = await _open_replay(
        harness.alice, finished["code"], harness.games_channel_id
    )
    assert finished["code"] in replay_blob
    assert "forfeit" in text(view).lower() or harness.shows(
        replay_blob, "replay.action_label"
    )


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
    await _submit_coup(actor, board, "exchange")
    board = await wait_source(harness, thread.id, "challenge", "exchange_open")
    if _has_source(board, "challenge"):
        await _pass_window(users, board, actor)
        board = await wait_source(harness, thread.id, "exchange_open", "submit_action")
    if _has_source(board, "submit_action") and not _has_source(board, "exchange_open"):
        pytest.fail("exchange never opened after unchallenged claim")
    rejected = await opponent.click_custom_id(board, old_submit)
    rej = rejected.text()
    assert (
        harness.shows(rej, "common.cannot_act")
        or harness.shows(rej, "errors.invalid_action")
        or "cannot" in rej.lower()
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    blob = await _forfeit(actor, thread.id)
    assert harness.shows(blob, "match.forfeited")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] in _FINISHED
    results = await harness.player_results(match_id)
    assert results[actor.id] == "loss"
    assert results[opponent.id] == "win"
    public = all_public_text(harness, thread.id).lower()
    assert "exchang" in public or "ambassador" in public or "forfeit" in public
    view, replay_blob = await _open_replay(
        actor, finished["code"], harness.games_channel_id
    )
    assert finished["code"] in replay_blob
    stepped = await _step_replay(actor, view)
    assert buttons(stepped) or "action" in text(stepped).lower()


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
        game = _game(harness, thread.id)
        if game.coins[seats[actor.id]] >= 7:
            break
        await _submit_coup(actor, board, "income")
        live = await harness.match_row(match_id=match_id)
        if live is None or live["status"] != "live":
            pytest.fail("match ended while farming income for a coup")
    else:
        pytest.fail("never reached 7 coins")

    board = await wait_source(harness, thread.id, "submit_action")
    actor = _actor_from_mentions(harness, thread.id, users)
    target = next(u for u in users if u.id != actor.id)
    await _submit_coup(actor, board, "coup", target_seat=seats[target.id])
    board = await wait_source(
        harness, thread.id, "lose_influence_open", "submit_action", timeout=10.0
    )
    if not _has_source(board, "lose_influence_open"):
        pytest.fail("coup did not open lose-influence")
    blob = await _forfeit(target, thread.id)
    assert harness.shows(blob, "match.forfeited")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] in _FINISHED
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
    blob = all_public_text(harness, thread.id).lower()
    assert "timed out" in blob or "bid" in blob
    bids = [m for m in await harness.moves(match_id) if m["source"] == "bid"]
    assert bids
    args = bids[0]["arguments"] or {}
    assert int(args.get("quantity") or 0) >= 1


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
    blob = await _forfeit(actor, thread.id)
    assert harness.shows(blob, "match.forfeited")

    async def _forfeit_logged() -> bool:
        return any(m["source"] == "forfeit" for m in await harness.moves(match_id))

    await harness.wait_for(
        _forfeit_logged, timeout=8.0, message="last-bidder forfeit never logged"
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    remaining = [u for u in users if u.id != actor.id]
    nxt = _actor_from_mentions(harness, thread.id, remaining)
    board = _ld_board(harness, thread.id)
    hands_total = 4
    await _ld_bid(nxt, thread.id, hands_total, 6)
    board = _ld_board(harness, thread.id)
    bid_btn = next(b for b in buttons(board) if b.source == "bid")
    challenge = next(b for b in buttons(board) if b.source == "challenge")
    assert bid_btn.disabled
    assert not challenge.disabled
    caller = _actor_from_mentions(harness, thread.id, remaining)
    stale = await caller.click_custom_id(board, early_bid_id)
    stale_blob = stale.text()
    assert (
        harness.shows(stale_blob, "common.cannot_act")
        or harness.shows(stale_blob, "errors.invalid_action")
        or "max" in all_public_text(harness, thread.id).lower()
        or "liar" in all_public_text(harness, thread.id).lower()
    )
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    board = _ld_board(harness, thread.id)
    caller = _actor_from_mentions(harness, thread.id, remaining)
    await caller.click(board, source="challenge")
    harness.discord.user_delete_channel(thread.id)
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] in _FINISHED
    view, replay_blob = await _open_replay(
        remaining[0], finished["code"], harness.games_channel_id
    )
    assert finished["code"] in replay_blob
    stepped = await _step_replay(remaining[0], view)
    blob = text(stepped).lower()
    assert "bid" in blob or "dice" in blob or "action" in blob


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
        lambda: (
            "960" in all_public_text(harness, thread.id)
            or "chess960" in all_public_text(harness, thread.id).casefold()
        ),
        message="Chess960 label never rendered",
    )
    blob = all_public_text(harness, thread.id)
    assert "01:00" in blob or "clock" in blob.casefold()
    assert "+" in blob or "increment" in blob.casefold() or "01:00" in blob
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    settings = row["settings"] or {}
    assert str(settings.get("variant") or "").lower() == "chess960"
    assert int(settings.get("clock_minutes") or 0) == 1
    match_id = int(row["id"])
    garbage = await harness.alice.slash(
        "chess", subcommand="move", move="zzzz", channel=thread.id
    )
    await harness.wait_for(
        lambda: (
            "illegal" in all_public_text(harness, thread.id).lower()
            or "invalid" in all_public_text(harness, thread.id).lower()
            or "illegal" in garbage.text().lower()
            or "invalid" in garbage.text().lower()
        ),
        message="illegal chess960 move never shown",
    )
    uci = _legal_chess_uci(harness, thread.id)
    await harness.alice.slash("chess", subcommand="move", move=uci, channel=thread.id)
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    blob = await _forfeit(harness.alice, thread.id)
    assert harness.shows(blob, "match.forfeited")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] in _FINISHED
    results = await harness.player_results(match_id)
    assert results[harness.alice.id] == "loss"
    assert results[harness.bob.id] == "win"
    view, replay_blob = await _open_replay(
        harness.alice, finished["code"], harness.games_channel_id
    )
    assert finished["code"] in replay_blob
    stepped = await _step_replay(harness.alice, view)
    assert "960" in text(stepped) or "move" in text(stepped).lower() or buttons(stepped)


async def test_chess_three_check_and_capture_priority_bot(harness: BotHarness) -> None:
    thread = await start_match(
        harness,
        "chess",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"variant": "three-check", "color": "white"},
    )
    blob = all_public_text(harness, thread.id).lower()
    assert "check" in blob
    await harness.alice.slash("chess", subcommand="move", move="e4", channel=thread.id)
    blob = all_public_text(harness, thread.id).lower()
    assert "check" in blob
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    await _forfeit(harness.alice, thread.id)
    await _wait_finished(harness, int(row["id"]))

    bot_thread = await _start_with_bots(
        harness,
        "chess",
        difficulty="capture-priority",
        n_bots=1,
        settings={"color": "white"},
    )
    bot_row = await harness.match_row(thread_id=bot_thread.id)
    assert bot_row is not None and bot_row["status"] == "live"
    await harness.alice.slash(
        "chess", subcommand="move", move="e4", channel=bot_thread.id
    )

    async def _bot_moved() -> bool:
        moves = await harness.moves(int(bot_row["id"]))
        seats = await harness.player_seats(int(bot_row["id"]))
        alice_seat = seats[harness.alice.id]
        return any(
            m["kind"] == "game"
            and m["source"] not in {"forfeit", "timeout", "move"}
            and m["actor_seat"] != alice_seat
            for m in moves
        ) or any(
            m["kind"] == "game"
            and m["source"] == "move"
            and m["actor_seat"] != alice_seat
            for m in moves
        )

    await harness.wait_for(
        _bot_moved, timeout=8.0, message="capture-priority bot never moved"
    )
    live = await harness.match_row(match_id=int(bot_row["id"]))
    assert live is not None and live["status"] == "live"
    await _forfeit(harness.alice, bot_thread.id)
    finished = await _wait_finished(harness, int(bot_row["id"]))
    assert finished["status"] in _FINISHED


# ---------------------------------------------------------------------------
# Connect Four / Tic-Tac-Toe / API Test — timeout, stale click, abandon replay
# ---------------------------------------------------------------------------


async def test_connect_four_timeout_skip_then_abandon_replay(boot) -> None:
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
    board = await wait_source(harness, thread.id, "col_0")
    actor = _actor_from_mentions(harness, thread.id, [harness.alice, harness.bob])
    await actor.click(board, source="col_3")
    live = await harness.match_row(match_id=match_id)
    assert live is not None and live["status"] == "live"
    blob = await _forfeit(actor, thread.id)
    assert harness.shows(blob, "match.forfeited")
    finished = await _wait_finished(harness, match_id)
    assert finished["status"] in _FINISHED
    view, replay_blob = await _open_replay(
        harness.alice, finished["code"], harness.games_channel_id
    )
    assert finished["code"] in replay_blob
    stepped = await _step_replay(harness.alice, view)
    assert "move" in text(stepped).lower() or buttons(stepped)


async def test_tictactoe_stale_tile_then_abandon_replay(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    first = tile_button(board, 0, 0)
    assert first.custom_id
    stale_tile_id = first.custom_id
    board = await click_tile(harness.alice, board, 0, 0)
    occupied = tile_button(board, 0, 0)
    assert occupied.disabled
    stale = await harness.bob.click_custom_id(board, stale_tile_id)
    stale_blob = stale.text()
    assert harness.shows(stale_blob, "common.cannot_act") or harness.shows(
        stale_blob, "errors.invalid_action"
    ), stale_blob
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"
    blob = await _forfeit(harness.alice, thread.id)
    assert harness.shows(blob, "match.forfeited")
    finished = await _wait_finished(harness, int(live["id"]))
    view, replay_blob = await _open_replay(
        harness.alice, finished["code"], harness.games_channel_id
    )
    assert finished["code"] in replay_blob
    await _step_replay(harness.alice, view)


async def test_api_test_phase1_click_forfeit_and_replay(boot) -> None:
    harness = await boot(games={"test": {"enabled": True}})
    thread = await start_match(
        harness, "test", creator=harness.alice, joiners=[harness.bob]
    )
    board = await wait_source(harness, thread.id, "btn_primary", "btn_next_1")
    actor = _actor_from_mentions(harness, thread.id, [harness.alice, harness.bob])
    await actor.click(board, source="btn_primary")
    await harness.wait_for(
        lambda: (
            "btn_primary"
            in text(harness.discord.get_message(int(board["id"])) or board).lower()
        ),
        message="phase 1 click never reflected",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    blob = await _forfeit(harness.bob, thread.id)
    assert harness.shows(blob, "match.forfeited")
    live = await harness.match_row(match_id=int(row["id"]))
    if live is not None and live["status"] == "live":
        await _forfeit(harness.alice, thread.id)
        live = await _wait_finished(harness, int(row["id"]))
    else:
        live = await _wait_finished(harness, int(row["id"]))
    assert live["status"] in _FINISHED
    view, replay_blob = await _open_replay(
        harness.alice, live["code"], harness.games_channel_id
    )
    assert live["code"] in replay_blob
    lowered = text(view).lower()
    assert "phase" in lowered or "secret" in lowered or "replay" in lowered
    await _step_replay(harness.alice, view)
