"""End-to-end lobby and matchmaking through Discord-facing actions."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import open_settings, open_settings_tab
from tests.harness.render import (
    buttons,
    describe,
    find_lobby,
    refresh_message,
    selects,
    text,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


def _sources(message: dict[str, Any]) -> set[str | None]:
    return {b.source for b in buttons(message)}


def _blob(message: dict[str, Any]) -> str:
    return text(message)


def _parse_settings(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        loaded = json.loads(value)
        assert isinstance(loaded, dict)
        return loaded
    raise AssertionError(f"unexpected settings payload {value!r}")


async def _lobby_settings_tab(
    user: FakeUser, lobby: dict[str, Any], tab: str
) -> dict[str, Any]:
    view = await open_settings(user, lobby)
    return await open_settings_tab(user, view, tab)


async def _create_tictactoe(
    harness: BotHarness, creator: FakeUser, *, private: bool = False
) -> dict[str, Any]:
    options: dict[str, Any] = {"game": "tictactoe"}
    if private:
        options["private"] = True
    await creator.slash("play", channel=harness.games_channel_id, **options)
    return find_lobby(harness)


async def test_play_creates_public_lobby_with_creator_seated(
    harness: BotHarness,
) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_lobby(harness)
    blob = _blob(lobby)
    sources = _sources(lobby)

    assert harness.shows(blob, "lobby.title", game_name=harness.game_name("tictactoe"))
    assert harness.shows(blob, "lobby.waiting_for_players", count=1, min=2)
    assert harness.shows(blob, "lobby.players_title")
    assert harness.alice.mention in blob or harness.alice.name in blob
    assert harness.t("lobby.not_ready") in blob
    assert "join" in sources
    assert "leave" in sources
    assert "settings" in sources
    assert "ready" not in sources
    assert any(b.url for b in buttons(lobby)), "How to Play link missing"
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0


async def test_creator_join_again_is_rejected(harness: BotHarness) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    again = await harness.alice.click(lobby, source="join")
    assert harness.shows(again.text(), "errors.already_in_lobby")
    lobby = refresh_message(harness, lobby)
    assert _blob(lobby).count(harness.alice.mention) == 1


async def test_second_player_fills_two_seat_lobby(harness: BotHarness) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    blob = _blob(lobby)
    assert harness.bob.mention in blob or harness.bob.name in blob
    assert harness.shows(blob, "lobby.waiting_to_ready", ready=0, total=2)
    assert harness.shows(blob, "lobby.lobby_full_join_hint")
    assert "join" not in _sources(lobby)
    assert "ready" in _sources(lobby)


async def test_join_full_lobby_is_rejected(harness: BotHarness) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    full = await harness.carol.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(full.text(), "errors.lobby_full")
    lobby = refresh_message(harness, lobby)
    assert harness.carol.mention not in _blob(lobby)


async def test_leave_reopens_seat(harness: BotHarness) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    await harness.bob.click(refresh_message(harness, lobby), source="leave")
    lobby = refresh_message(harness, lobby)
    blob = _blob(lobby)
    assert harness.bob.mention not in blob
    assert harness.shows(blob, "lobby.waiting_for_players", count=1, min=2)
    assert "join" in _sources(lobby)


async def test_ready_starts_only_when_min_players_all_ready(
    harness: BotHarness,
) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    assert "ready" not in _sources(lobby)

    too_few = await harness.alice.slash(
        "strife",
        subcommand="lobby ready",
        channel=harness.games_channel_id,
    )
    assert harness.shows(too_few.text(), "errors.need_players")
    assert harness.discord.newest_thread(harness.games_channel_id) is None

    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = refresh_message(harness, lobby)
    blob = _blob(lobby)
    assert harness.shows(blob, "lobby.waiting_to_ready", ready=1, total=2)
    assert harness.t("lobby.ready") in blob
    assert harness.t("lobby.not_ready") in blob
    assert harness.discord.newest_thread(harness.games_channel_id) is None
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0

    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="game thread was not created after both players readied",
    )
    lobby = refresh_message(harness, lobby)
    started = _blob(lobby)
    assert harness.shows(started, "lobby.game_started")
    assert "join" not in _sources(lobby)
    assert "ready" not in _sources(lobby)

    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
    thread_messages = harness.thread_messages(thread.id)
    assert thread_messages, "game thread has no messages"
    board = None
    for message in reversed(thread_messages):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            board = message
            break
    assert board is not None, f"no 3x3 board in thread {thread.id}"
    assert any(
        not b.disabled for b in buttons(board) if (b.source or "").startswith("tile_")
    )

    match = await harness.db.fetchrow(
        "SELECT id, game_key, status, thread_id FROM matches WHERE game_key = 'tictactoe'"
    )
    assert match is not None
    assert match["status"] == "live"
    assert int(match["thread_id"]) == thread.id
    players = await harness.db.fetch(
        "SELECT user_id, is_bot FROM match_players WHERE match_id = $1",
        match["id"],
    )
    user_ids = {row["user_id"] for row in players if row["user_id"] is not None}
    assert user_ids == {harness.alice.id, harness.bob.id}

    carol_lobby = await _create_tictactoe(harness, harness.carol)
    in_match = await harness.alice.click(carol_lobby, source="join")
    assert harness.shows(in_match.text(), "errors.already_in_session")
    carol_lobby = refresh_message(harness, carol_lobby)
    assert harness.alice.mention not in _blob(carol_lobby)


async def test_add_bot_seat_and_start_with_bot(harness: BotHarness) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    view = await _lobby_settings_tab(harness.alice, lobby, "general")
    dumped = describe(view)
    assert harness.t("lobby.add_bot_placeholder") in dumped
    bot_select = next(
        (sel for sel in selects(view) if sel.source == "bot_add"),
        None,
    )
    assert bot_select is not None, dumped
    assert bot_select.options
    await harness.alice.select(
        view, [bot_select.options[0][1]], custom_id=bot_select.custom_id
    )

    lobby = refresh_message(harness, lobby)
    blob = _blob(lobby)
    assert "Bot-" in blob
    assert harness.shows(blob, "lobby.waiting_to_ready", ready=0, total=1)
    assert "ready" in _sources(lobby)

    await harness.alice.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="game thread was not created after ready with a bot seat",
    )
    lobby = refresh_message(harness, lobby)
    assert harness.shows(_blob(lobby), "lobby.game_started")

    match = await harness.db.fetchrow(
        "SELECT id, status FROM matches WHERE game_key = 'tictactoe'"
    )
    assert match is not None
    assert match["status"] == "live"
    rows = await harness.db.fetch(
        "SELECT user_id, is_bot, bot_difficulty, display_name "
        "FROM match_players WHERE match_id = $1 ORDER BY seat_index",
        match["id"],
    )
    assert len(rows) == 2
    humans = [r for r in rows if not r["is_bot"]]
    bots = [r for r in rows if r["is_bot"]]
    assert len(humans) == 1 and humans[0]["user_id"] == harness.alice.id
    assert len(bots) == 1
    assert bots[0]["user_id"] is None
    assert bots[0]["bot_difficulty"]
    assert "Bot-" in (bots[0]["display_name"] or "")


async def test_settings_creator_only_and_applied_in_started_match(
    harness: BotHarness,
) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    assert "First Move: Host" in _blob(lobby)

    outsider = await harness.carol.click(lobby, source="settings")
    assert harness.shows(outsider.text(), "errors.not_in_lobby")

    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    bob_view = await open_settings(harness.bob, lobby)
    bob_blob = _blob(bob_view)
    assert harness.shows(bob_blob, "lobby.settings_readonly_hint"), describe(bob_view)
    assert "First Move: Host" in bob_blob
    assert not buttons(bob_view) and not selects(bob_view), describe(bob_view)
    blocked_option = await harness.bob.slash(
        "strife",
        subcommand="lobby option",
        key="first_move",
        value="creator",
        channel=harness.games_channel_id,
    )
    assert harness.shows(blocked_option.text(), "lobby.creator_only")

    view = await _lobby_settings_tab(harness.alice, lobby, "rules")
    option = next(
        (sel for sel in selects(view) if sel.source == "opt"),
        None,
    )
    assert option is not None, describe(view)
    await harness.alice.select(view, ["random"], custom_id=option.custom_id)
    lobby = refresh_message(harness, lobby)
    assert "Random" in _blob(lobby)

    await harness.alice.click(lobby, source="ready")
    lobby = refresh_message(harness, lobby)
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="match did not start after applying lobby settings",
    )
    match = await harness.db.fetchrow(
        "SELECT settings, status FROM matches WHERE game_key = 'tictactoe'"
    )
    assert match is not None
    assert match["status"] == "live"
    settings = _parse_settings(match["settings"])
    assert settings.get("first_move") == "random"


async def test_access_tab_kick_removes_player_who_may_rejoin(
    harness: BotHarness,
) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    access = await _lobby_settings_tab(harness.alice, lobby, "access")
    kick = next((sel for sel in selects(access) if sel.source == "kick"), None)
    assert kick is not None, describe(access)
    await harness.alice.select(access, [str(harness.bob.id)], custom_id=kick.custom_id)
    lobby = refresh_message(harness, lobby)
    assert harness.bob.mention not in _blob(lobby)
    assert "join" in _sources(lobby)

    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    assert harness.bob.mention in _blob(lobby) or harness.bob.name in _blob(lobby)


async def test_access_tab_blacklist_blocks_join(harness: BotHarness) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    access = await _lobby_settings_tab(harness.alice, lobby, "access")
    await harness.alice.select(access, [str(harness.carol.id)], source="add_blacklist")
    blocked = await harness.carol.click(refresh_message(harness, lobby), source="join")
    assert harness.shows(blocked.text(), "errors.blacklisted")
    lobby = refresh_message(harness, lobby)
    assert harness.carol.mention not in _blob(lobby)


async def test_creator_cancel_releases_members(harness: BotHarness) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    lobby_id = int(lobby["id"])

    view = await _lobby_settings_tab(harness.alice, lobby, "general")
    prompt = await harness.alice.click(view, source="end")
    assert harness.shows(
        prompt.text(),
        "lobby.confirm_end_title",
        game_name=harness.game_name("tictactoe"),
    )
    assert harness.discord.get_message(lobby_id) is not None
    assert harness.bot.sessions.location_of(harness.bob.id) is not None
    end = await harness.alice.click(
        refresh_message(harness, view), source="confirm_end"
    )
    assert harness.shows(end.text(), "lobby.closed")
    assert harness.discord.get_message(lobby_id) is None
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0

    await harness.bob.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    bob_lobby = find_lobby(harness)
    assert harness.bob.mention in _blob(bob_lobby) or harness.bob.name in _blob(
        bob_lobby
    )
    await harness.alice.click(bob_lobby, source="join")
    bob_lobby = refresh_message(harness, bob_lobby)
    assert harness.alice.mention in _blob(bob_lobby) or harness.alice.name in _blob(
        bob_lobby
    )


async def test_deleting_lobby_message_closes_lobby_and_releases_members(
    harness: BotHarness,
) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    lobby_id = int(lobby["id"])
    harness.discord.user_delete_message(lobby_id)
    await harness.settle()
    assert harness.discord.get_message(lobby_id) is None

    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    seen = result.text()
    assert not harness.shows(seen, "errors.already_in_session")
    new_lobby = find_lobby(harness)
    assert int(new_lobby["id"]) != lobby_id
    assert harness.alice.mention in _blob(new_lobby) or harness.alice.name in _blob(
        new_lobby
    )
    await harness.bob.click(new_lobby, source="join")
    new_lobby = refresh_message(harness, new_lobby)
    assert harness.bob.mention in _blob(new_lobby) or harness.bob.name in _blob(
        new_lobby
    )


async def test_deleting_channel_closes_lobby_and_releases_members(
    harness: BotHarness,
) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    other = await harness.add_guild("Spare Server", users=[harness.alice, harness.bob])
    harness.discord.user_delete_channel(harness.games_channel_id)
    await harness.settle()

    result = await harness.alice.slash(
        "play", game="tictactoe", channel=other.games_channel_id
    )
    seen = result.text()
    assert not harness.shows(seen, "errors.already_in_session")
    new_lobby = find_lobby(harness, channel_id=other.games_channel_id)
    assert harness.alice.mention in _blob(new_lobby) or harness.alice.name in _blob(
        new_lobby
    )
    await harness.bob.click(new_lobby, source="join")
    new_lobby = refresh_message(harness, new_lobby)
    assert harness.bob.mention in _blob(new_lobby) or harness.bob.name in _blob(
        new_lobby
    )
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0


async def test_play_autocomplete_returns_enabled_games_only(
    harness: BotHarness,
) -> None:
    choices = await harness.alice.autocomplete("play", focused="game")
    values = {str(c.get("value") or "") for c in choices}
    names = {str(c.get("name") or "") for c in choices}
    assert "tictactoe" in values
    assert "connect_four" in values
    assert "liars_dice" in values
    assert "test" not in values
    assert not any(name.casefold() == "api test" for name in names)

    filtered = await harness.alice.autocomplete("play", focused="game", game="tic")
    filtered_values = {str(c.get("value") or "") for c in filtered}
    assert "tictactoe" in filtered_values
    assert "test" not in filtered_values
