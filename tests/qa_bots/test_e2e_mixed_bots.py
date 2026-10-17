"""Lobby seating for mixed bot difficulties, then an immediate forfeit."""

from __future__ import annotations

import random

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import (
    forfeit,
    open_settings,
    open_settings_tab,
    play_until_finished,
)
from tests.harness.render import buttons, find_lobby, refresh_message, selects, text

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]


def _component_problems(message: dict) -> list[str]:
    problems = []
    for button in buttons(message):
        label = button.label or ""
        if len(label) > 80:
            problems.append(f"button label {len(label)} > 80: {label!r}")
    for select in selects(message):
        if len(select.options) > 25:
            problems.append(f"{select.source} has {len(select.options)} options")
        for label, value in select.options:
            if len(label) > 100:
                problems.append(f"{select.source} label {len(label)} > 100")
            if len(value) > 100:
                problems.append(f"{select.source} value {len(value)} > 100")
    return problems


async def _open(harness: BotHarness, game_key: str) -> dict:
    await harness.alice.slash("play", game=game_key, channel=harness.games_channel_id)
    await harness.wait_for(
        lambda: any(
            button.source == "join"
            for message in harness.discord.messages_in(harness.games_channel_id)
            for button in buttons(message)
        ),
        timeout=8,
        message=f"{game_key} lobby was not posted",
    )
    return find_lobby(harness, source="join", channel_id=harness.games_channel_id)


async def _add(harness: BotHarness, difficulty: str, number: int = 1) -> None:
    result = await harness.alice.slash(
        "strife",
        "bot add",
        difficulty=difficulty,
        number=number,
    )
    assert harness.shows(result.text(), "lobby.bot_added", count=number), result.text()


async def _ready(harness: BotHarness, lobby: dict):
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        timeout=12,
        message="game thread was not created",
    )
    thread = harness.discord.newest_thread(harness.games_channel_id)
    assert thread is not None

    async def _match_exists() -> bool:
        return await harness.match_row(thread_id=thread.id) is not None

    await harness.wait_for(_match_exists, timeout=8, message="match row was not created")
    return thread


async def _rows(harness: BotHarness, match_id: int):
    return await harness.db.fetch(
        "SELECT seat_index, is_bot, bot_difficulty, display_name, user_id, result "
        "FROM match_players WHERE match_id = $1 ORDER BY seat_index",
        match_id,
    )


async def test_mixed_difficulties_are_seated_and_forfeit_ends(harness: BotHarness) -> None:
    lobby = await _open(harness, "coup")
    for difficulty in ("easy", "medium", "hard"):
        await _add(harness, difficulty)
    lobby = refresh_message(harness, lobby)
    assert not _component_problems(lobby), _component_problems(lobby)
    settings = await open_settings_tab(
        harness.alice, await open_settings(harness.alice, lobby), "general"
    )
    remove = next(select for select in selects(settings) if select.source == "bot_remove")
    assert len(remove.options) == 3, remove.options
    assert not _component_problems(settings), _component_problems(settings)
    thread = await _ready(harness, lobby)
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    bots = [row for row in await _rows(harness, int(match["id"])) if row["is_bot"]]
    assert sorted(row["bot_difficulty"] for row in bots) == ["easy", "hard", "medium"]
    assert len({row["display_name"] for row in bots}) == 3
    await forfeit(harness.alice, thread.id)

    async def _ended() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_ended, timeout=15, message="coup forfeit left the match live")


async def test_chess_capture_priority_bot_seats_and_forfeit(harness: BotHarness) -> None:
    lobby = await _open(harness, "chess")
    settings = await open_settings_tab(
        harness.alice, await open_settings(harness.alice, lobby), "general"
    )
    add = next(select for select in selects(settings) if select.source == "bot_add")
    values = {value for _label, value in add.options}
    assert "capture-priority" in values, add.options
    assert "random" in values
    assert not _component_problems(settings)
    await _add(harness, "capture-priority")
    thread = await _ready(harness, lobby)
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None
    bots = [row for row in await _rows(harness, int(match["id"])) if row["is_bot"]]
    assert [row["bot_difficulty"] for row in bots] == ["capture-priority"]
    await forfeit(harness.alice, thread.id)

    async def _ended() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_ended, timeout=15, message="chess forfeit left the match live")


async def test_full_mafia_bot_table_renders_and_forfeits(harness: BotHarness) -> None:
    lobby = await _open(harness, "mafia")
    difficulties = ("easy", "medium", "hard")
    for index in range(11):
        await _add(harness, difficulties[index % 3])
    lobby = refresh_message(harness, lobby)
    assert not _component_problems(lobby), _component_problems(lobby)
    settings = await open_settings_tab(
        harness.alice, await open_settings(harness.alice, lobby), "general"
    )
    remove = next(select for select in selects(settings) if select.source == "bot_remove")
    assert len(remove.options) == 11
    assert not any(select.source == "bot_add" for select in selects(settings))
    assert not _component_problems(settings), _component_problems(settings)
    thread = await _ready(harness, lobby)
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    bots = [row for row in await _rows(harness, int(match["id"])) if row["is_bot"]]
    assert len(bots) == 11
    assert set(row["bot_difficulty"] for row in bots) == {"easy", "medium", "hard"}
    await forfeit(harness.alice, thread.id)

    async def _ended() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(_ended, timeout=15, message="mafia forfeit left the match live")


async def test_tictactoe_rematch_keeps_bot_difficulty(harness: BotHarness) -> None:
    lobby = await _open(harness, "tictactoe")
    await _add(harness, "hard")
    thread = await _ready(harness, lobby)
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None
    await play_until_finished(
        harness,
        thread_id=thread.id,
        humans=[harness.alice],
        rng=random.Random(1),
        budget_seconds=25,
    )
    await harness.wait_status(int(match["id"]), "completed")
    first = [row for row in await _rows(harness, int(match["id"])) if row["is_bot"]]
    assert [row["bot_difficulty"] for row in first] == ["hard"]
    assert all(row["result"] in {"win", "loss", "draw"} for row in await _rows(harness, int(match["id"])))

    before = {int(message["id"]) for message in harness.discord.messages_in(harness.games_channel_id)}
    rematch = await harness.wait_live_rematch()
    await harness.alice.click(rematch, source="vote")
    await harness.wait_for(
        lambda: any(
            button.source == "ready"
            for message in harness.discord.messages_in(harness.games_channel_id)
            if int(message["id"]) not in before
            for button in buttons(message)
        ),
        timeout=8,
        message="rematch lobby was not posted",
    )
    lobby = next(
        message
        for message in harness.discord.messages_in(harness.games_channel_id)
        if int(message["id"]) not in before
        and any(button.source == "ready" for button in buttons(message))
    )
    assert "Bot-hard-" in text(lobby), text(lobby)
    thread = await _ready(harness, lobby)
    match = await harness.match_row(thread_id=thread.id)
    assert match is not None and match["status"] == "live"
    bots = [row for row in await _rows(harness, int(match["id"])) if row["is_bot"]]
    assert [row["bot_difficulty"] for row in bots] == ["hard"]
    assert bots[0]["display_name"].startswith("Bot-hard-")
    await forfeit(harness.alice, thread.id)
    await harness.wait_status(int(match["id"]), "abandoned", "completed")
