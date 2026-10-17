"""Shared lookups for adversarial interaction tests. Not a product module."""

from __future__ import annotations

from typing import Any

from tests.harness.bot import BotHarness
from tests.harness.render import buttons, selects, text, walk_components
from tests.harness.users import FakeUser


def board_with_tiles(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    for message in reversed(harness.discord.messages_in(thread_id)):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            return message
    raise AssertionError(f"no 3x3 board in thread {thread_id}")


def message_with_source(
    messages: list[dict[str, Any]], source: str, *, enabled: bool = False
) -> dict[str, Any]:
    for message in reversed(messages):
        for button in buttons(message):
            if button.source == source and (not enabled or not button.disabled):
                return message
        for sel in selects(message):
            if sel.source == source and (not enabled or not sel.disabled):
                return message
    raise AssertionError(f"no message with source {source!r}")


def enabled_sources(message: dict[str, Any], prefix: str) -> list[str]:
    return [
        b.source
        for b in buttons(message)
        if b.source and b.source.startswith(prefix) and not b.disabled
    ]


def actor_user(harness: BotHarness, thread_id: int, users: list[FakeUser]) -> FakeUser:
    session = harness.bot.sessions.get_game(int(thread_id))
    if session is None:
        raise AssertionError(f"no live session in thread {thread_id}")
    current = getattr(session.game, "current", None)
    if current is None:
        raise AssertionError(f"game in {thread_id} has no current seat")
    uid = session.game.players[current].user_id
    for user in users:
        if user.id == uid:
            return user
    raise AssertionError(f"current seat {current} user {uid} is not in {users}")


def component_limit_problems(message: dict[str, Any]) -> list[str]:
    """Discord component limits the compiler is supposed to enforce."""
    problems: list[str] = []

    def walk(node: Any, parent_type: int | None = None) -> None:
        if isinstance(node, list):
            if parent_type == 1:
                n_buttons = sum(
                    1 for c in node if isinstance(c, dict) and c.get("type") == 2
                )
                if n_buttons > 5:
                    problems.append(f"action row has {n_buttons} buttons")
            for child in node:
                walk(child, parent_type)
            return
        if not isinstance(node, dict):
            return
        ctype = node.get("type")
        if ctype == 2:
            label = str(node.get("label") or "")
            if len(label) > 80:
                problems.append(f"button label is {len(label)} chars: {label[:40]!r}")
            custom_id = str(node.get("custom_id") or "")
            if len(custom_id) > 100:
                problems.append(f"custom_id is {len(custom_id)} chars")
        if ctype == 3:
            options = node.get("options") or []
            if len(options) > 25:
                problems.append(
                    f"select {node.get('placeholder')!r} has {len(options)} options"
                )
            for opt in options:
                label = str(opt.get("label") or "")
                value = str(opt.get("value") or "")
                if len(label) > 100:
                    problems.append(f"select label is {len(label)} chars")
                if len(value) > 100:
                    problems.append(f"select value is {len(value)} chars")
        content = node.get("content")
        if isinstance(content, str) and len(content) > 4000:
            problems.append(f"component text is {len(content)} chars")
        for key in ("components",):
            if key in node:
                walk(node[key], int(ctype) if isinstance(ctype, int) else None)

    walk(message.get("components") or [])
    blob = text(message)
    if blob.strip() == "" and not buttons(message) and not selects(message):
        problems.append("empty message (no text and no controls)")
    return problems


def select_by_source(message: dict[str, Any], source: str):
    for sel in selects(message):
        if sel.source == source and sel.custom_id:
            return sel
    raise AssertionError(
        f"no select {source!r}; have {[(s.source, s.placeholder) for s in selects(message)]}"
    )


def button_by_source(message: dict[str, Any], source: str):
    for button in buttons(message):
        if button.source == source and button.custom_id:
            return button
    raise AssertionError(
        f"no button {source!r}; have {[(b.source, b.label, b.disabled) for b in buttons(message)]}"
    )


def decode(harness: BotHarness, custom_id: str):
    return harness.bot.router.encoder.decode(custom_id)


def modal_text_values(modal: dict[str, Any], value: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for item in walk_components(modal.get("components") or []):
        cid = item.get("custom_id")
        if cid and int(item.get("type") or 0) == 4:
            fields[str(cid)] = value
    if not fields:
        raise AssertionError(f"modal has no text inputs: {modal}")
    return fields
