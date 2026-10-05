"""End-to-end /strife lobby commands, lobby controls, autocomplete, and lobby flow."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from discord.app_commands import Group

from strife.commands.autocomplete import NOTICE_PREFIX
from tests.harness.bot import BotHarness
from tests.harness.fake_discord import InteractionResult, StoredChannel
from tests.harness.render import buttons, selects, text, walk_components
from tests.harness.users import FakeUser, _lookup_command, _nest_command_data

pytestmark = pytest.mark.e2e

_WIN_MOVES = ((0, 0), (1, 0), (1, 1), (2, 0), (2, 2))

_PLUGIN_TOML = """\
key = "{key}"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_PLUGIN_INIT = "from .game import PluginGame\nGAME = PluginGame\n"

_PLUGIN_GAME = """\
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
from strife.presentation.components import ActionRow, Button, ButtonStyle, LayoutView
from strife.presentation.game_ui import action_status, add_controls, game_container


@game_metadata_from(
    key="{key}",
    name="{name}",
    summary="Lobby-command probe plugin.",
    description="Tiny plugin used by lobby command e2e tests.",
    player_count={player_count},
    player_order=PlayerOrder.{order},
    {bots}
)
class PluginGame(TurnBasedGame):
    def apply_move(self, move: Move) -> None:
        return

    async def play(self, ctx: GameContext) -> GameOutcome:
        await self.take_turn(ctx, {{"pass"}})
        winner = self.players[0].seat
        return GameOutcome(
            results={{
                p.seat: (Result.WIN if p.seat == winner else Result.LOSS)
                for p in self.players
            }},
            summary={{"winner": winner}},
            description="probe finished",
            player_descriptions={{
                p.seat: ("Won" if p.seat == winner else "Lost") for p in self.players
            }},
        )

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(
            ctx,
            lead=lead or action_status(ctx, self.players[0]),
            prefix_emoji=prefix_emoji,
        )
        row = ActionRow()
        row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view
"""


def _write_plugin(
    dest: Path,
    *,
    key: str,
    name: str,
    order: str,
    player_count: str,
    bots: str = "",
) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_PLUGIN_TOML.format(key=key), encoding="utf-8")
    (dest / "__init__.py").write_text(_PLUGIN_INIT, encoding="utf-8")
    (dest / "game.py").write_text(
        _PLUGIN_GAME.format(
            key=key,
            name=name,
            order=order,
            player_count=player_count,
            bots=bots,
        ),
        encoding="utf-8",
    )


def _write_nobot(dest: Path) -> None:
    _write_plugin(
        dest,
        key="nobot",
        name="No Bot",
        order="RANDOM",
        player_count="PlayerCount(fixed=2)",
    )


def _write_seatfirst(dest: Path) -> None:
    _write_plugin(
        dest,
        key="seatfirst",
        name="Seat First",
        order="CREATOR_FIRST",
        player_count="PlayerCount(fixed=2)",
    )


def _write_seatreversed(dest: Path) -> None:
    _write_plugin(
        dest,
        key="seatreversed",
        name="Seat Reversed",
        order="REVERSED",
        player_count="PlayerCount(minimum=2, maximum=4)",
    )


def _write_seatjoined(dest: Path) -> None:
    _write_plugin(
        dest,
        key="seatjoined",
        name="Seat Joined",
        order="JOINED",
        player_count="PlayerCount(fixed=2)",
    )


def _write_seatopen(dest: Path) -> None:
    _write_plugin(
        dest,
        key="seatopen",
        name="Seat Open",
        order="RANDOM",
        player_count="PlayerCount(minimum=2)",
    )


def _visible(user: FakeUser, result: InteractionResult | None = None) -> str:
    """Text from this interaction, not leftover ephemerals from earlier actions."""

    def _blob(payload: dict[str, Any] | None) -> str:
        if not payload:
            return ""
        mid = int(payload.get("id") or 0)
        live = user.harness.discord.get_message(mid) if mid else None
        return text(live or payload)

    chunks: list[str] = []
    seen: set[int] = set()

    def _add(payload: dict[str, Any] | None) -> None:
        if not payload:
            return
        mid = int(payload.get("id") or 0)
        if mid:
            if mid in seen:
                return
            seen.add(mid)
        blob = _blob(payload)
        if blob:
            chunks.append(blob)

    if result is not None:
        _add(result.message)
        for follow in result.followups:
            _add(follow)
    ephemerals = user.ephemerals()
    if ephemerals:
        _add(ephemerals[-1])
    return "\n".join(chunks)


def _refresh(harness: BotHarness, message: dict[str, Any]) -> dict[str, Any]:
    current = harness.discord.get_message(int(message["id"]))
    assert current is not None, f"message {message['id']} is gone"
    return current


def _lobby(
    harness: BotHarness,
    *,
    channel_id: int | None = None,
    message_id: int | None = None,
) -> dict[str, Any]:
    if message_id is not None:
        return _refresh(harness, {"id": message_id})
    channel = int(channel_id or harness.games_channel_id)
    for message in reversed(harness.discord.messages_in(channel)):
        if any(button.source == "join" for button in buttons(message)):
            return message
    raise AssertionError(f"no lobby with a join control in channel {channel}")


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


async def _open_settings(user: FakeUser, lobby: dict[str, Any]) -> dict[str, Any]:
    result = await user.click(_refresh(user.harness, lobby), source="settings")
    return _settings_view(user, result)


async def _open_tab(
    user: FakeUser, view: dict[str, Any], tab_key: str
) -> dict[str, Any]:
    label = user.harness.t(f"lobby.settings_tab_{tab_key}")
    target = next(
        (
            button
            for button in buttons(view)
            if button.source == "tab" and (button.label or "") == label
        ),
        None,
    )
    if target is None or target.disabled:
        return user.harness.discord.get_message(int(view["id"])) or view
    result = await user.click(view, custom_id=target.custom_id)
    opened = _settings_view(user, result)
    return user.harness.discord.get_message(int(opened["id"])) or opened


def _select(message: dict[str, Any], source: str):
    match = next((sel for sel in selects(message) if sel.source == source), None)
    assert match is not None, f"no select source={source!r} on {message.get('id')}"
    return match


def _choice_values(choices: list[dict[str, Any]]) -> set[str]:
    return {str(item.get("value") or "") for item in choices}


def _notice_blob(choices: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in choices:
        name = str(item.get("name") or "")
        value = str(item.get("value") or "")
        parts.append(name)
        if value.startswith(NOTICE_PREFIX):
            parts.append(value.removeprefix(NOTICE_PREFIX))
    return "\n".join(parts)


def _modal_fields(modal: dict[str, Any], value: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for item in walk_components(modal.get("components") or []):
        if int(item.get("type") or 0) == 4 and item.get("custom_id"):
            fields[str(item["custom_id"])] = value
    assert fields, f"modal has no text inputs: {modal}"
    return fields


def _source_enabled(message: dict[str, Any], source: str) -> bool:
    return any(
        button.source == source and not button.disabled for button in buttons(message)
    )


def _mentions(message: dict[str, Any], user: FakeUser) -> bool:
    blob = text(message)
    return user.mention in blob or user.name in blob


async def _create_lobby(
    harness: BotHarness,
    creator: FakeUser,
    game: str = "tictactoe",
    *,
    private: bool = False,
    channel: int | None = None,
) -> dict[str, Any]:
    options: dict[str, Any] = {"game": game}
    if private:
        options["private"] = True
    await creator.slash("play", channel=channel or harness.games_channel_id, **options)
    return _lobby(harness, channel_id=channel)


async def _free_match(harness: BotHarness, thread_id: int, *users: FakeUser) -> None:
    row = await harness.match_row(thread_id=thread_id)
    if row is None or row["status"] != "live":
        return
    for user in users:
        result = await user.slash("strife", subcommand="forfeit", channel=thread_id)
        blob = _visible(user, result)
        if harness.shows(blob, "errors.not_in_game"):
            continue
        live = await harness.match_row(thread_id=thread_id)
        if live is None or live["status"] != "live":
            break

    async def _idle() -> bool:
        live = await harness.match_row(thread_id=thread_id)
        return live is None or live["status"] != "live"

    await harness.wait_for(
        _idle, timeout=8.0, message="match stayed live after forfeits"
    )


async def _seat(
    harness: BotHarness, lobby: dict[str, Any], *joiners: FakeUser
) -> dict[str, Any]:
    current = _refresh(harness, lobby)
    for joiner in joiners:
        await joiner.click(current, source="join")
        current = _refresh(harness, current)
        assert _mentions(current, joiner)
    return current


async def _slash(
    user: FakeUser,
    *parts: str,
    channel: int | None = None,
    **options: Any,
) -> InteractionResult:
    """Invoke a slash command even when an option is named ``name``.

    FakeUser.slash binds the ``name`` keyword to the command path, so
    ``/strife bot remove name:...`` has to go through this helper.
    """
    command = _lookup_command(user.harness.bot.tree, list(parts))
    if isinstance(command, Group):
        raise AssertionError(f"/{' '.join(parts)} is a group, not a command")
    channel_id = int(channel or user.harness.games_channel_id)
    data = _nest_command_data(list(parts), command, options)
    payload = user._interaction_payload(
        type=2,
        channel_id=channel_id,
        data=user._with_resolved(data, channel_id),
    )
    return await user._dispatch(payload)


async def test_play_creates_public_and_private_lobbies(harness: BotHarness) -> None:
    public = await _create_lobby(harness, harness.alice)
    blob = text(public)
    assert harness.shows(blob, "lobby.title", game_name="Tic-Tac-Toe")
    assert _mentions(public, harness.alice)
    assert _source_enabled(public, "join")
    assert _source_enabled(public, "leave")
    assert _source_enabled(public, "settings")
    assert not any(button.source == "ready" for button in buttons(public))
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0

    private = await _create_lobby(harness, harness.dave, private=True)
    private_blob = text(private)
    assert harness.shows(private_blob, "lobby.private_indicator")
    join = next(button for button in buttons(private) if button.source == "join")
    assert (join.label or "") == harness.t("lobby.request_join_button")


async def test_play_unknown_disabled_busy_and_thread(harness: BotHarness) -> None:
    unknown = await harness.alice.slash(
        "play", game="not-a-game", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, unknown), "errors.unknown_game")
    assert not any(
        button.source == "join"
        for message in harness.discord.messages_in(harness.games_channel_id)
        for button in buttons(message)
    )

    disabled = await harness.alice.slash(
        "play", game="test", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, disabled), "errors.game_disabled")

    lobby = await _create_lobby(harness, harness.alice)
    busy = await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, busy), "errors.already_in_session")
    assert _refresh(harness, lobby)

    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = _refresh(harness, lobby)
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="tictactoe thread missing after ready",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains="Tic-Tac-Toe")
    from_thread = await harness.carol.slash(
        "play", game="connect_four", channel=thread.id
    )
    assert harness.shows(
        _visible(harness.carol, from_thread), "errors.need_text_channel"
    )
    assert harness.discord.newest_thread(harness.games_channel_id).id == thread.id


async def test_play_autocomplete_filters_and_empty(harness: BotHarness, boot) -> None:
    choices = await harness.alice.autocomplete("play", focused="game")
    values = _choice_values(choices)
    assert "tictactoe" in values
    assert "connect_four" in values
    assert "test" not in values

    filtered = await harness.alice.autocomplete("play", focused="game", game="tic")
    assert "tictactoe" in _choice_values(filtered)
    assert "connect_four" not in _choice_values(filtered)

    missing = await harness.alice.autocomplete("play", focused="game", game="zzzz")
    assert missing == []

    empty = await boot(
        games={
            key: {"enabled": False}
            for key in (
                "tictactoe",
                "connect_four",
                "coup",
                "liars_dice",
                "mafia",
                "spyfall",
                "chess",
                "test",
            )
        }
    )
    none = await empty.alice.autocomplete("play", focused="game")
    assert empty.shows(_notice_blob(none), "autocomplete.no_enabled_games")
    submitted = await empty.alice.slash(
        "play",
        game=str(none[0]["value"]),
        channel=empty.games_channel_id,
    )
    assert empty.t("autocomplete.no_enabled_games") in _visible(empty.alice, submitted)
    assert not any(
        button.source == "join"
        for message in empty.discord.messages_in(empty.games_channel_id)
        for button in buttons(message)
    )


async def test_join_leave_ready_slash_and_buttons(harness: BotHarness) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    already = await harness.alice.click(lobby, source="join")
    assert harness.shows(_visible(harness.alice, already), "errors.already_in_lobby")

    missing = await harness.bob.slash(
        "strife",
        subcommand="lobby join",
        creator="not-a-user",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.bob, missing), "errors.unknown_user")

    nobody = await harness.bob.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.eve.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.bob, nobody), "errors.creator_not_hosting")

    joined = await harness.bob.slash(
        "strife",
        subcommand="lobby join",
        creator=f"<@{harness.alice.id}>",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.bob, joined), "lobby.joined")
    lobby = _refresh(harness, lobby)
    assert _mentions(lobby, harness.bob)
    assert not _source_enabled(lobby, "join")

    full = await harness.carol.slash(
        "strife",
        subcommand="lobby join",
        creator=f"<@!{harness.alice.id}>",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.carol, full), "errors.lobby_full")
    assert not _mentions(_refresh(harness, lobby), harness.carol)

    too_few = await harness.dave.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.dave, too_few), "errors.not_in_lobby")

    # Slash toggle announces ready_on; the shared Ready button does not.
    on = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, on), "lobby.ready_on")
    lobby = _refresh(harness, lobby)
    assert harness.shows(text(lobby), "lobby.ready")

    off = await harness.alice.click(lobby, source="ready")
    assert harness.shows(_visible(harness.alice, off), "lobby.ready_off")
    lobby = _refresh(harness, lobby)
    assert "(Waiting)" in text(lobby) or harness.t("lobby.not_ready") in text(lobby)

    again = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, again), "lobby.ready_on")
    off_slash = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, off_slash), "lobby.ready_off")

    left = await harness.bob.slash(
        "strife", subcommand="lobby leave", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.bob, left), "lobby.left")
    lobby = _refresh(harness, lobby)
    assert not _mentions(lobby, harness.bob)
    assert _source_enabled(lobby, "join")

    await harness.bob.click(lobby, source="join")
    other = await _create_lobby(harness, harness.carol, "connect_four")
    busy = await harness.bob.click(other, source="join")
    assert harness.shows(_visible(harness.bob, busy), "errors.already_in_session")
    assert not _mentions(_refresh(harness, other), harness.bob)


async def test_creator_leave_transfers_and_solo_leave_closes(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby_id = int(lobby["id"])
    await harness.bob.click(lobby, source="join")
    await harness.alice.click(_refresh(harness, lobby), source="leave")
    lobby = _refresh(harness, lobby)
    assert not _mentions(lobby, harness.alice)
    assert _mentions(lobby, harness.bob)

    kicked = await harness.bob.slash(
        "strife",
        subcommand="lobby kick",
        user=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.bob, kicked), "errors.kick_target_not_seated")

    closed = await harness.bob.click(lobby, source="leave")
    assert harness.shows(_visible(harness.bob, closed), "lobby.closed")
    assert harness.discord.get_message(lobby_id) is None
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert _lobby(harness)


async def test_kick_end_clear_ready_privacy_and_rules_commands(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = _refresh(harness, lobby)

    not_creator = await harness.bob.slash(
        "strife",
        subcommand="lobby kick",
        user=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.bob, not_creator), "lobby.creator_only")

    self_kick = await harness.alice.slash(
        "strife",
        subcommand="lobby kick",
        user=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, self_kick), "errors.cannot_kick_self")

    missing = await harness.alice.slash(
        "strife",
        subcommand="lobby kick",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(
        _visible(harness.alice, missing), "errors.kick_target_not_seated"
    )

    kicked = await harness.alice.slash(
        "strife",
        subcommand="lobby kick",
        user=str(harness.bob.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, kicked), "lobby.player_kicked")
    lobby = _refresh(harness, lobby)
    assert not _mentions(lobby, harness.bob)
    assert _source_enabled(lobby, "join")

    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    cleared = await harness.alice.slash(
        "strife", subcommand="lobby clear-ready", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, cleared), "lobby.ready_cleared")
    lobby = _refresh(harness, lobby)
    assert harness.t("lobby.ready") not in text(lobby) or harness.shows(
        text(lobby), "lobby.waiting_to_ready", ready="0"
    )

    private = await harness.alice.slash(
        "strife",
        subcommand="lobby privacy",
        private=True,
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, private), "lobby.privacy_updated")
    lobby = _refresh(harness, lobby)
    assert harness.shows(text(lobby), "lobby.private_indicator")

    reset_privacy = await harness.alice.slash(
        "strife", subcommand="lobby reset-privacy", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, reset_privacy), "lobby.privacy_reset")
    lobby = _refresh(harness, lobby)
    assert not harness.shows(text(lobby), "lobby.private_indicator")

    unknown = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="nope",
        value="x",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, unknown), "lobby.unknown_option")

    bad_choice = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="first_move",
        value="diagonal",
        channel=harness.games_channel_id,
    )
    assert harness.shows(
        _visible(harness.alice, bad_choice), "lobby.invalid_option_value"
    )

    set_opt = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="first_move",
        value="random",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, set_opt), "lobby.option_set")
    lobby = _refresh(harness, lobby)
    assert "Random" in text(lobby)

    reset_rules = await harness.alice.slash(
        "strife", subcommand="lobby reset-rules", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, reset_rules), "lobby.rules_reset")

    outsider_end = await harness.bob.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.bob, outsider_end), "lobby.creator_only")
    assert harness.discord.get_message(int(lobby["id"])) is not None

    ended = await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, ended), "lobby.closed")
    assert harness.discord.get_message(int(lobby["id"])) is None


async def test_private_request_approve_deny_preapprove_blacklist_commands(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, "liars_dice", private=True)
    pending = await harness.bob.click(lobby, source="join")
    assert harness.shows(_visible(harness.bob, pending), "lobby.request_sent")
    again = await harness.bob.click(_refresh(harness, lobby), source="join")
    assert harness.shows(_visible(harness.bob, again), "errors.request_pending")

    no_req = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, no_req), "errors.no_pending_request")

    approved = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.bob.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, approved), "lobby.player_approved")
    lobby = _refresh(harness, lobby)
    assert _mentions(lobby, harness.bob)

    public = await _create_lobby(harness, harness.dave)
    not_private = await harness.dave.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.eve,
        channel=harness.games_channel_id,
    )
    assert harness.shows(
        _visible(harness.dave, not_private), "errors.lobby_not_private"
    )
    assert _source_enabled(_refresh(harness, public), "join")

    self_pre = await harness.alice.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.alice,
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, self_pre), "common.error")

    pre = await harness.alice.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.carol,
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, pre), "lobby.player_preapproved")
    seated_revoke = await harness.alice.slash(
        "strife",
        subcommand="lobby revoke-approval",
        user=str(harness.bob.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(
        _visible(harness.alice, seated_revoke), "errors.not_preapproved"
    )
    revoked = await harness.alice.slash(
        "strife",
        subcommand="lobby revoke-approval",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, revoked), "lobby.approval_revoked")

    requested = await harness.carol.click(_refresh(harness, lobby), source="join")
    assert harness.shows(_visible(harness.carol, requested), "lobby.request_sent")
    denied = await harness.alice.slash(
        "strife",
        subcommand="lobby deny",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, denied), "lobby.player_denied")
    lobby = _refresh(harness, lobby)
    blocked = await harness.carol.click(lobby, source="join")
    assert harness.shows(_visible(harness.carol, blocked), "errors.request_denied")

    withdrawn_lobby = await _create_lobby(harness, harness.carol, private=True)
    await harness.eve.click(withdrawn_lobby, source="join")
    withdrawn = await harness.eve.slash(
        "strife", subcommand="lobby leave", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.eve, withdrawn), "lobby.request_withdrawn")
    stale = await harness.carol.slash(
        "strife",
        subcommand="lobby deny",
        user=str(harness.eve.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.carol, stale), "errors.no_pending_request")

    self_ban = await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-add",
        user=harness.alice,
        channel=harness.games_channel_id,
    )
    assert harness.shows(
        _visible(harness.alice, self_ban), "errors.cannot_blacklist_self"
    )
    banned = await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-add",
        user=harness.eve,
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, banned), "lobby.blacklist_added")
    blacklisted = await harness.eve.click(_refresh(harness, lobby), source="join")
    assert harness.shows(_visible(harness.eve, blacklisted), "errors.blacklisted")
    pre_banned = await harness.alice.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.eve,
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, pre_banned), "errors.blacklisted")

    missing_bl = await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-remove",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, missing_bl), "errors.not_blacklisted")
    removed = await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-remove",
        user=str(harness.eve.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, removed), "lobby.blacklist_removed")


async def test_bot_add_remove_and_ready_reset(harness: BotHarness) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    none = await harness.bob.slash(
        "strife", subcommand="bot add", channel=harness.games_channel_id
    )
    blob = _visible(harness.bob, none)
    assert harness.shows(blob, "errors.not_in_lobby") or harness.shows(
        blob, "lobby.creator_only"
    )

    unknown = await harness.alice.slash(
        "strife",
        subcommand="bot add",
        difficulty="legendary",
        channel=harness.games_channel_id,
    )
    assert harness.shows(
        _visible(harness.alice, unknown), "lobby.unknown_bot_difficulty"
    )

    added = await harness.alice.slash(
        "strife",
        subcommand="bot add",
        difficulty="easy",
        number=2,
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, added), "lobby.bot_added")
    lobby = _refresh(harness, lobby)
    blob = text(lobby)
    assert "Bot-easy-1" in blob
    assert _source_enabled(lobby, "ready")

    full = await harness.alice.slash(
        "strife", subcommand="bot add", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, full), "errors.lobby_full_creator")

    missing = await _slash(
        harness.alice,
        "strife",
        "bot",
        "remove",
        name="Bot-missing-1",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, missing), "lobby.bot_not_in_lobby")

    # Tic-tac-toe is full (creator + bot); Ready would start. Cover ready-reset
    # on a 3-seat lobby where one human can ready without launching.
    removed = await _slash(
        harness.alice,
        "strife",
        "bot",
        "remove",
        name="Bot-easy-1",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, removed), "lobby.bot_removed")
    lobby = _refresh(harness, lobby)
    assert "Bot-easy-1" not in text(lobby)

    await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    dice = await _create_lobby(harness, harness.alice, "liars_dice")
    await harness.alice.slash(
        "strife",
        subcommand="bot add",
        difficulty="easy",
        number=2,
        channel=harness.games_channel_id,
    )
    dice = _refresh(harness, dice)
    assert "Bot-easy-1" in text(dice)
    assert "Bot-easy-2" in text(dice)
    dice = await _seat(harness, dice, harness.bob)
    await harness.alice.click(dice, source="ready")
    dice = _refresh(harness, dice)
    assert harness.shows(text(dice), "lobby.ready")
    dropped = await _slash(
        harness.alice,
        "strife",
        "bot",
        "remove",
        name="Bot-easy-1",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, dropped), "lobby.bot_removed")
    dice = _refresh(harness, dice)
    assert harness.shows(text(dice), "lobby.ready_reset_notice")
    assert "Bot-easy-1" not in text(dice)


async def test_liars_dice_option_types_and_clear_ready_button(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, "liars_dice")
    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = _refresh(harness, lobby)
    assert harness.discord.newest_thread(harness.games_channel_id) is None

    bad_bool = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="wild_ones",
        value="maybe",
        channel=harness.games_channel_id,
    )
    assert harness.shows(
        _visible(harness.alice, bad_bool), "lobby.invalid_option_value"
    )
    on = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="wild_ones",
        value="off",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, on), "lobby.option_set")
    lobby = _refresh(harness, lobby)
    assert harness.t("lobby.off_label") in text(lobby)
    assert harness.shows(text(lobby), "lobby.ready_reset_notice")

    bad_int = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="dice_count",
        value="two",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, bad_int), "lobby.invalid_int_option")
    ranged = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="dice_count",
        value="99",
        channel=harness.games_channel_id,
    )
    assert harness.shows(
        _visible(harness.alice, ranged), "lobby.int_option_out_of_range"
    )
    set_int = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="dice_count",
        value="3",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, set_int), "lobby.option_set")
    lobby = _refresh(harness, lobby)
    assert "3" in text(lobby)

    await harness.alice.click(lobby, source="ready")
    lobby = _refresh(harness, lobby)
    assert harness.discord.newest_thread(harness.games_channel_id) is None
    view = await _open_settings(harness.alice, lobby)
    view = await _open_tab(harness.alice, view, "general")
    cleared = await harness.alice.click(view, source="clear_ready")
    assert harness.shows(_visible(harness.alice, cleared), "lobby.ready_cleared")
    lobby = _refresh(harness, lobby)
    assert harness.discord.newest_thread(harness.games_channel_id) is None


async def test_settings_tabs_controls_readonly_and_modals(harness: BotHarness) -> None:
    lobby = await _create_lobby(harness, harness.alice, "chess")
    outsider = await harness.carol.click(lobby, source="settings")
    assert harness.shows(_visible(harness.carol, outsider), "errors.not_in_lobby")

    slash_settings = await harness.alice.slash(
        "strife", subcommand="settings", channel=harness.games_channel_id
    )
    view = _settings_view(harness.alice, slash_settings)
    assert harness.shows(text(view), "lobby.settings_title")

    view = await _open_tab(harness.alice, view, "access")
    assert any(sel.source == "add_blacklist" for sel in selects(view))
    assert harness.shows(text(view), "lobby.kick_empty_hint")

    view = await _open_tab(harness.alice, view, "rules")
    modal_btn = next(button for button in buttons(view) if button.source == "opt_modal")
    opened = await harness.alice.click(view, custom_id=modal_btn.custom_id)
    assert opened.modal, "int option did not open a modal"
    bad = await harness.alice.submit_modal(
        opened, **_modal_fields(opened.modal, "nope")
    )
    assert harness.shows(_visible(harness.alice, bad), "lobby.invalid_int_option")

    opened = await harness.alice.click(
        _refresh(harness, view), custom_id=modal_btn.custom_id
    )
    ranged = await harness.alice.submit_modal(
        opened, **_modal_fields(opened.modal, "999")
    )
    assert harness.shows(
        _visible(harness.alice, ranged), "lobby.int_option_out_of_range"
    )

    opened = await harness.alice.click(
        _refresh(harness, view), custom_id=modal_btn.custom_id
    )
    await harness.alice.submit_modal(opened, **_modal_fields(opened.modal, "10"))
    lobby = _refresh(harness, lobby)
    assert "10" in text(lobby)

    await harness.bob.click(_refresh(harness, lobby), source="join")
    lobby = _refresh(harness, lobby)
    member_view = await _open_settings(harness.bob, lobby)
    assert harness.shows(text(member_view), "lobby.settings_readonly_hint")
    for button in buttons(member_view):
        if button.source == "tab":
            continue
        assert button.disabled, button.source
    for sel in selects(member_view):
        assert sel.disabled, sel.source
    priv = next(sel for sel in selects(member_view) if sel.source == "priv")
    hijack = await harness.bob.click_custom_id(
        member_view, priv.custom_id, component_type=3, values=["private"]
    )
    assert harness.shows(_visible(harness.bob, hijack), "lobby.creator_only")
    assert not harness.shows(text(_refresh(harness, lobby)), "lobby.private_indicator")

    view = await _open_settings(harness.alice, lobby)
    view = await _open_tab(harness.alice, view, "general")
    await harness.alice.select(view, ["private"], source="priv")
    lobby = _refresh(harness, lobby)
    assert harness.shows(text(lobby), "lobby.private_indicator")

    view = await _open_settings(harness.alice, lobby)
    view = await _open_tab(harness.alice, view, "access")
    await harness.alice.select(view, [str(harness.carol.id)], source="preapprove")
    view = _refresh(harness, view)
    await harness.alice.select(view, [str(harness.carol.id)], source="revoke_approval")
    view = await _open_tab(harness.alice, _refresh(harness, view), "access")
    await harness.alice.select(view, [str(harness.dave.id)], source="add_blacklist")
    view = _refresh(harness, view)
    await harness.alice.select(view, [str(harness.dave.id)], source="remove_blacklist")
    view = _refresh(harness, view)
    kick = await harness.alice.select(view, [str(harness.bob.id)], source="kick")
    assert harness.shows(_visible(harness.alice, kick), "lobby.player_kicked")
    lobby = _refresh(harness, lobby)
    assert not _mentions(lobby, harness.bob)

    view = await _open_settings(harness.alice, lobby)
    view = await _open_tab(harness.alice, view, "rules")
    # The reset-rules button rewrites the panel; the slash command is what toasts.
    await harness.alice.click(view, source="reset_rules")
    lobby = _refresh(harness, lobby)
    assert "Clock (minutes): 10" not in text(lobby)

    view = await _open_settings(harness.alice, lobby)
    view = await _open_tab(harness.alice, view, "general")
    await harness.alice.click(view, source="reset_priv")
    lobby = _refresh(harness, lobby)
    assert not harness.shows(text(lobby), "lobby.private_indicator")

    c4 = await _create_lobby(harness, harness.eve, "connect_four")
    c4_view = await _open_settings(harness.eve, c4)
    rule_label = harness.t("lobby.settings_tab_rules")
    assert not any((button.label or "") == rule_label for button in buttons(c4_view))
    no_bots = await harness.eve.slash(
        "strife",
        subcommand="lobby option",
        key="first_move",
        value="random",
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.eve, no_bots), "lobby.unknown_option")


async def test_settings_bot_selects_privacy_end_and_stale_click(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    view = await _open_settings(harness.alice, lobby)
    await harness.alice.select(view, ["easy"], source="bot_add")
    lobby = _refresh(harness, lobby)
    assert "Bot-easy-1" in text(lobby)
    view = await _open_settings(harness.alice, lobby)
    assert any(sel.source == "bot_remove" for sel in selects(view))
    await harness.alice.select(view, ["Bot-easy-1"], source="bot_remove")
    lobby = _refresh(harness, lobby)
    assert "Bot-easy-1" not in text(lobby)

    view = await _open_settings(harness.alice, lobby)
    await harness.alice.select(view, ["easy"], source="bot_add")
    view = await _open_settings(harness.alice, _refresh(harness, lobby))
    assert harness.shows(text(view), "lobby.bots_full_hint")
    assert not any(sel.source == "bot_add" for sel in selects(view))

    view = await _open_settings(harness.alice, lobby)
    ended = await harness.alice.click(view, source="end")
    assert harness.shows(_visible(harness.alice, ended), "lobby.closed")
    assert harness.discord.get_message(int(lobby["id"])) is None


async def test_private_lobby_card_approve_deny_and_leave_withdraw(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, private=True)
    await harness.bob.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    outsider = await harness.carol.select(
        lobby, [str(harness.bob.id)], source="approve"
    )
    assert harness.shows(_visible(harness.carol, outsider), "lobby.creator_only")

    await harness.alice.select(
        _refresh(harness, lobby), [str(harness.bob.id)], source="deny"
    )
    lobby = _refresh(harness, lobby)
    denied = await harness.bob.click(lobby, source="join")
    assert harness.shows(_visible(harness.bob, denied), "errors.request_denied")

    await harness.carol.click(lobby, source="join")
    lobby = _refresh(harness, lobby)
    access = await _open_settings(harness.alice, lobby)
    access = await _open_tab(harness.alice, access, "access")
    assert harness.shows(text(access), "lobby.pending_requests_hint")
    await harness.carol.click(lobby, source="leave")
    lobby = _refresh(harness, lobby)
    assert not any(sel.source == "deny" for sel in selects(lobby))
    stale = await harness.alice.slash(
        "strife",
        subcommand="lobby deny",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, stale), "errors.no_pending_request")

    await harness.dave.click(_refresh(harness, lobby), source="join")
    lobby = _refresh(harness, lobby)
    await harness.alice.select(lobby, [str(harness.dave.id)], source="approve")
    lobby = _refresh(harness, lobby)
    assert _mentions(lobby, harness.dave)
    member_access = await _open_settings(harness.dave, lobby)
    member_access = await _open_tab(harness.dave, member_access, "access")
    assert harness.shows(text(member_access), "lobby.settings_readonly_hint")
    assert harness.shows(text(member_access), "lobby.private_access_summary")

    pre_join = await _create_lobby(harness, harness.eve, private=True)
    await harness.eve.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.bob,
        channel=harness.games_channel_id,
    )
    await harness.bob.click(_refresh(harness, pre_join), source="join")
    assert _mentions(_refresh(harness, pre_join), harness.bob)


async def test_pending_pruned_when_requester_seats_elsewhere(
    harness: BotHarness,
) -> None:
    private = await _create_lobby(harness, harness.alice, private=True)
    await harness.carol.click(private, source="join")
    public = await _create_lobby(harness, harness.dave)
    await harness.carol.click(public, source="join")
    private = _refresh(harness, private)
    assert not any(sel.source == "approve" for sel in selects(private))
    stale = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, stale), "errors.no_pending_request")
    assert _mentions(_refresh(harness, public), harness.carol)


async def test_autostart_when_unready_player_leaves_or_is_removed(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, "liars_dice")
    lobby = await _seat(harness, lobby, harness.bob, harness.carol)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(_refresh(harness, lobby), source="ready")
    await harness.carol.click(_refresh(harness, lobby), source="leave")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="leaving the unready player did not autostart",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains="Liar")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    seats = await harness.player_seats(row["id"])
    assert harness.alice.id in seats and harness.bob.id in seats
    assert harness.carol.id not in seats

    second = await _create_lobby(harness, harness.dave, "liars_dice")
    second = await _seat(harness, second, harness.eve, harness.carol)
    await harness.dave.click(second, source="ready")
    await harness.eve.click(_refresh(harness, second), source="ready")
    await harness.dave.slash(
        "strife",
        subcommand="lobby kick",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    await harness.wait_for(
        lambda: (
            len(
                [
                    ch
                    for ch in harness.discord.channels.values()
                    if ch.parent_id == harness.games_channel_id
                    and ch.type in (10, 11, 12)
                ]
            )
            >= 2
        ),
        message="kicking the unready player did not autostart",
    )


async def test_blacklist_autostart_and_start_abort_restores_lobby(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice, "liars_dice")
    lobby = await _seat(harness, lobby, harness.bob, harness.carol)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(_refresh(harness, lobby), source="ready")
    await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-add",
        user=harness.carol,
        channel=harness.games_channel_id,
    )
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="blacklisting the unready player did not autostart",
    )
    row = await harness.match_row(
        thread_id=harness.thread_for(harness.games_channel_id, name_contains="Liar").id
    )
    assert row is not None and row["status"] == "live"

    other = await _create_lobby(harness, harness.dave)
    other = await _seat(harness, other, harness.eve)
    harness.discord.fail_next(
        "POST",
        "/channels/{channel_id}/messages/{message_id}/threads",
        status=500,
    )
    await harness.dave.click(other, source="ready")
    result = await harness.eve.click(_refresh(harness, other), source="ready")
    blob = _visible(harness.eve, result) + _visible(harness.dave)
    assert harness.shows(blob, "common.error") or harness.shows(
        blob, "lobby.already_dead"
    )
    other = _refresh(harness, other)
    assert _source_enabled(other, "ready")
    assert _mentions(other, harness.dave)
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = 'tictactoe' AND status = 'live'"
        )
        == 0
    )


async def test_in_game_lobby_commands_and_closed_click(harness: BotHarness) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    join_id = next(
        button.custom_id
        for button in buttons(lobby)
        if button.source == "join" and button.custom_id
    )
    lobby = await _seat(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(_refresh(harness, lobby), source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="match did not start",
    )
    in_game = await harness.alice.slash(
        "strife", subcommand="lobby leave", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, in_game), "errors.in_game_use_forfeit")
    settings = await harness.alice.slash(
        "strife", subcommand="settings", channel=harness.games_channel_id
    )
    assert harness.shows(
        _visible(harness.alice, settings), "errors.in_game_use_forfeit"
    )
    stale = await harness.carol.click_custom_id(lobby, join_id)
    assert harness.shows(_visible(harness.carol, stale), "lobby.already_dead")


async def test_restart_closes_open_lobby(harness: BotHarness) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby_id = int(lobby["id"])
    await harness.bob.click(lobby, source="join")
    await harness.restart()
    closed = harness.discord.get_message(lobby_id)
    if closed is not None:
        assert harness.shows(text(closed), "lobby.closed_restart") or not any(
            button.source == "join" and not button.disabled
            for button in buttons(closed)
        )
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert not harness.shows(
        _visible(harness.alice, result), "errors.already_in_session"
    )
    assert _lobby(harness)


async def test_join_message_gone_reports_dead_lobby(harness: BotHarness) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    harness.discord.fail_next(
        "PATCH",
        "/channels/{channel_id}/messages/{message_id}",
        status=404,
    )
    result = await harness.bob.click(lobby, source="join")
    assert harness.shows(_visible(harness.bob, result), "lobby.already_dead")
    await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert _lobby(harness)


async def test_lobby_autocomplete_notices_filters_and_notice_submit(
    harness: BotHarness,
) -> None:
    empty_join = await harness.bob.autocomplete(
        "strife", focused="creator", subcommand="lobby join"
    )
    assert harness.shows(_notice_blob(empty_join), "autocomplete.no_open_lobbies")

    not_creator = await harness.bob.autocomplete(
        "strife", focused="user", subcommand="lobby kick"
    )
    assert harness.shows(_notice_blob(not_creator), "autocomplete.not_creator_kick")
    assert harness.shows(
        _notice_blob(
            await harness.bob.autocomplete(
                "strife", focused="user", subcommand="lobby approve"
            )
        ),
        "autocomplete.not_creator_approve",
    )
    assert harness.shows(
        _notice_blob(
            await harness.bob.autocomplete(
                "strife", focused="user", subcommand="lobby deny"
            )
        ),
        "autocomplete.not_creator_deny",
    )
    assert harness.shows(
        _notice_blob(
            await harness.bob.autocomplete(
                "strife", focused="user", subcommand="lobby revoke-approval"
            )
        ),
        "autocomplete.not_creator_revoke",
    )
    assert harness.shows(
        _notice_blob(
            await harness.bob.autocomplete(
                "strife", focused="user", subcommand="lobby blacklist-remove"
            )
        ),
        "autocomplete.not_creator_unblacklist",
    )
    assert harness.shows(
        _notice_blob(
            await harness.alice.autocomplete(
                "strife", focused="difficulty", subcommand="bot add"
            )
        ),
        "autocomplete.not_creator_add_bots",
    )
    assert harness.shows(
        _notice_blob(
            await harness.alice.autocomplete(
                "strife", focused="name", subcommand="bot remove"
            )
        ),
        "autocomplete.not_creator_remove_bots",
    )
    assert harness.shows(
        _notice_blob(
            await harness.alice.autocomplete(
                "strife", focused="key", subcommand="lobby option"
            )
        ),
        "autocomplete.not_creator_change_options",
    )

    lobby = await _create_lobby(harness, harness.alice)
    creators = await harness.bob.autocomplete(
        "strife", focused="creator", subcommand="lobby join"
    )
    assert str(harness.alice.id) in _choice_values(creators)
    filtered = await harness.bob.autocomplete(
        "strife", focused="creator", subcommand="lobby join", creator="alic"
    )
    assert str(harness.alice.id) in _choice_values(filtered)
    missed = await harness.bob.autocomplete(
        "strife", focused="creator", subcommand="lobby join", creator="zzzz"
    )
    assert missed == []

    kick_empty = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby kick"
    )
    assert harness.shows(_notice_blob(kick_empty), "autocomplete.no_one_to_kick")

    diffs = await harness.alice.autocomplete(
        "strife", focused="difficulty", subcommand="bot add"
    )
    assert "easy" in _choice_values(diffs)
    easy_only = await harness.alice.autocomplete(
        "strife", focused="difficulty", subcommand="bot add", difficulty="ea"
    )
    assert "easy" in _choice_values(easy_only)
    assert "hard" not in _choice_values(easy_only)

    no_bots = await harness.alice.autocomplete(
        "strife", focused="name", subcommand="bot remove"
    )
    assert harness.shows(_notice_blob(no_bots), "autocomplete.no_bots_to_remove")
    await harness.alice.slash(
        "strife",
        subcommand="bot add",
        difficulty="easy",
        channel=harness.games_channel_id,
    )
    names = await harness.alice.autocomplete(
        "strife", focused="name", subcommand="bot remove"
    )
    assert any("Bot-easy" in value for value in _choice_values(names))
    full = await harness.alice.autocomplete(
        "strife", focused="difficulty", subcommand="bot add"
    )
    assert harness.shows(_notice_blob(full), "autocomplete.lobby_full")
    await _slash(
        harness.alice,
        "strife",
        "bot",
        "remove",
        name="Bot-easy-1",
        channel=harness.games_channel_id,
    )

    await harness.bob.click(_refresh(harness, lobby), source="join")
    kickable = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby kick"
    )
    assert str(harness.bob.id) in _choice_values(kickable)
    kick_prefix = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby kick", user="bob"
    )
    assert str(harness.bob.id) in _choice_values(kick_prefix)

    keys = await harness.alice.autocomplete(
        "strife", focused="key", subcommand="lobby option"
    )
    assert "first_move" in _choice_values(keys)
    key_prefix = await harness.alice.autocomplete(
        "strife", focused="key", subcommand="lobby option", key="first"
    )
    assert "first_move" in _choice_values(key_prefix)

    no_key = await harness.alice.autocomplete(
        "strife", focused="value", subcommand="lobby option"
    )
    assert harness.shows(_notice_blob(no_key), "autocomplete.choose_option_key_first")
    unknown = await harness.alice.autocomplete(
        "strife", focused="value", subcommand="lobby option", key="nope", value=""
    )
    assert harness.shows(_notice_blob(unknown), "autocomplete.unknown_option")
    values = await harness.alice.autocomplete(
        "strife",
        focused="value",
        subcommand="lobby option",
        key="first_move",
        value="",
    )
    assert "random" in _choice_values(values)
    value_prefix = await harness.alice.autocomplete(
        "strife",
        focused="value",
        subcommand="lobby option",
        key="first_move",
        value="ra",
    )
    assert "random" in _choice_values(value_prefix)
    assert "creator" not in _choice_values(value_prefix)

    c4 = await _create_lobby(harness, harness.dave, "connect_four")
    no_opts = await harness.dave.autocomplete(
        "strife", focused="key", subcommand="lobby option"
    )
    assert harness.shows(_notice_blob(no_opts), "autocomplete.game_has_no_options")
    await harness.dave.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    assert c4

    dice = await _create_lobby(harness, harness.carol, "liars_dice")
    bools = await harness.carol.autocomplete(
        "strife",
        focused="value",
        subcommand="lobby option",
        key="wild_ones",
        value="on",
    )
    assert "true" in _choice_values(bools)
    ints = await harness.carol.autocomplete(
        "strife",
        focused="value",
        subcommand="lobby option",
        key="dice_count",
        value="5",
    )
    assert "5" in _choice_values(ints)
    await harness.carol.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    assert dice

    private = await _create_lobby(harness, harness.eve, private=True)
    empty_pending = await harness.eve.autocomplete(
        "strife", focused="user", subcommand="lobby approve"
    )
    assert harness.shows(
        _notice_blob(empty_pending), "autocomplete.no_pending_requests"
    )
    await harness.alice.slash(
        "strife", subcommand="lobby leave", channel=harness.games_channel_id
    )
    await harness.alice.click(_refresh(harness, private), source="join")
    pending = await harness.eve.autocomplete(
        "strife", focused="user", subcommand="lobby approve"
    )
    assert str(harness.alice.id) in _choice_values(pending)
    deny = await harness.eve.autocomplete(
        "strife", focused="user", subcommand="lobby deny", user="alic"
    )
    assert str(harness.alice.id) in _choice_values(deny)

    empty_pre = await harness.eve.autocomplete(
        "strife", focused="user", subcommand="lobby revoke-approval"
    )
    assert harness.shows(_notice_blob(empty_pre), "autocomplete.no_preapproved_users")
    await harness.eve.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.bob,
        channel=harness.games_channel_id,
    )
    pre = await harness.eve.autocomplete(
        "strife", focused="user", subcommand="lobby revoke-approval"
    )
    assert str(harness.bob.id) in _choice_values(pre)

    empty_bl = await harness.eve.autocomplete(
        "strife", focused="user", subcommand="lobby blacklist-remove"
    )
    assert harness.shows(_notice_blob(empty_bl), "autocomplete.no_blacklisted_users")
    await harness.eve.slash(
        "strife",
        subcommand="lobby blacklist-add",
        user=harness.carol,
        channel=harness.games_channel_id,
    )
    blocked = await harness.eve.autocomplete(
        "strife", focused="user", subcommand="lobby blacklist-remove"
    )
    assert str(harness.carol.id) in _choice_values(blocked)

    notice = empty_join[0]
    submitted = await harness.bob.slash(
        "strife",
        subcommand="lobby join",
        creator=str(notice["value"]),
        channel=harness.games_channel_id,
    )
    blob = _visible(harness.bob, submitted)
    assert harness.t("autocomplete.no_open_lobbies") in blob
    assert not harness.shows(blob, "lobby.joined")


async def test_replay_autocomplete_empty_notice(harness: BotHarness) -> None:
    none = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay"
    )
    assert harness.shows(_notice_blob(none), "autocomplete.no_completed_matches")


async def test_replay_autocomplete_after_completed_match(harness: BotHarness) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby = await _seat(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(_refresh(harness, lobby), source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="tictactoe thread missing",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains="Tic-Tac-Toe")
    board = None
    for message in reversed(harness.thread_messages(thread.id)):
        tiles = [
            button
            for button in buttons(message)
            if (button.source or "").startswith("tile_")
        ]
        if len(tiles) == 9:
            board = message
            break
    assert board is not None
    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN_MOVES):
        source = f"tile_{col}{row}"
        board = harness.discord.get_message(int(board["id"])) or board
        await actors[i % 2].click(board, source=source)

    async def _done() -> bool:
        row = await harness.match_row(thread_id=thread.id)
        return row is not None and row["status"] == "completed"

    await harness.wait_for(_done, timeout=8.0, message="tictactoe never finished")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    code = row["code"]
    hits = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay", match=code[:2]
    )
    assert code in _choice_values(hits) or any(
        code in str(item.get("name") or "") for item in hits
    )
    missed = await harness.alice.autocomplete(
        "strife", focused="match", subcommand="replay", match="zzzzzz"
    )
    assert missed == [] or all(
        str(item.get("value") or "").startswith(NOTICE_PREFIX) for item in missed
    )


async def test_plugin_seating_nobots_open_lobby_and_overrides(boot) -> None:
    harness = await boot(
        plugins={
            "nobot": _write_nobot,
            "seatfirst": _write_seatfirst,
            "seatreversed": _write_seatreversed,
            "seatjoined": _write_seatjoined,
            "seatopen": _write_seatopen,
        },
        games={
            "nobot": {"enabled": True},
            "seatfirst": {"enabled": True},
            "seatreversed": {"enabled": True},
            "seatjoined": {"enabled": True},
            "seatopen": {"enabled": True},
            "tictactoe": {"settings_overrides": {"first_move": "not-a-choice"}},
            "liars_dice": {
                "settings_overrides": {
                    "dice_count": "4",
                    "wild_ones": "0",
                    "nope": True,
                }
            },
        },
    )

    ttt = await _create_lobby(harness, harness.alice)
    assert "Random" in text(ttt)

    dice = await _create_lobby(harness, harness.dave, "liars_dice")
    blob = text(dice)
    assert "4" in blob
    assert harness.t("lobby.off_label") in blob
    await harness.dave.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )

    await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    nobot = await _create_lobby(harness, harness.alice, "nobot")
    view = await _open_settings(harness.alice, nobot)
    assert not any(sel.source == "bot_add" for sel in selects(view))
    refused = await harness.alice.slash(
        "strife", subcommand="bot add", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, refused), "lobby.game_has_no_bots")
    no_diff = await harness.alice.autocomplete(
        "strife", focused="difficulty", subcommand="bot add"
    )
    assert harness.shows(_notice_blob(no_diff), "autocomplete.game_has_no_bots")
    await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )

    first = await _create_lobby(harness, harness.alice, "seatfirst")
    first = await _seat(harness, first, harness.bob)
    await harness.alice.click(first, source="ready")
    await harness.bob.click(_refresh(harness, first), source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="seatfirst never started",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains="Seat First")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(row["id"])
    assert seats[harness.alice.id] == 0
    assert seats[harness.bob.id] == 1
    await _free_match(harness, thread.id, harness.alice, harness.bob)

    joined = await _create_lobby(harness, harness.carol, "seatjoined")
    joined = await _seat(harness, joined, harness.dave)
    await harness.carol.click(joined, source="ready")
    await harness.dave.click(_refresh(harness, joined), source="ready")
    await harness.wait_for(
        lambda: any(
            "Seat Joined" in (ch.name or "")
            for ch in harness.discord.channels.values()
            if ch.parent_id == harness.games_channel_id
        ),
        message="seatjoined never started",
    )
    joined_thread = harness.thread_for(
        harness.games_channel_id, name_contains="Seat Joined"
    )
    joined_row = await harness.match_row(thread_id=joined_thread.id)
    assert joined_row is not None
    joined_seats = await harness.player_seats(joined_row["id"])
    assert joined_seats[harness.carol.id] == 0
    assert joined_seats[harness.dave.id] == 1
    await _free_match(harness, joined_thread.id, harness.carol, harness.dave)

    reversed_lobby = await _create_lobby(harness, harness.eve, "seatreversed")
    reversed_lobby = await _seat(harness, reversed_lobby, harness.alice, harness.bob)
    await harness.eve.click(reversed_lobby, source="ready")
    await harness.alice.click(_refresh(harness, reversed_lobby), source="ready")
    await harness.bob.click(_refresh(harness, reversed_lobby), source="ready")
    await harness.wait_for(
        lambda: any(
            "Seat Reversed" in (ch.name or "")
            for ch in harness.discord.channels.values()
            if ch.parent_id == harness.games_channel_id
        ),
        message="seatreversed never started",
    )
    rev_thread = harness.thread_for(
        harness.games_channel_id, name_contains="Seat Reversed"
    )
    rev_row = await harness.match_row(thread_id=rev_thread.id)
    assert rev_row is not None
    rev_seats = await harness.player_seats(rev_row["id"])
    assert rev_seats[harness.bob.id] == 0
    assert rev_seats[harness.alice.id] == 1
    assert rev_seats[harness.eve.id] == 2
    await _free_match(harness, rev_thread.id, harness.bob, harness.alice, harness.eve)

    open_lobby = await _create_lobby(harness, harness.carol, "seatopen")
    open_lobby = await _seat(harness, open_lobby, harness.dave, harness.eve)
    assert _source_enabled(_refresh(harness, open_lobby), "join")
    fourth = await harness.alice.click(_refresh(harness, open_lobby), source="join")
    blob = _visible(harness.alice, fourth)
    assert not harness.shows(blob, "errors.lobby_full")
    assert _mentions(_refresh(harness, open_lobby), harness.alice)


async def test_int_option_modal_after_lobby_ends(harness: BotHarness) -> None:
    lobby = await _create_lobby(harness, harness.alice, "chess")
    view = await _open_settings(harness.alice, lobby)
    view = await _open_tab(harness.alice, view, "rules")
    modal_btn = next(button for button in buttons(view) if button.source == "opt_modal")
    opened = await harness.alice.click(view, custom_id=modal_btn.custom_id)
    assert opened.modal
    await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    result = await harness.alice.submit_modal(
        opened, **_modal_fields(opened.modal, "5")
    )
    assert harness.shows(_visible(harness.alice, result), "lobby.already_dead")


async def test_option_selects_on_rules_tab(harness: BotHarness) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby = await _seat(harness, lobby, harness.bob)
    view = await _open_settings(harness.alice, lobby)
    view = await _open_tab(harness.alice, view, "rules")
    await harness.alice.select(view, ["random"], source="opt")
    lobby = _refresh(harness, lobby)
    assert "Random" in text(lobby)

    dice = await _create_lobby(harness, harness.carol, "liars_dice")
    view = await _open_settings(harness.carol, dice)
    view = await _open_tab(harness.carol, view, "rules")
    bool_sel = next(
        sel
        for sel in selects(view)
        if sel.source == "opt" and "true" in dict(sel.options).values()
    )
    await harness.carol.select(view, ["false"], custom_id=bool_sel.custom_id)
    view = _refresh(harness, view)
    int_sel = next(
        sel
        for sel in selects(view)
        if sel.source == "opt" and "3" in {value for _, value in sel.options}
    )
    await harness.carol.select(view, ["3"], custom_id=int_sel.custom_id)
    dice = _refresh(harness, dice)
    blob = text(dice)
    assert harness.t("lobby.off_label") in blob
    assert "3" in blob
    forged = await harness.carol.select(
        _refresh(harness, view), ["not-a-choice"], source="opt"
    )
    assert harness.shows(
        _visible(harness.carol, forged), "common.error"
    ) or "3" in text(_refresh(harness, dice))


async def test_access_tab_forged_self_kick_and_self_blacklist(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby = await _seat(harness, lobby, harness.bob)
    view = await _open_settings(harness.alice, lobby)
    view = await _open_tab(harness.alice, view, "access")
    self_kick = await harness.alice.select(view, [str(harness.alice.id)], source="kick")
    assert harness.shows(_visible(harness.alice, self_kick), "errors.cannot_kick_self")
    assert _mentions(_refresh(harness, lobby), harness.alice)

    self_ban = await harness.alice.select(
        _refresh(harness, view), [str(harness.alice.id)], source="add_blacklist"
    )
    assert harness.shows(
        _visible(harness.alice, self_ban), "errors.cannot_blacklist_self"
    )
    lobby = _refresh(harness, lobby)
    assert _mentions(lobby, harness.alice)
    assert not _source_enabled(lobby, "join")
    full = await harness.carol.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.carol, full), "errors.lobby_full")


async def test_ready_too_few_then_start_with_bot_via_controls(
    harness: BotHarness,
) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    too_few = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(_visible(harness.alice, too_few), "errors.need_players")
    view = await _open_settings(harness.alice, lobby)
    await harness.alice.select(view, ["medium"], source="bot_add")
    lobby = _refresh(harness, lobby)
    assert "Bot-medium-1" in text(lobby)
    await harness.alice.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="ready with a bot did not start",
    )
    row = await harness.match_row(
        thread_id=harness.thread_for(
            harness.games_channel_id, name_contains="Tic-Tac-Toe"
        ).id
    )
    assert row is not None and row["status"] == "live"
    players = await harness.db.fetch(
        "SELECT user_id, is_bot, bot_difficulty FROM match_players WHERE match_id = $1",
        row["id"],
    )
    assert any(not p["is_bot"] and p["user_id"] == harness.alice.id for p in players)
    assert any(p["is_bot"] and p["bot_difficulty"] == "medium" for p in players)


def _ensure_dm_channel(harness: BotHarness, user: FakeUser) -> int:
    fake = harness.discord
    existing = fake.dms.get(user.id)
    if existing is not None:
        return existing
    channel = StoredChannel(
        id=fake.ids.next(),
        guild_id=None,
        name="",
        type=1,
        recipient_id=user.id,
    )
    fake.channels[channel.id] = channel
    fake.dms[user.id] = channel.id
    if fake.bot is not None:
        fake.bot._connection.parse_channel_create(channel.payload(fake))
    return channel.id


async def test_slash_ready_starts_match(harness: BotHarness) -> None:
    lobby = await _create_lobby(harness, harness.alice)
    lobby = await _seat(harness, lobby, harness.bob)
    await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    await harness.bob.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="slash ready did not start the match",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains="Tic-Tac-Toe")
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    seats = await harness.player_seats(row["id"])
    assert harness.alice.id in seats and harness.bob.id in seats


async def test_private_busy_request_and_approve_when_full(
    harness: BotHarness,
) -> None:
    private = await _create_lobby(harness, harness.alice, private=True)
    public = await _create_lobby(harness, harness.dave)
    await harness.bob.click(public, source="join")
    busy = await harness.bob.click(_refresh(harness, private), source="join")
    assert harness.shows(_visible(harness.bob, busy), "errors.already_in_session")

    await harness.carol.click(_refresh(harness, private), source="join")
    await harness.eve.click(_refresh(harness, private), source="join")
    private = _refresh(harness, private)
    approve_sel = next(sel for sel in selects(private) if sel.source == "approve")
    stale_approve_id = approve_sel.custom_id
    await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    private = _refresh(harness, private)
    assert _mentions(private, harness.carol)
    assert harness.shows(text(private), "lobby.approve_full_hint")
    assert not any(sel.source == "approve" for sel in selects(private))
    full = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.eve.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(_visible(harness.alice, full), "errors.lobby_full_creator")
    stale = await harness.alice.click_custom_id(
        private,
        stale_approve_id,
        component_type=3,
        values=[str(harness.eve.id)],
    )
    assert harness.shows(_visible(harness.alice, stale), "errors.lobby_full_creator")
    assert not _mentions(_refresh(harness, private), harness.eve)


async def test_join_autocomplete_in_dm_has_no_guild_lobbies(
    harness: BotHarness,
) -> None:
    await _create_lobby(harness, harness.alice)
    dm_id = _ensure_dm_channel(harness, harness.bob)
    choices = await harness.bob.autocomplete(
        "strife",
        focused="creator",
        subcommand="lobby join",
        channel=dm_id,
    )
    assert harness.shows(_notice_blob(choices), "autocomplete.no_open_lobbies")
    guild = await harness.bob.autocomplete(
        "strife", focused="creator", subcommand="lobby join"
    )
    assert str(harness.alice.id) in _choice_values(guild)
