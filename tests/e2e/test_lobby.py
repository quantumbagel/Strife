"""End-to-end lobby and matchmaking through Discord-facing actions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.fake_discord import InteractionResult
from tests.harness.render import buttons, describe, selects, text
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e


def _lobby(
    harness: BotHarness,
    *,
    channel_id: int | None = None,
    message_id: int | None = None,
) -> dict[str, Any]:
    if message_id is not None:
        payload = harness.discord.get_message(int(message_id))
        assert payload is not None, f"lobby message {message_id} is gone"
        return payload
    channel = int(channel_id or harness.games_channel_id)
    for message in reversed(harness.discord.messages_in(channel)):
        if any(b.source == "join" for b in buttons(message)):
            return message
    raise AssertionError(f"no lobby with join control in channel {channel}")


def _refresh(harness: BotHarness, message: dict[str, Any]) -> dict[str, Any]:
    return _lobby(harness, message_id=int(message["id"]))


def _sources(message: dict[str, Any]) -> set[str | None]:
    return {b.source for b in buttons(message)}


def _blob(message: dict[str, Any]) -> str:
    return text(message)


def _seen(user: FakeUser, result: InteractionResult | None = None) -> str:
    payloads: list[dict[str, Any]] = []
    if result is not None:
        payloads.extend(p for p in (result.message, *result.followups) if p)
        blob = "\n".join(_blob(p) for p in payloads if p)
        if blob.strip():
            return blob
    ephemerals = user.ephemerals()
    return _blob(ephemerals[-1]) if ephemerals else ""


def _settings_view(user: FakeUser, result: InteractionResult) -> dict[str, Any]:
    if result.message is not None:
        current = user.harness.discord.get_message(int(result.message["id"]))
        return current or result.message
    for follow in reversed(result.followups):
        current = user.harness.discord.get_message(int(follow["id"]))
        if current is not None:
            return current
    ephemerals = user.ephemerals()
    assert ephemerals, "settings did not open an ephemeral view"
    return ephemerals[-1]


def _parse_settings(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        loaded = json.loads(value)
        assert isinstance(loaded, dict)
        return loaded
    raise AssertionError(f"unexpected settings payload {value!r}")


async def _open_settings(user: FakeUser, lobby: dict[str, Any]) -> dict[str, Any]:
    result = await user.click(_refresh(user.harness, lobby), source="settings")
    return _settings_view(user, result)


_TAB_KEYS = {
    "general": "lobby.settings_tab_general",
    "access": "lobby.settings_tab_access",
    "rules": "lobby.settings_tab_rules",
}


async def _open_settings_tab(
    user: FakeUser, lobby: dict[str, Any], tab: str
) -> dict[str, Any]:
    view = await _open_settings(user, lobby)
    if tab == "general":
        return view
    wanted = user.harness.t(_TAB_KEYS[tab])
    result = await user.click(view, source="tab", label=wanted)
    view = _settings_view(user, result) or view
    return user.harness.discord.get_message(int(view["id"])) or view


async def _create_tictactoe(
    harness: BotHarness, creator: FakeUser, *, private: bool = False
) -> dict[str, Any]:
    options: dict[str, Any] = {"game": "tictactoe"}
    if private:
        options["private"] = True
    await creator.slash("play", channel=harness.games_channel_id, **options)
    return _lobby(harness)


def _other_lobby(harness: BotHarness, exclude_id: int) -> dict[str, Any]:
    candidates = [
        m
        for m in harness.discord.messages_in(harness.games_channel_id)
        if int(m["id"]) != int(exclude_id)
    ]
    for message in candidates:
        if any(b.source == "join" for b in buttons(message)):
            return message
    raise AssertionError("no other lobby with join control")


async def test_play_creates_public_lobby_with_creator_seated(
    harness: BotHarness,
) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = _lobby(harness)
    blob = _blob(lobby)
    sources = _sources(lobby)

    assert harness.shows(blob, "lobby.title", game_name="Tic-Tac-Toe")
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


async def test_join_leave_full_and_already_in_session(harness: BotHarness) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    lobby_id = int(lobby["id"])

    again = await harness.alice.click(lobby, source="join")
    assert harness.shows(_seen(harness.alice, again), "errors.already_in_lobby")
    lobby = _refresh(harness, lobby)
    assert _blob(lobby).count(harness.alice.mention) == 1

    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    blob = _blob(lobby)
    assert harness.bob.mention in blob or harness.bob.name in blob
    assert harness.shows(blob, "lobby.waiting_to_ready", ready=0, total=2)
    assert "join" not in _sources(lobby)
    assert harness.shows(blob, "lobby.lobby_full_join_hint")
    assert "ready" in _sources(lobby)

    full = await harness.carol.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_seen(harness.carol, full), "errors.lobby_full")
    lobby = _refresh(harness, lobby)
    assert harness.carol.mention not in _blob(lobby)

    await harness.bob.click(lobby, source="leave")
    lobby = _refresh(harness, lobby)
    blob = _blob(lobby)
    assert harness.bob.mention not in blob
    assert harness.shows(blob, "lobby.waiting_for_players", count=1, min=2)
    assert "join" in _sources(lobby)

    await harness.bob.click(lobby, source="join")
    await harness.dave.slash("play", game="tictactoe", channel=harness.games_channel_id)
    other = _other_lobby(harness, lobby_id)
    busy = await harness.bob.click(other, source="join")
    assert harness.shows(_seen(harness.bob, busy), "errors.already_in_session")
    other = _refresh(harness, other)
    lobby = _lobby(harness, message_id=lobby_id)
    assert harness.bob.mention in _blob(lobby) or harness.bob.name in _blob(lobby)
    assert harness.bob.mention not in _blob(other)
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0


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
    assert harness.shows(_seen(harness.alice, too_few), "errors.need_players")
    assert harness.discord.newest_thread(harness.games_channel_id) is None

    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = _refresh(harness, lobby)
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
    lobby = _refresh(harness, lobby)
    started = _blob(lobby)
    assert harness.shows(started, "lobby.game_started")
    assert "join" not in _sources(lobby)
    assert "ready" not in _sources(lobby)

    thread = harness.thread_for(harness.games_channel_id, name_contains="Tic-Tac-Toe")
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
    assert harness.shows(_seen(harness.alice, in_match), "errors.already_in_session")
    carol_lobby = _refresh(harness, carol_lobby)
    assert harness.alice.mention not in _blob(carol_lobby)


async def test_add_bot_seat_and_start_with_bot(harness: BotHarness) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    view = await _open_settings_tab(harness.alice, lobby, "general")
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

    lobby = _refresh(harness, lobby)
    blob = _blob(lobby)
    assert "Bot-" in blob
    assert harness.shows(blob, "lobby.waiting_to_ready", ready=0, total=1)
    assert "ready" in _sources(lobby)

    await harness.alice.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="game thread was not created after ready with a bot seat",
    )
    lobby = _refresh(harness, lobby)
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
    assert "Creator" in _blob(lobby)

    outsider = await harness.carol.click(lobby, source="settings")
    assert harness.shows(_seen(harness.carol, outsider), "errors.not_in_lobby")

    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    bob_view = await _open_settings(harness.bob, lobby)
    bob_blob = _blob(bob_view)
    assert harness.shows(bob_blob, "lobby.settings_readonly_hint"), describe(bob_view)
    how_to = harness.t("lobby.how_to_play")
    assert all(
        b.disabled
        for b in buttons(bob_view)
        if (b.source or "") != "tab" and (b.label or "") != how_to
    ), describe(bob_view)
    for sel in selects(bob_view):
        assert sel.disabled, f"non-creator could use {sel.placeholder!r}"
    blocked_option = await harness.bob.slash(
        "strife",
        subcommand="lobby option",
        key="first_move",
        value="creator",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_seen(harness.bob, blocked_option), "lobby.creator_only")

    view = await _open_settings_tab(harness.alice, lobby, "rules")
    option = next(
        (
            sel
            for sel in selects(view)
            if "first move" in (sel.placeholder or "").casefold() or sel.source == "opt"
        ),
        None,
    )
    assert option is not None, describe(view)
    await harness.alice.select(view, ["random"], custom_id=option.custom_id)
    lobby = _refresh(harness, lobby)
    assert "Random" in _blob(lobby)

    await harness.alice.click(lobby, source="ready")
    lobby = _refresh(harness, lobby)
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


async def test_moderation_kick_blacklist_deny_and_stale_deny(
    harness: BotHarness,
) -> None:
    public = await _create_tictactoe(harness, harness.alice)
    await harness.bob.click(public, source="join")
    public = _refresh(harness, public)
    assert harness.bob.mention in _blob(public) or harness.bob.name in _blob(public)

    access = await _open_settings_tab(harness.alice, public, "access")
    kick = next(
        (sel for sel in selects(access) if sel.source == "kick"),
        None,
    )
    assert kick is not None, describe(access)
    await harness.alice.select(access, [str(harness.bob.id)], custom_id=kick.custom_id)
    public = _refresh(harness, public)
    assert harness.bob.mention not in _blob(public)
    assert "join" in _sources(public)

    await harness.bob.click(public, source="join")
    public = _refresh(harness, public)
    assert harness.bob.mention in _blob(public) or harness.bob.name in _blob(public)
    await harness.bob.click(public, source="leave")
    public = _refresh(harness, public)
    assert "join" in _sources(public)

    access = await _open_settings_tab(harness.alice, public, "access")
    banned = await harness.alice.select(
        access,
        [str(harness.carol.id)],
        source="add_blacklist",
    )
    seen_ban = _seen(harness.alice, banned)
    public = _refresh(harness, public)
    blocked = await harness.carol.click(public, source="join")
    blocked_text = _seen(harness.carol, blocked)
    public = _refresh(harness, public)
    assert harness.carol.mention not in _blob(public)
    assert harness.shows(blocked_text, "errors.blacklisted"), blocked_text or seen_ban

    private = await _create_tictactoe(harness, harness.dave, private=True)
    priv_blob = _blob(private)
    assert harness.shows(priv_blob, "lobby.private_indicator")
    join_btn = next(b for b in buttons(private) if b.source == "join")
    assert join_btn.label == harness.t("lobby.request_join_button")

    requested = await harness.eve.click(private, source="join")
    assert harness.shows(_seen(harness.eve, requested), "lobby.request_sent")
    private = _refresh(harness, private)
    assert any(s.source == "approve" for s in selects(private))
    assert any(s.source == "deny" for s in selects(private))

    deny = next(sel for sel in selects(private) if sel.source == "deny")
    await harness.dave.select(private, [str(harness.eve.id)], custom_id=deny.custom_id)
    private = _refresh(harness, private)
    denied = await harness.eve.click(private, source="join")
    assert harness.shows(_seen(harness.eve, denied), "errors.request_denied")
    private = _refresh(harness, private)
    assert harness.eve.mention not in _blob(private)

    requested = await harness.bob.click(private, source="join")
    assert harness.shows(_seen(harness.bob, requested), "lobby.request_sent")
    private = _refresh(harness, private)
    await harness.bob.click(private, source="leave")
    private = _refresh(harness, private)
    stale = await harness.dave.slash(
        "strife",
        subcommand="lobby deny",
        user=str(harness.bob.id),
        channel=harness.games_channel_id,
    )
    stale_text = _seen(harness.dave, stale)
    assert harness.shows(stale_text, "errors.no_pending_request")
    private = _refresh(harness, private)
    join_btn = next(b for b in buttons(private) if b.source == "join")
    assert join_btn.label == harness.t("lobby.request_join_button")
    assert harness.dave.mention in _blob(private) or harness.dave.name in _blob(private)
    rerequest = await harness.bob.click(private, source="join")
    assert harness.shows(_seen(harness.bob, rerequest), "lobby.request_sent")
    private = _refresh(harness, private)
    approve = next(sel for sel in selects(private) if sel.source == "approve")
    await harness.dave.select(
        private, [str(harness.bob.id)], custom_id=approve.custom_id
    )
    private = _refresh(harness, private)
    assert harness.bob.mention in _blob(private) or harness.bob.name in _blob(private)


async def test_creator_cancel_releases_members(harness: BotHarness) -> None:
    lobby = await _create_tictactoe(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    lobby_id = int(lobby["id"])

    view = await _open_settings_tab(harness.alice, lobby, "general")
    end = await harness.alice.click(view, source="end")
    assert harness.shows(_seen(harness.alice, end), "lobby.closed")
    assert harness.discord.get_message(lobby_id) is None
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0

    await harness.bob.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    bob_lobby = _lobby(harness)
    assert harness.bob.mention in _blob(bob_lobby) or harness.bob.name in _blob(
        bob_lobby
    )
    await harness.alice.click(bob_lobby, source="join")
    bob_lobby = _refresh(harness, bob_lobby)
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
    seen = _seen(harness.alice, result)
    assert not harness.shows(seen, "errors.already_in_session")
    new_lobby = _lobby(harness)
    assert int(new_lobby["id"]) != lobby_id
    assert harness.alice.mention in _blob(new_lobby) or harness.alice.name in _blob(
        new_lobby
    )
    await harness.bob.click(new_lobby, source="join")
    new_lobby = _refresh(harness, new_lobby)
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
    seen = _seen(harness.alice, result)
    assert not harness.shows(seen, "errors.already_in_session")
    new_lobby = _lobby(harness, channel_id=other.games_channel_id)
    assert harness.alice.mention in _blob(new_lobby) or harness.alice.name in _blob(
        new_lobby
    )
    await harness.bob.click(new_lobby, source="join")
    new_lobby = _refresh(harness, new_lobby)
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


_NOBOT_TOML = """\
key = "nobot"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_NOBOT_INIT = "from .game import NoBot\nGAME = NoBot\n"

_NOBOT_GAME = """\
from strife.engine import (
    GameContext,
    GameOutcome,
    Move,
    PlayerCount,
    PlayerOrder,
    Result,
    TurnBasedGame,
    game_metadata_from,
)
from strife.presentation.components import LayoutView
from strife.presentation.game_ui import game_container


@game_metadata_from(
    key="nobot",
    name="No Bot",
    summary="Human-only lobby probe",
    description="Two humans; this game does not support bots.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.RANDOM,
)
class NoBot(TurnBasedGame):
    def apply_move(self, move: Move) -> None:
        return

    async def play(self, ctx: GameContext) -> GameOutcome:
        return GameOutcome(
            results={0: Result.WIN, 1: Result.LOSS},
            summary={"winner": 0},
            description="done",
            player_descriptions={0: "Won", 1: "Lost"},
        )

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        view.add_container(game_container(ctx, lead=lead, prefix_emoji=prefix_emoji))
        return view
"""


def _write_nobot(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_NOBOT_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_NOBOT_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_NOBOT_GAME, encoding="utf-8")


async def test_game_without_bots_does_not_offer_add_bot(boot) -> None:
    harness = await boot(
        plugins={"nobot": _write_nobot},
        games={"nobot": {"enabled": True}},
    )
    await harness.alice.slash("play", game="nobot", channel=harness.games_channel_id)
    lobby = _lobby(harness)
    view = await _open_settings_tab(harness.alice, lobby, "general")
    dumped = describe(view)
    assert harness.t("lobby.add_bot_placeholder") not in dumped
    assert not any(sel.source == "bot_add" for sel in selects(view)), dumped
    refused = await harness.alice.slash(
        "strife",
        subcommand="bot add",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_seen(harness.alice, refused), "lobby.game_has_no_bots")
