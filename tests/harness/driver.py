"""Drive lobbies and live games through the real Discord UI, as players would."""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any

from discord.app_commands import Group

from tests.harness.bot import BotHarness
from tests.harness.fake_discord import InteractionResult
from tests.harness.render import (
    ButtonInfo,
    SelectInfo,
    buttons,
    describe,
    find_message,
    selects,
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
    payload = harness.discord.get_message(int(message_id))
    if payload is None:
        raise AssertionError(f"lobby message {message_id} is gone")
    return payload


def _interaction_view(
    user: FakeUser, result: InteractionResult
) -> dict[str, Any] | None:
    if result.message is not None:
        current = user.harness.discord.get_message(int(result.message["id"]))
        return current or result.message
    for follow in reversed(result.followups):
        current = user.harness.discord.get_message(int(follow["id"]))
        if current is not None:
            return current
    ephemerals = user.ephemerals()
    return ephemerals[-1] if ephemerals else None


async def _click_ready(user: FakeUser, lobby: dict[str, Any]) -> dict[str, Any]:
    payload = _lobby_message(user.harness, int(lobby["id"]))
    await user.click(payload, label="Ready")
    return _lobby_message(user.harness, int(lobby["id"]))


async def _apply_settings(
    creator: FakeUser, lobby: dict[str, Any], settings: dict[str, Any]
) -> dict[str, Any]:
    payload = _lobby_message(creator.harness, int(lobby["id"]))
    result = await creator.click(payload, label="Settings")
    view = _interaction_view(creator, result)
    if view is None:
        raise AssertionError("Settings did not open an ephemeral view")
    if any((b.label or "") == "Rules" and not b.disabled for b in buttons(view)):
        result = await creator.click(view, label="Rules")
        view = _interaction_view(creator, result) or view
        view = creator.harness.discord.get_message(int(view["id"])) or view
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
    payload = _lobby_message(creator.harness, int(lobby["id"]))
    result = await creator.click(payload, label="Settings")
    view = _interaction_view(creator, result)
    if view is None:
        raise AssertionError("Settings did not open when adding bots")
    view = creator.harness.discord.get_message(int(view["id"])) or view
    if any((b.label or "") == "General" and not b.disabled for b in buttons(view)):
        result = await creator.click(view, label="General")
        view = _interaction_view(creator, result) or view
        view = creator.harness.discord.get_message(int(view["id"])) or view
    for _ in range(count):
        view = creator.harness.discord.get_message(int(view["id"])) or view
        bot_select = None
        for sel in selects(view):
            if sel.disabled or not sel.options:
                continue
            if sel.source == "bot_add" or "add a bot" in _norm(sel.placeholder):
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
            (b.label or "") == "Join"
            for m in harness.discord.messages_in(channel_id)
            for b in buttons(m)
        ),
        timeout=8.0,
        message=f"lobby for {game_key} was not posted",
    )
    lobby = find_message(
        harness.discord.messages_in(channel_id),
        button_label="Join",
    )
    for joiner in joiners or []:
        lobby = _lobby_message(harness, int(lobby["id"]))
        await joiner.click(lobby, label="Join")
    if bots:
        lobby = await _add_bots(creator, lobby, int(bots))
    if settings:
        lobby = await _apply_settings(creator, lobby, settings)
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
        timeout=12.0,
        message=f"game thread was not created for {game_key}",
    )
    thread = harness.discord.newest_thread(channel_id)
    if thread is None:
        raise AssertionError(f"no game thread after starting {game_key}")
    return thread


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


def _action_rank(kind: str, control: Any) -> int:
    """Lower is better: form/selects, then real moves, then reveal/open queries, then peek."""
    if kind == "select":
        return -1
    if _is_peek_control(kind, control):
        return 2
    source = _norm(getattr(control, "source", None))
    label = _norm(getattr(control, "label", None))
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


async def _try_slash_move(
    user: FakeUser, game_key: str, thread_id: int, rng: random.Random
) -> bool:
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
        if game_key == "chess" and name == "move":
            options[name] = rng.choice(_CHESS_GUESSES)
        elif getattr(param, "choices", None):
            options[name] = rng.choice(list(param.choices)).value
        else:
            options[name] = rng.choice(_CHESS_GUESSES) if game_key == "chess" else "1"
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
) -> int:
    """Click visible, non-destructive UI until the ``matches`` row leaves ``live``.

    Each step gathers enabled buttons/selects from the public thread, the human's
    ephemerals in that thread, and their DMs. Skips meta controls (Forfeit, Leave,
    Rematch, …). Select values respect min/max. Modals are filled from their own
    components. Idle stretches sleep so short test timers and bots can advance.
    """
    deadline = time.monotonic() + budget_seconds
    idle = 0
    slash_tries = 0
    match = await harness.match_row(thread_id=thread_id)
    if match is None:
        raise AssertionError(f"no matches row for thread {thread_id}")
    match_id = int(match["id"])
    game_key = str(match["game_key"])

    for step in range(max_steps):
        if time.monotonic() > deadline:
            break
        row = await harness.match_row(match_id=match_id)
        if row is None:
            raise AssertionError(f"matches row {match_id} disappeared")
        if row["status"] != "live":
            return match_id

        if game_key == "chess" and step >= 8:
            try:
                await humans[0].slash("strife", subcommand="forfeit", channel=thread_id)
            except AssertionError:
                pass
            await harness.settle()
            continue

        acted = False
        for human in humans:
            messages = human.visible_messages(thread_id)
            select_actions: list[tuple[dict[str, Any], SelectInfo]] = []
            button_actions: list[tuple[dict[str, Any], ButtonInfo]] = []
            for message in messages:
                for button in buttons(message):
                    if _is_skipped_button(button):
                        continue
                    button_actions.append((message, button))
                for sel in selects(message):
                    if _is_skipped_select(sel):
                        continue
                    if sel.component_type != 3 or not sel.options:
                        continue
                    select_actions.append((message, sel))
            if not select_actions and not button_actions:
                if slash_tries < 8 and await _try_slash_move(
                    human, game_key, thread_id, rng
                ):
                    slash_tries += 1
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
                    acted = True
                except AssertionError:
                    continue
            ranked = sorted(
                button_actions, key=lambda item: _action_rank("button", item[1])
            )
            if ranked:
                best_rank = _action_rank("button", ranked[0][1])
                candidates = [
                    item
                    for item in ranked
                    if _action_rank("button", item[1]) == best_rank
                ]
                danger = [item for item in candidates if item[1].style == 4]
                message, button = rng.choice(candidates)
                if danger and rng.random() < 0.4:
                    message, button = rng.choice(danger)
                try:
                    result = await human.click(message, custom_id=button.custom_id)
                    await _submit_modal_if_any(human, result, rng)
                    acted = True
                except AssertionError:
                    pass

        if acted:
            idle = 0
            await harness.settle()
            continue
        idle += 1
        await asyncio.sleep(0.1 if idle < 8 else 0.25)

    row = await harness.match_row(match_id=match_id)
    status = row["status"] if row is not None else "missing"
    raise AssertionError(
        f"play_until_finished stuck: match {match_id} status={status!r} "
        f"after {max_steps} steps / {budget_seconds:.0f}s budget\n"
        f"{_dump_thread(harness, thread_id)}"
    )


def is_finished_status(status: str) -> bool:
    return status in _FINISHED
