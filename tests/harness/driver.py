"""Drive lobbies and live games through the real Discord UI, as players would."""

from __future__ import annotations

import random
import re
import time
from typing import Any

import chess
from discord.app_commands import Group

from tests.harness.bot import BotHarness
from tests.harness.fake_discord import InteractionResult
from tests.harness import render as harness_render
from tests.harness.render import (
    ButtonInfo,
    SelectInfo,
    all_public_text,
    buttons,
    describe,
    enabled_select,
    find_lobby,
    has_source,
    private_blob,
    refresh_message,
    selects,
    shows_user,
    walk_components,
)
from tests.harness.users import FakeUser

_SKIP_LABELS = {
    "forfeit",
    "leave",
    "resign",
    "concede",
    "abandon",
    "kick",
    "cancel",
    "rematch",
    "replay",
    "rules",
    "help",
    "how to play",
    "end lobby",
    "clear all ready",
}
_SKIP_SOURCES = {
    "forfeit",
    "leave",
    "resign",
    "concede",
    "abandon",
    "kick",
    "cancel",
    "rematch",
    "replay",
    "end",
    "clear_ready",
}
_FINISHED = frozenset({"completed", "abandoned", "cancelled", "errored"})
# Live game controls only — catalog/error/lobby leftovers must not steal the driver.
_GAME_ID_PREFIXES = ("g_move:", "g_select:")
_ONCE_PROGRESS_SOURCES = frozenset({"accuse", "guess_location"})
_CHESS_GUESSES = (
    "e2e4",
    "e7e5",
    "d2d4",
    "d7d5",
    "g1f3",
    "b8c6",
    "c2c4",
    "c7c5",
    "e4",
    "d4",
    "Nf3",
    "Nc6",
)


def _norm(value: str | None) -> str:
    return (value or "").strip().casefold()


def _is_skipped_button(button: ButtonInfo) -> bool:
    if button.disabled or not button.custom_id:
        return True
    label = _norm(button.label)
    source = _norm(button.source)
    if source in _SKIP_SOURCES:
        return True
    return any(token in label for token in _SKIP_LABELS)


def _is_skipped_select(sel: SelectInfo) -> bool:
    if sel.disabled or not sel.custom_id:
        return True
    placeholder = _norm(sel.placeholder)
    source = _norm(sel.source)
    if source in _SKIP_SOURCES:
        return True
    return any(token in placeholder for token in _SKIP_LABELS)


def _dump_thread(harness: BotHarness, thread_id: int) -> str:
    chunks: list[str] = []
    for message in harness.thread_messages(thread_id):
        chunks.append(describe(message))
    return "\n---\n".join(chunks) or "(no public messages)"


def _lobby_message(harness: BotHarness, message_id: int) -> dict[str, Any]:
    return find_lobby(harness, message_id=int(message_id))


def interaction_view(
    user: FakeUser, result: InteractionResult
) -> dict[str, Any] | None:
    """Live original/followup payload for *result*, else the user's last ephemeral."""
    try:
        return result.view()
    except AssertionError:
        return None


_TAB_TEXT = {
    "general": "lobby.settings_tab_general",
    "access": "lobby.settings_tab_access",
    "rules": "lobby.settings_tab_rules",
}


async def open_settings(user: FakeUser, lobby: dict[str, Any]) -> dict[str, Any]:
    """Click the lobby Settings control and return the ephemeral settings view."""
    payload = refresh_message(user.harness, lobby)
    result = await user.click(payload, source="settings")
    view = interaction_view(user, result)
    if view is None:
        raise AssertionError("Settings did not open an ephemeral view")
    return user.harness.discord.get_message(int(view["id"])) or view


async def open_settings_tab(
    user: FakeUser, view: dict[str, Any], key: str
) -> dict[str, Any]:
    """Switch an already-open settings *view* to tab *key* (general/access/rules)."""
    current = user.harness.discord.get_message(int(view["id"])) or view
    wanted_key = key.strip().casefold()
    if wanted_key not in _TAB_TEXT:
        raise AssertionError(f"unknown settings tab {key!r}")
    label = user.harness.t(_TAB_TEXT[wanted_key])
    target = next(
        (
            button
            for button in buttons(current)
            if button.source == "tab" and (button.label or "") == label
        ),
        None,
    )
    if target is None or target.disabled:
        return current
    result = await user.click(current, custom_id=target.custom_id)
    updated = interaction_view(user, result) or current
    return user.harness.discord.get_message(int(updated["id"])) or updated


async def click_tile(
    user: FakeUser, board: dict[str, Any], col: int, row: int
) -> dict[str, Any]:
    """Click tic-tac-toe tile ``tile_{col}{row}`` and return the live board."""
    from tests.harness.render import tile_button

    tile = tile_button(board, col, row)
    await user.click(board, source=tile.source)
    current = user.harness.discord.get_message(int(board["id"]))
    if current is not None:
        return current
    return refresh_message(user.harness, board)


async def wait_source(
    harness: BotHarness,
    message_or_thread: dict[str, Any] | int,
    *sources: str,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Wait until *message_or_thread* shows an enabled control in *sources*.

    An int is a game thread id (the live ``board_message_id`` is polled). A
    message dict is refreshed in place.
    """
    wanted = set(sources)
    if not wanted:
        raise AssertionError("wait_source requires at least one source")

    def _has(payload: dict[str, Any]) -> bool:
        for button in buttons(payload):
            if button.source in wanted and not button.disabled:
                return True
        for sel in selects(payload):
            if sel.source in wanted and not sel.disabled:
                return True
        return False

    async def _ready() -> bool:
        if isinstance(message_or_thread, int):
            row = await harness.match_row(thread_id=int(message_or_thread))
            if row is None:
                return False
            if row["status"] != "live":
                return True
            payload = harness.discord.get_message(int(row["board_message_id"] or 0))
            return payload is not None and _has(payload)
        payload = harness.discord.get_message(int(message_or_thread["id"]))
        return payload is not None and _has(payload)

    await harness.wait_for(
        _ready,
        timeout=timeout,
        message=f"never saw sources {wanted!r}",
    )
    if isinstance(message_or_thread, int):
        row = await harness.match_row(thread_id=int(message_or_thread))
        if row is None or not row["board_message_id"]:
            raise AssertionError(f"no board_message_id for thread {message_or_thread}")
        payload = harness.discord.get_message(int(row["board_message_id"]))
        if payload is None:
            raise AssertionError("board message missing")
        return payload
    return refresh_message(harness, message_or_thread)


async def _click_ready(user: FakeUser, lobby: dict[str, Any]) -> dict[str, Any]:
    payload = _lobby_message(user.harness, int(lobby["id"]))
    await user.click(payload, source="ready")
    return _lobby_message(user.harness, int(lobby["id"]))


def _option_key(custom_id: str | None) -> str | None:
    """Setting key signed into a lobby option control, when the id can be read."""
    decoder = harness_render._custom_id_decoder
    if decoder is None or not custom_id:
        return None
    try:
        route = decoder(custom_id)
    except Exception:  # noqa: BLE001 — fall back to matching the visible value
        return None
    payload = getattr(route, "payload", None) or {}
    key = payload.get("option_key")
    return str(key) if key is not None else None


async def apply_lobby_settings(
    creator: FakeUser, lobby: dict[str, Any], settings: dict[str, Any]
) -> dict[str, Any]:
    view = await open_settings(creator, lobby)
    view = await open_settings_tab(creator, view, "rules")
    for key, value in settings.items():
        view = creator.harness.discord.get_message(int(view["id"])) or view
        raw = value
        if isinstance(value, bool):
            raw = "true" if value else "false"
        target = str(raw)
        matched = False
        for sel in selects(view):
            if sel.disabled or not sel.options:
                continue
            bound = _option_key(sel.custom_id)
            if bound is not None and bound != key:
                continue
            for _label, option_value in sel.options:
                if option_value == target or _norm(_label) == _norm(target):
                    await creator.select(view, [option_value], custom_id=sel.custom_id)
                    matched = True
                    break
            if matched:
                break
        if matched:
            continue
        for button in buttons(view):
            if button.disabled or not button.custom_id:
                continue
            if key.replace("_", " ") in _norm(button.label) or _norm(button.source) in {
                "opt_modal",
                "option_modal",
            }:
                clicked = await creator.click(view, custom_id=button.custom_id)
                if clicked.modal:
                    fields = {}
                    for item in walk_components(clicked.modal.get("components") or []):
                        cid = item.get("custom_id")
                        if cid and int(item.get("type") or 0) == 4:
                            fields[cid] = str(target)
                    await creator.submit_modal(clicked, **fields)
                    matched = True
                    break
        if not matched:
            raise AssertionError(
                f"could not set lobby setting {key}={value!r} via the settings UI:\n"
                f"{describe(view)}"
            )
    return _lobby_message(creator.harness, int(lobby["id"]))


async def _add_bots(
    creator: FakeUser, lobby: dict[str, Any], count: int
) -> dict[str, Any]:
    view = await open_settings(creator, lobby)
    view = await open_settings_tab(creator, view, "general")
    for _ in range(count):
        view = creator.harness.discord.get_message(int(view["id"])) or view
        bot_select = None
        for sel in selects(view):
            if sel.disabled or not sel.options:
                continue
            if sel.source == "bot_add":
                bot_select = sel
                break
        if bot_select is None:
            raise AssertionError(
                f"lobby has no Add-bot control after seating humans:\n{describe(view)}"
            )
        await creator.select(
            view, [bot_select.options[0][1]], custom_id=bot_select.custom_id
        )
    return _lobby_message(creator.harness, int(lobby["id"]))


async def start_match(
    harness: BotHarness,
    game_key: str,
    *,
    creator: FakeUser,
    joiners: list[FakeUser] | None = None,
    bots: int = 0,
    settings: dict[str, Any] | None = None,
    channel: int | None = None,
) -> Any:
    """Open a lobby through ``/play``, seat humans/bots, ready up, and return the game thread."""
    channel_id = int(channel or harness.games_channel_id)
    before = {
        ch.id
        for ch in harness.discord.channels.values()
        if ch.parent_id == channel_id and ch.type in (10, 11, 12)
    }
    await creator.slash("play", game=game_key, channel=channel_id)
    await harness.wait_for(
        lambda: any(
            b.source == "join"
            for m in harness.discord.messages_in(channel_id)
            for b in buttons(m)
        ),
        timeout=15.0,
        message=f"lobby for {game_key} was not posted",
    )
    lobby = find_lobby(harness, source="join", channel_id=channel_id)
    for joiner in joiners or []:
        lobby = _lobby_message(harness, int(lobby["id"]))
        await joiner.click(lobby, source="join")
    if bots:
        lobby = await _add_bots(creator, lobby, int(bots))
    if settings:
        lobby = await apply_lobby_settings(creator, lobby, settings)
    humans = [creator, *(joiners or [])]
    for human in humans:
        lobby = _lobby_message(harness, int(lobby["id"]))
        await _click_ready(human, lobby)
    await harness.wait_for(
        lambda: any(
            ch.id not in before
            and ch.parent_id == channel_id
            and ch.type in (10, 11, 12)
            for ch in harness.discord.channels.values()
        ),
        timeout=20.0,
        message=f"game thread was not created for {game_key}",
    )
    thread = harness.discord.newest_thread(channel_id)
    if thread is None:
        raise AssertionError(f"no game thread after starting {game_key}")
    return thread


def _is_game_control(custom_id: str | None) -> bool:
    cid = custom_id or ""
    return cid.startswith(_GAME_ID_PREFIXES)


def _game_session(harness: BotHarness, thread_id: int) -> Any:
    sessions = getattr(harness.bot, "sessions", None)
    getter = getattr(sessions, "get_game", None)
    if not callable(getter):
        return None
    return getter(int(thread_id))


def _log_len(harness: BotHarness, thread_id: int) -> int:
    session = _game_session(harness, thread_id)
    if session is None:
        return -1
    return len(session.recorded_moves)


def _pending_for_user(session: Any, user_id: int) -> Any:
    if session is None:
        return None
    player = next(
        (p for p in session.players if getattr(p, "user_id", None) == user_id),
        None,
    )
    if player is None:
        return None
    pending = session.pending.get(player.seat)
    if pending is None:
        return None
    if player.seat not in pending.allowed_actors:
        return None
    return pending


def _until_any_with_bots(session: Any) -> bool:
    """True when a mixed table is in an until=any window (bots are not in pending)."""
    if session is None:
        return False
    if not any(p.is_bot for p in session.players):
        return False
    return any(
        getattr(pending, "until", None) == "any" for pending in session.pending.values()
    )


def _any_human_pending(session: Any, humans: list[FakeUser]) -> bool:
    if session is None:
        return False
    return any(_pending_for_user(session, human.id) is not None for human in humans)


def _progress_key(harness: BotHarness, thread_id: int) -> tuple[Any, ...]:
    """Game-state token: log growth or a new pending window, not UI poll ticks."""
    session = _game_session(harness, thread_id)
    log_len = _log_len(harness, thread_id)
    if session is None:
        return (log_len, None)
    pending = tuple(
        (int(seat), str(getattr(pending, "until", "") or ""))
        for seat, pending in sorted(session.pending.items())
    )
    return (log_len, pending)


def _idle_wait_seconds(session: Any) -> float:
    """One wall-clock slice for the next bot/timer — not a 0.1s poll quantum.

    Mixed until=any windows sleep ``min(8, max(2, budget*0.2))`` in
    ``strife/session/input.py`` before a bot contests (2s at the harness's 5s
    turn timeout). Pending ``deadline_at`` covers AFK / discussion timeouts.
    """
    now = time.monotonic()
    slices: list[float] = []
    if session is not None:
        for pending in session.pending.values():
            deadline_at = getattr(pending, "deadline_at", None)
            if deadline_at is not None:
                slices.append(max(0.15, float(deadline_at) - now + 0.35))
        if _until_any_with_bots(session):
            slices.append(2.35)
    if not slices:
        return 1.0
    return min(8.0, min(slices))


async def _wait_for_progress(
    harness: BotHarness,
    thread_id: int,
    before: tuple[Any, ...],
    *,
    timeout: float,
) -> None:
    """Block until log/pending changes or the session finalizes. Timeout is not failure."""
    if timeout <= 0:
        return

    def _changed() -> bool:
        if _progress_key(harness, thread_id) != before:
            return True
        session = _game_session(harness, thread_id)
        return bool(session is not None and getattr(session, "_finalized", False))

    try:
        await harness.wait_for(_changed, timeout=timeout, message="driver idle")
    except AssertionError:
        return


def _discussion_with_bots(harness: BotHarness, thread_id: int, session: Any) -> bool:
    """Skip human clicks while bots should contest an until=any discussion."""
    if session is None or not any(p.is_bot for p in session.players):
        return False
    if any(getattr(p, "until", None) == "all" for p in session.pending.values()):
        return False
    if _until_any_with_bots(session):
        return True
    for message in harness.thread_messages(int(thread_id)):
        sources = {button.source for button in buttons(message)}
        if sources & {"accuse", "guess_location", "pass"}:
            return True
    return False


def _user_is_spyfall_spy(user: FakeUser) -> bool:
    blob = private_blob(user).lower()
    return "you are the spy" in blob and "secret location" not in blob


def spyfall_spy_and_location(users: list[FakeUser]) -> tuple[FakeUser, str]:
    """Read spy identity and location from private views (game copy, not text.toml)."""
    spy = None
    location = None
    for user in users:
        blob = private_blob(user)
        if _user_is_spyfall_spy(user):
            spy = user
            continue
        match = re.search(r"Secret location:\s*\*\*(.+?)\*\*", blob)
        if match:
            location = match.group(1).strip()
    if spy is None or location is None:
        raise AssertionError(
            "spy/location not in DMs:\n"
            + "\n".join(f"{u.name}: {private_blob(u)}" for u in users)
        )
    return spy, location


async def wait_spyfall_secrets(
    harness: BotHarness, users: list[FakeUser], *, timeout: float = 15.0
) -> tuple[FakeUser, str]:
    """Wait until every human's spyfall role DM has arrived."""

    def _ready() -> bool:
        try:
            spyfall_spy_and_location(users)
        except AssertionError:
            return False
        return True

    await harness.wait_for(_ready, timeout=timeout, message="spyfall DMs never arrived")
    return spyfall_spy_and_location(users)


def _is_peek_control(kind: str, control: Any) -> bool:
    if kind != "button":
        return False
    label = _norm(getattr(control, "label", None))
    source = _norm(getattr(control, "source", None))
    return (
        source == "peek"
        or "peek" in label
        or label in {"hand", "peek hand", "peek info"}
    )


def _action_rank(kind: str, control: Any, *, prefer_progress: bool) -> int:
    """Lower is better: form/selects, then real moves, then reveal/open queries, then peek."""
    if kind == "select":
        return -1
    if _is_peek_control(kind, control):
        return 99 if prefer_progress else 2
    source = _norm(getattr(control, "source", None))
    label = _norm(getattr(control, "label", None))
    if prefer_progress and source == "vote_guilty":
        return -5
    if prefer_progress and source in {
        "submit_action",
        "bid",
        "go",
        "accuse",
        "guess_location",
        "lose_influence_open",
        "lose_influence",
        "challenge",
        "block",
        "reveal",
    }:
        return -4
    if prefer_progress and source == "pass":
        return -3
    if prefer_progress and source == "vote_innocent":
        return 5
    if source.endswith("_open") or "choose" in label or "select cards" in label:
        return 1
    return 0


def _pick_select_values(sel: SelectInfo, rng: random.Random) -> list[str] | None:
    if sel.component_type != 3 or not sel.options:
        return None
    available = [value for _label, value in sel.options if value]
    if not available:
        return None
    lo = max(1, min(sel.min_values, len(available)))
    hi = max(lo, min(sel.max_values, len(available)))
    n = rng.randint(lo, hi)
    if rng.random() < 0.55:
        return available[-n:]
    return rng.sample(available, n)


async def _submit_modal_if_any(
    user: FakeUser, result: InteractionResult, rng: random.Random
) -> None:
    if not result.modal:
        return
    fields: dict[str, Any] = {}
    for item in walk_components(result.modal.get("components") or []):
        custom_id = item.get("custom_id")
        if not custom_id:
            continue
        ctype = int(item.get("type") or 0)
        if ctype == 4:
            default = item.get("value") or item.get("placeholder") or "1"
            fields[custom_id] = str(default)
        elif ctype == 3:
            options = [
                str(opt.get("value") or "")
                for opt in item.get("options") or []
                if opt.get("value")
            ]
            if not options:
                continue
            lo = max(1, int(item.get("min_values") or 1))
            hi = max(lo, int(item.get("max_values") or 1))
            hi = min(hi, len(options))
            n = rng.randint(lo, hi)
            fields[custom_id] = rng.sample(options, n)
    await user.submit_modal(result, **fields)


async def _legal_chess_uci(user: FakeUser, thread_id: int, rng: random.Random) -> str:
    """Pick a legal UCI move from the live session board, else the match log."""
    session = _game_session(user.harness, thread_id)
    live = getattr(getattr(session, "game", None), "board", None)
    if live is not None:
        copier = getattr(live, "copy", None)
        board = copier() if callable(copier) else live
        legal = list(board.legal_moves)
        if legal:
            return rng.choice(legal).uci()
    row = await user.harness.match_row(thread_id=thread_id)
    if row is None:
        return rng.choice(_CHESS_GUESSES)
    board = chess.Board()
    for move in await user.harness.moves(int(row["id"])):
        if move["kind"] != "game":
            continue
        source = str(move["source"] or "")
        if source in {"timeout", "forfeit"}:
            continue
        text = source
        if source == "move":
            text = str((move["arguments"] or {}).get("move") or "")
        parsed = None
        uci_like = len(text) in (4, 5) and text[0].isalpha() and text[1].isdigit()
        if uci_like:
            try:
                parsed = chess.Move.from_uci(text)
            except ValueError:
                parsed = None
        if parsed is None:
            try:
                parsed = board.parse_san(text)
            except ValueError:
                parsed = None
        if parsed is None or parsed not in board.legal_moves:
            continue
        board.push(parsed)
    legal = list(board.legal_moves)
    if not legal:
        return rng.choice(_CHESS_GUESSES)
    return rng.choice(legal).uci()


async def _try_slash_move(
    user: FakeUser, game_key: str, thread_id: int, rng: random.Random
) -> bool:
    if game_key == "chess":
        uci = await _legal_chess_uci(user, thread_id, rng)
        try:
            await user.slash("chess", "move", channel=thread_id, move=uci)
            return True
        except AssertionError:
            return False
    group = user.harness.bot.tree.get_command(game_key)
    if not isinstance(group, Group):
        return False
    commands = list(getattr(group, "commands", []) or [])
    if not commands:
        return False
    command = rng.choice(commands)
    options: dict[str, Any] = {}
    for param in getattr(command, "parameters", ()):
        name = param.name
        if getattr(param, "choices", None):
            options[name] = rng.choice(list(param.choices)).value
        else:
            options[name] = "1"
    try:
        await user.slash(game_key, command.name, channel=thread_id, **options)
        return True
    except AssertionError:
        return False


async def play_until_finished(
    harness: BotHarness,
    *,
    thread_id: int,
    humans: list[FakeUser],
    rng: random.Random,
    max_steps: int = 400,
    budget_seconds: float = 60.0,
    prefer_progress: bool = True,
) -> int:
    """Click visible, non-destructive UI until the ``matches`` row leaves ``live``.

    Each pass gathers enabled buttons/selects from the public thread, the human's
    ephemerals in that thread, and their DMs. Skips meta controls (Forfeit, Leave,
    Rematch, …). Select values respect min/max. Modals are filled from their own
    components.

    Progress is a game-state change (match status, move log, pending window).
    *budget_seconds* is the only time limit. *max_steps* counts committed UI
    actions (button / slash), never idle polls while waiting for until=any bot
    delays or turn timers. Idle stretches use ``wait_for`` on that state.

    When *prefer_progress* is true (the bot-friendly default), peek/query controls
    are skipped and pass/submit/bid are preferred so mixed human+bot tables finish
    instead of stalling on reveal-only clicks.
    """
    started_at = time.monotonic()
    deadline = started_at + budget_seconds
    actions = 0
    skip_ids: set[str] = set()
    skip_sources: set[str] = set()
    spyfall_passed: set[int] = set()
    last_spyfall_turn: object = None
    match = await harness.match_row(thread_id=thread_id)
    if match is None:
        raise AssertionError(f"no matches row for thread {thread_id}")
    match_id = int(match["id"])
    game_key = str(match["game_key"])

    while time.monotonic() < deadline:
        row = await harness.match_row(match_id=match_id)
        if row is None:
            raise AssertionError(f"matches row {match_id} disappeared")
        if row["status"] != "live":
            await harness.settle()
            return match_id

        session = _game_session(harness, thread_id)
        progress_before = _progress_key(harness, thread_id)
        game = getattr(session, "game", None)
        turn_now = getattr(game, "turn", None)
        if turn_now != last_spyfall_turn:
            spyfall_passed.clear()
            last_spyfall_turn = turn_now
        if game_key == "chess":

            async def _chess_pending() -> bool:
                live = await harness.match_row(match_id=match_id)
                if live is None or live["status"] != "live":
                    return True
                sess = _game_session(harness, thread_id)
                return _any_human_pending(sess, humans)

            try:
                await harness.wait_for(
                    _chess_pending,
                    timeout=min(12.0, max(0.05, deadline - time.monotonic())),
                    message="chess pending never appeared",
                )
            except AssertionError:
                pass
            session = _game_session(harness, thread_id)
            row = await harness.match_row(match_id=match_id)
            if row is None or row["status"] != "live":
                await harness.settle()
                return match_id
            progress_before = _progress_key(harness, thread_id)

        acted = False
        ordered_humans = list(humans)
        if game_key == "spyfall":
            ordered_humans = sorted(
                humans, key=lambda h: 0 if _user_is_spyfall_spy(h) else 1
            )
        for human in ordered_humans:
            if session is not None and _pending_for_user(session, human.id) is None:
                continue
            is_spy = game_key == "spyfall" and _user_is_spyfall_spy(human)
            messages = human.visible_messages(thread_id)
            select_actions: list[tuple[dict[str, Any], SelectInfo]] = []
            button_actions: list[tuple[dict[str, Any], ButtonInfo]] = []
            for message in messages:
                if int(message.get("channel_id") or 0) != int(thread_id):
                    continue
                for button in buttons(message):
                    if not _is_game_control(button.custom_id):
                        continue
                    if _is_skipped_button(button):
                        continue
                    if prefer_progress and _is_peek_control("button", button):
                        continue
                    if (
                        game_key == "spyfall"
                        and button.source == "pass"
                        and human.id in spyfall_passed
                    ):
                        continue
                    if (
                        game_key == "spyfall"
                        and button.source == "guess_location"
                        and not is_spy
                    ):
                        continue
                    if game_key == "spyfall" and button.source == "accuse" and is_spy:
                        continue
                    if button.custom_id and button.custom_id in skip_ids:
                        continue
                    if button.source and button.source in skip_sources:
                        continue
                    button_actions.append((message, button))
                for sel in selects(message):
                    if not _is_game_control(sel.custom_id):
                        continue
                    if _is_skipped_select(sel):
                        continue
                    if prefer_progress and _is_peek_control("select", sel):
                        continue
                    if (
                        game_key == "spyfall"
                        and sel.source == "location"
                        and not is_spy
                    ):
                        continue
                    if game_key == "spyfall" and sel.source == "target" and is_spy:
                        continue
                    if sel.custom_id and sel.custom_id in skip_ids:
                        continue
                    if sel.source and sel.source in skip_sources:
                        continue
                    if sel.component_type != 3 or not sel.options:
                        continue
                    select_actions.append((message, sel))
            if not select_actions and not button_actions:
                before = _log_len(harness, thread_id)
                if await _try_slash_move(human, game_key, thread_id, rng):
                    actions += 1
                    after = _log_len(harness, thread_id)
                    if after > before:
                        acted = True
                continue
            rng.shuffle(select_actions)
            for message, sel in select_actions:
                values = _pick_select_values(sel, rng)
                if not values:
                    continue
                try:
                    result = await human.select(
                        message, values, custom_id=sel.custom_id
                    )
                    await _submit_modal_if_any(human, result, rng)
                except AssertionError:
                    continue
            ranked = sorted(
                button_actions,
                key=lambda item: _action_rank(
                    "button", item[1], prefer_progress=prefer_progress
                ),
            )
            if ranked:
                best_rank = _action_rank(
                    "button", ranked[0][1], prefer_progress=prefer_progress
                )
                candidates = [
                    item
                    for item in ranked
                    if _action_rank("button", item[1], prefer_progress=prefer_progress)
                    == best_rank
                ]
                danger = [item for item in candidates if item[1].style == 4]
                message, button = rng.choice(candidates)
                if danger and rng.random() < 0.4:
                    message, button = rng.choice(danger)
                before = _log_len(harness, thread_id)
                try:
                    result = await human.click(message, custom_id=button.custom_id)
                    actions += 1
                    await _submit_modal_if_any(human, result, rng)
                except AssertionError:
                    continue
                if prefer_progress and button.source in _ONCE_PROGRESS_SOURCES:
                    skip_sources.add(button.source)
                after = _log_len(harness, thread_id)
                if game_key == "spyfall" and button.source == "pass":
                    spyfall_passed.add(human.id)
                if after > before:
                    acted = True
                elif button.custom_id and button.source in _ONCE_PROGRESS_SOURCES:
                    skip_ids.add(button.custom_id)
                    skip_sources.add(button.source)

        if acted or _progress_key(harness, thread_id) != progress_before:
            await harness.settle()
            continue
        if actions >= max_steps:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await _wait_for_progress(
            harness,
            thread_id,
            progress_before,
            timeout=min(remaining, _idle_wait_seconds(session)),
        )

    row = await harness.match_row(match_id=match_id)
    status = row["status"] if row is not None else "missing"
    elapsed = time.monotonic() - started_at
    raise AssertionError(
        f"play_until_finished stuck: match {match_id} status={status!r} "
        f"after {elapsed:.1f}s ({actions} UI actions / {max_steps} cap, "
        f"{budget_seconds:.0f}s budget)\n"
        f"{_dump_thread(harness, thread_id)}"
    )


async def select_source(
    user: FakeUser, message: dict[str, Any], source: str, values: list[str]
) -> dict[str, Any]:
    """Pick *values* in the enabled select *source* and return the refreshed message."""
    payload = user.harness.discord.get_message(int(message["id"])) or message
    sel = enabled_select(payload, source)
    if sel is None:
        raise AssertionError(
            f"no enabled select source={source!r}:\n{describe(payload)}"
        )
    await user.select(payload, values, custom_id=sel.custom_id)
    return user.harness.discord.get_message(int(payload["id"])) or payload


async def forfeit(user: FakeUser, thread_id: int) -> str:
    """Run ``/strife forfeit`` in *thread_id* and return the reply text."""
    result = await user.slash("strife", subcommand="forfeit", channel=thread_id)
    return result.text()


async def create_lobby(
    harness: BotHarness,
    creator: FakeUser,
    game: str = "tictactoe",
    *,
    private: bool = False,
    channel: int | None = None,
) -> dict[str, Any]:
    """``/play`` *game* as *creator* and return the posted lobby card."""
    options: dict[str, Any] = {"game": game}
    if private:
        options["private"] = True
    await creator.slash("play", channel=channel or harness.games_channel_id, **options)
    return find_lobby(harness, channel_id=channel)


async def join_lobby(
    harness: BotHarness, lobby: dict[str, Any], *joiners: FakeUser
) -> dict[str, Any]:
    """Click Join as each of *joiners*, checking each appears on the card."""
    current = refresh_message(harness, lobby)
    for joiner in joiners:
        await joiner.click(current, source="join")
        current = refresh_message(harness, current)
        assert shows_user(current, joiner)
    return current


async def set_default_channel(harness: BotHarness, channel_id: int) -> None:
    """Pick the guild's default game channel in ``/strife server`` as the owner."""
    opened = await harness.owner.slash("strife", subcommand="server")
    await harness.owner.select(opened.view(), [str(channel_id)], source="channel")
    stored = await harness.db.fetchval(
        "SELECT default_channel_id FROM guilds WHERE guild_id = $1",
        harness.guild_id,
    )
    assert stored == channel_id


async def wait_finished(
    harness: BotHarness, match_id: int, *, timeout: float = 20.0
) -> Any:
    """Wait for the match row to leave ``live`` and return it."""

    async def _done() -> bool:
        row = await harness.match_row(match_id=match_id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_done, timeout=timeout, message="match stayed live")
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    return row


def live_game(harness: BotHarness, thread_id: int) -> Any:
    """The running game object, for steering tests that need hidden state."""
    session = harness.bot.sessions.get_game(int(thread_id))
    if session is None:
        raise AssertionError(f"no live session for thread {thread_id}")
    return session.game


async def submit_coup_action(
    user: FakeUser,
    board: dict[str, Any],
    action: str,
    target_seat: int | None = None,
) -> dict[str, Any]:
    """Choose a Coup action (and target), then click Submit."""
    payload = await select_source(user, board, "action", [action])
    if target_seat is not None:
        payload = user.harness.discord.get_message(int(payload["id"])) or payload
        if enabled_select(payload, "target") is not None:
            payload = await select_source(user, payload, "target", [str(target_seat)])
    payload = user.harness.discord.get_message(int(payload["id"])) or payload
    await user.click(payload, source="submit_action")
    return user.harness.discord.get_message(int(payload["id"])) or payload


async def pass_window(
    users: list[FakeUser], board: dict[str, Any], actor: FakeUser
) -> None:
    """Everyone but *actor* passes an open challenge/block window."""
    for user in users:
        if user.id == actor.id:
            continue
        payload = user.harness.discord.get_message(int(board["id"])) or board
        row = await user.harness.match_row(thread_id=int(payload["channel_id"]))
        if row is None or row["status"] != "live":
            return
        if has_source(payload, "pass"):
            await user.click(payload, source="pass")


def occupancy(harness: BotHarness, user_id: int) -> Any:
    """Where the bot thinks *user_id* is seated (lobby or match), or None."""
    sessions = getattr(harness.bot, "sessions", None)
    if sessions is None or harness.bot.is_closed():
        return None
    return sessions.location_of(user_id)


async def assert_released(harness: BotHarness, *users: FakeUser) -> None:
    """Wait until none of *users* is held by a lobby or match."""

    async def _free() -> bool:
        return all(occupancy(harness, user.id) is None for user in users)

    await harness.wait_for(_free, message="occupancy was not released")


async def wait_resumed(harness: BotHarness, thread_id: int) -> None:
    await harness.wait_for(
        lambda: harness.shows(
            all_public_text(harness, thread_id), "match.session_resumed"
        ),
        timeout=15.0,
        message="resume notice never posted",
    )


def is_finished_status(status: str) -> bool:
    return status in _FINISHED
