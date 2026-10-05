"""Read what users see from stored Discord message payloads."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import msgpack

_BUTTON = 2
_STRING_SELECT = 3
_USER_SELECT = 5
_ROLE_SELECT = 6
_MENTIONABLE_SELECT = 7
_CHANNEL_SELECT = 8
_SECTION = 9
_TEXT_DISPLAY = 10
_CONTAINER = 17
_LABEL = 18
_SELECT_TYPES = {
    _STRING_SELECT,
    _USER_SELECT,
    _ROLE_SELECT,
    _MENTIONABLE_SELECT,
    _CHANNEL_SELECT,
}

_custom_id_decoder: Callable[[str], Any] | None = None


def set_custom_id_decoder(decode: Callable[[str], Any] | None) -> None:
    """Install the live bot CustomIdEncoder.decode (compact ids need its cache)."""
    global _custom_id_decoder
    _custom_id_decoder = decode


@dataclass(frozen=True)
class ButtonInfo:
    label: str | None
    emoji: str | None
    custom_id: str | None
    disabled: bool
    style: int
    source: str | None
    url: str | None = None


@dataclass(frozen=True)
class SelectInfo:
    custom_id: str | None
    placeholder: str | None
    disabled: bool
    options: list[tuple[str, str]]
    component_type: int
    source: str | None
    min_values: int = 1
    max_values: int = 1


def walk_components(node: Any) -> list[dict[str, Any]]:
    """Flatten nested components-v2 trees into a list of component dicts."""
    found: list[dict[str, Any]] = []

    def _walk(item: Any) -> None:
        if isinstance(item, list):
            for child in item:
                _walk(child)
            return
        if not isinstance(item, dict):
            return
        found.append(item)
        if "accessory" in item:
            _walk(item["accessory"])
        if "component" in item:
            _walk(item["component"])
        if "components" in item:
            _walk(item["components"])

    _walk(node)
    return found


def decode_source(custom_id: str | None) -> str | None:
    """Extract the signed custom_id ``source``, including compact ``~token`` ids."""
    if not custom_id:
        return None
    decoder = _custom_id_decoder
    if decoder is not None:
        try:
            route = decoder(custom_id)
            source = getattr(route, "source", None)
            if source is not None:
                return str(source)
        except Exception:  # noqa: BLE001 — display helper, never fail the suite
            pass
    if ":" not in custom_id or "/" not in custom_id:
        return None
    try:
        _prefix, rest = custom_id.split(":", 1)
        _rid, _, body = rest.partition("/")
        payload_part, _, _sig = body.rpartition(".")
        if not payload_part or payload_part.startswith("~"):
            return None
        pad = "=" * (-len(payload_part) % 4)
        raw = base64.urlsafe_b64decode(payload_part + pad)
        data = msgpack.unpackb(raw, raw=False, strict_map_key=False)
        if isinstance(data, dict):
            source = data.get("s")
            return str(source) if source is not None else None
    except Exception:  # noqa: BLE001 — display helper, never fail the suite
        return None
    return None


def _emoji_text(emoji: Any) -> str | None:
    if emoji is None:
        return None
    if isinstance(emoji, str):
        return emoji
    if isinstance(emoji, dict):
        name = emoji.get("name")
        return str(name) if name is not None else None
    return str(emoji)


def private_blob(user: Any) -> str:
    """Flatten a user's DMs and ephemerals into one search string."""
    dms = user.dms() if callable(getattr(user, "dms", None)) else ()
    eph = user.ephemerals() if callable(getattr(user, "ephemerals", None)) else ()
    return "\n".join(text(m) for m in (*dms, *eph))


def text(message: dict[str, Any]) -> str:
    """Flatten content, embeds, and text-display components into one string."""
    parts: list[str] = []
    content = message.get("content") or ""
    if content:
        parts.append(str(content))
    for embed in message.get("embeds") or []:
        if not isinstance(embed, dict):
            continue
        for key in ("title", "description"):
            value = embed.get(key)
            if value:
                parts.append(str(value))
        for field in embed.get("fields") or []:
            name = field.get("name")
            value = field.get("value")
            if name:
                parts.append(str(name))
            if value:
                parts.append(str(value))
    for component in walk_components(message.get("components") or []):
        if component.get("type") == _TEXT_DISPLAY:
            value = component.get("content") or component.get("markdown_content")
            if value:
                parts.append(str(value))
    return "\n".join(parts)


def describe(message: dict[str, Any]) -> str:
    """Dump content/embeds/text displays plus buttons and selects for assertion messages."""
    lines = [text(message)]
    for button in buttons(message):
        state = " disabled" if button.disabled else ""
        label = button.label or button.emoji or button.custom_id or "?"
        lines.append(
            f"button{state}: {label!s} source={button.source!r} id={button.custom_id!r}"
        )
    for sel in selects(message):
        state = " disabled" if sel.disabled else ""
        opts = ", ".join(f"{lab}={val}" for lab, val in sel.options)
        lines.append(
            f"select{state}: {sel.placeholder or sel.custom_id} "
            f"source={sel.source!r} min={sel.min_values} max={sel.max_values} "
            f"options=[{opts}]"
        )
    return "\n".join(line for line in lines if line)


def buttons(message: dict[str, Any]) -> list[ButtonInfo]:
    out: list[ButtonInfo] = []
    for component in walk_components(message.get("components") or []):
        if component.get("type") != _BUTTON:
            continue
        custom_id = component.get("custom_id")
        out.append(
            ButtonInfo(
                label=component.get("label"),
                emoji=_emoji_text(component.get("emoji")),
                custom_id=custom_id,
                disabled=bool(component.get("disabled", False)),
                style=int(component.get("style") or 1),
                source=decode_source(custom_id),
                url=component.get("url"),
            )
        )
    return out


def selects(message: dict[str, Any]) -> list[SelectInfo]:
    out: list[SelectInfo] = []
    for component in walk_components(message.get("components") or []):
        ctype = component.get("type")
        if ctype not in _SELECT_TYPES:
            continue
        custom_id = component.get("custom_id")
        options = [
            (str(opt.get("label") or ""), str(opt.get("value") or ""))
            for opt in component.get("options") or []
        ]
        out.append(
            SelectInfo(
                custom_id=custom_id,
                placeholder=component.get("placeholder"),
                disabled=bool(component.get("disabled", False)),
                options=options,
                component_type=int(ctype),
                source=decode_source(custom_id),
                min_values=int(component.get("min_values") or 1),
                max_values=int(component.get("max_values") or 1),
            )
        )
    return out


def latest(channel_messages: list[dict[str, Any]]) -> dict[str, Any]:
    if not channel_messages:
        raise AssertionError("channel has no messages")
    return channel_messages[-1]


def refresh_message(harness: Any, message: dict[str, Any] | int) -> dict[str, Any]:
    """Return the live payload for *message*, failing if Discord deleted it."""
    mid = int(message["id"] if isinstance(message, dict) else message)
    current = harness.discord.get_message(mid)
    if current is None:
        raise AssertionError(f"message {mid} is gone")
    return current


def find_lobby(
    harness: Any,
    *,
    source: str = "join",
    channel_id: int | None = None,
    message_id: int | None = None,
) -> dict[str, Any]:
    """Return a lobby message that currently has a control with *source*."""
    if message_id is not None:
        return refresh_message(harness, int(message_id))
    channel = int(channel_id or harness.games_channel_id)
    for message in reversed(harness.discord.messages_in(channel)):
        if any(button.source == source for button in buttons(message)):
            return message
        if any(sel.source == source for sel in selects(message)):
            return message
    raise AssertionError(f"no lobby with source={source!r} in channel {channel}")


def find_board(
    harness: Any,
    thread_id: int,
    *,
    source_prefix: str,
    count: int | None = None,
) -> dict[str, Any]:
    """Most recent public thread message whose buttons use *source_prefix*."""
    for message in reversed(harness.thread_messages(int(thread_id))):
        found = [
            button
            for button in buttons(message)
            if (button.source or "").startswith(source_prefix)
        ]
        if not found:
            continue
        if count is None or len(found) == int(count):
            return message
    extra = f" count={count}" if count is not None else ""
    raise AssertionError(f"no board with {source_prefix}*{extra} in thread {thread_id}")


def find_live_rematch(
    harness: Any,
    *,
    exclude_ids: set[int] | None = None,
    channel_id: int | None = None,
) -> dict[str, Any]:
    """Most recent rematch offer with an enabled vote control (skips disabled/expired)."""
    skip = exclude_ids or set()
    channel = int(channel_id or harness.games_channel_id)
    for message in reversed(harness.discord.messages_in(channel)):
        if int(message["id"]) in skip:
            continue
        votes = [button for button in buttons(message) if button.source == "vote"]
        if votes and any(not button.disabled for button in votes):
            return message
    raise AssertionError("no live rematch offer")


def all_public_text(
    harness: Any,
    channel_or_thread_id: int,
    include_deleted: bool = True,
) -> str:
    """Flatten every revision of every public message in *channel_or_thread_id*.

    Skips ephemerals and DM channels. *include_deleted* keeps revisions of
    messages that were later deleted.
    """
    fake = harness.discord
    channel = fake.channels.get(int(channel_or_thread_id))
    if channel is not None and channel.type == 1:
        return ""
    chunks: list[str] = []
    for mid in fake._channel_messages.get(int(channel_or_thread_id), []):
        stored = fake.messages.get(mid)
        if stored is None or stored.ephemeral:
            continue
        if stored.deleted and not include_deleted:
            continue
        revisions = stored.revisions or [stored.payload]
        for revision in revisions:
            blob = text(revision)
            if blob:
                chunks.append(blob)
    return "\n".join(chunks)


def find_message(
    channel_messages: list[dict[str, Any]],
    *,
    contains: str | None = None,
    source: str | None = None,
    button_label: str | None = None,
) -> dict[str, Any]:
    """Return the most recent matching message in *channel_messages*.

    Prefer *source* (button or select custom-id source) over user-facing labels.
    """
    for message in reversed(channel_messages):
        blob = text(message)
        if contains is not None and contains not in blob:
            continue
        if source is not None:
            has_source = any(b.source == source for b in buttons(message)) or any(
                sel.source == source for sel in selects(message)
            )
            if not has_source:
                continue
        if button_label is not None and not any(
            (b.label or "") == button_label for b in buttons(message)
        ):
            continue
        return message
    extras = []
    if contains is not None:
        extras.append(f"contains={contains!r}")
    if source is not None:
        extras.append(f"source={source!r}")
    if button_label is not None:
        extras.append(f"button_label={button_label!r}")
    raise AssertionError("no message matched " + (", ".join(extras) or "any filter"))


def tile_button(message: dict[str, Any], col: int, row: int) -> ButtonInfo:
    source = f"tile_{col}{row}"
    for button in buttons(message):
        if button.source == source:
            return button
    raise AssertionError(f"no board tile {source} on message {message.get('id')}")


def find_button(
    message: dict[str, Any], *, source: str | None = None, label: str | None = None
) -> ButtonInfo:
    """First button matching *source* and/or *label*."""
    for button in buttons(message):
        if source is not None and button.source != source:
            continue
        if label is not None and (button.label or "") != label:
            continue
        return button
    raise AssertionError(
        f"no button source={source!r} label={label!r} "
        f"available={[(b.source, b.label, b.disabled) for b in buttons(message)]}"
    )


def has_source(message: dict[str, Any], source: str, *, enabled: bool = True) -> bool:
    """Whether a button or select with *source* is present (and enabled, by default)."""
    for button in buttons(message):
        if button.source == source:
            return (not button.disabled) if enabled else True
    for sel in selects(message):
        if sel.source == source:
            return (not sel.disabled) if enabled else True
    return False


def enabled_select(message: dict[str, Any], source: str) -> SelectInfo | None:
    for sel in selects(message):
        if sel.source == source and not sel.disabled and sel.custom_id:
            return sel
    return None


def custom_id_for(message: dict[str, Any], source: str) -> str:
    """The custom_id of the first button or select with *source*."""
    for button in buttons(message):
        if button.source == source and button.custom_id:
            return button.custom_id
    for sel in selects(message):
        if sel.source == source and sel.custom_id:
            return sel.custom_id
    raise AssertionError(f"no custom_id for source={source!r}")


def modal_fields(modal: dict[str, Any], value: str) -> dict[str, str]:
    """Fill every text input of *modal* with *value*."""
    fields: dict[str, str] = {}
    for item in walk_components(modal.get("components") or []):
        if int(item.get("type") or 0) == 4 and item.get("custom_id"):
            fields[str(item["custom_id"])] = value
    assert fields, f"modal has no text inputs: {modal}"
    return fields


def shows_user(message: dict[str, Any], user: Any) -> bool:
    """Whether *message* mentions *user* or shows their name."""
    blob = text(message)
    return user.mention in blob or user.name in blob


def select_type(message: dict[str, Any], source: str) -> int:
    """Discord component type of the select with *source* (string, user, channel…)."""
    match = next((sel for sel in selects(message) if sel.source == source), None)
    if match is None:
        raise AssertionError(f"no select source={source!r}")
    return int(match.component_type)


def tictactoe_board(harness: Any, thread_id: int) -> dict[str, Any]:
    """The latest nine-tile tic-tac-toe board in *thread_id*."""
    return find_board(harness, thread_id, source_prefix="tile_", count=9)
