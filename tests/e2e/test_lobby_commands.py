"""End-to-end /strife lobby commands, lobby controls, autocomplete, and lobby flow."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from strife.commands.autocomplete import NOTICE_PREFIX
from tests.harness.bot import BotHarness
from tests.harness.driver import (
    create_lobby,
    join_lobby,
    open_settings,
    open_settings_tab,
)
from tests.harness.fake_discord import InteractionResult
from tests.harness.render import (
    buttons,
    find_lobby,
    has_source,
    modal_fields,
    refresh_message,
    selects,
    shows_user,
    text,
)
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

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


async def test_play_creates_public_and_private_lobbies(harness: BotHarness) -> None:
    public = await create_lobby(harness, harness.alice)
    blob = text(public)
    assert harness.shows(blob, "lobby.title", game_name=harness.game_name("tictactoe"))
    assert shows_user(public, harness.alice)
    assert has_source(public, "join")
    assert has_source(public, "leave")
    assert has_source(public, "settings")
    assert not any(button.source == "ready" for button in buttons(public))
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 0

    private = await create_lobby(harness, harness.dave, private=True)
    private_blob = text(private)
    assert harness.shows(private_blob, "lobby.private_indicator")
    join = next(button for button in buttons(private) if button.source == "join")
    assert (join.label or "") == harness.t("lobby.request_join_button")


async def test_play_unknown_disabled_busy_and_thread(harness: BotHarness) -> None:
    unknown = await harness.alice.slash(
        "play", game="not-a-game", channel=harness.games_channel_id
    )
    assert harness.shows(unknown.text(), "errors.unknown_game")
    assert not any(
        button.source == "join"
        for message in harness.discord.messages_in(harness.games_channel_id)
        for button in buttons(message)
    )

    disabled = await harness.alice.slash(
        "play", game="test", channel=harness.games_channel_id
    )
    assert harness.shows(disabled.text(), "errors.game_disabled")

    lobby = await create_lobby(harness, harness.alice)
    busy = await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert harness.shows(busy.text(), "errors.already_in_session")
    assert refresh_message(harness, lobby)

    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = refresh_message(harness, lobby)
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="tictactoe thread missing after ready",
    )
    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
    from_thread = await harness.carol.slash(
        "play", game="connect_four", channel=thread.id
    )
    assert harness.shows(from_thread.text(), "errors.need_text_channel")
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
            meta.key: {"enabled": False} for meta in harness.enabled_games()
        }
    )
    none = await empty.alice.autocomplete("play", focused="game")
    assert empty.shows(_notice_blob(none), "autocomplete.no_enabled_games")
    submitted = await empty.alice.slash(
        "play",
        game=str(none[0]["value"]),
        channel=empty.games_channel_id,
    )
    assert empty.t("autocomplete.no_enabled_games") in submitted.text()
    assert not any(
        button.source == "join"
        for message in empty.discord.messages_in(empty.games_channel_id)
        for button in buttons(message)
    )


async def test_join_leave_ready_slash_and_buttons(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    already = await harness.alice.click(lobby, source="join")
    assert harness.shows(already.text(), "errors.already_in_lobby")

    missing = await harness.bob.slash(
        "strife",
        subcommand="lobby join",
        creator="not-a-user",
        channel=harness.games_channel_id,
    )
    assert harness.shows(missing.text(), "errors.unknown_user")

    nobody = await harness.bob.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.eve.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(nobody.text(), "errors.creator_not_hosting")

    joined = await harness.bob.slash(
        "strife",
        subcommand="lobby join",
        creator=f"<@{harness.alice.id}>",
        channel=harness.games_channel_id,
    )
    assert harness.shows(joined.text(), "lobby.joined")
    lobby = refresh_message(harness, lobby)
    assert shows_user(lobby, harness.bob)
    assert not has_source(lobby, "join")

    full = await harness.carol.slash(
        "strife",
        subcommand="lobby join",
        creator=f"<@!{harness.alice.id}>",
        channel=harness.games_channel_id,
    )
    assert harness.shows(full.text(), "errors.lobby_full")
    assert not shows_user(refresh_message(harness, lobby), harness.carol)

    too_few = await harness.dave.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(too_few.text(), "errors.not_in_lobby")

    # Slash toggle announces ready_on; the shared Ready button does not.
    on = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(on.text(), "lobby.ready_on")
    lobby = refresh_message(harness, lobby)
    assert harness.shows(text(lobby), "lobby.ready")

    off = await harness.alice.click(lobby, source="ready")
    assert harness.shows(off.text(), "lobby.ready_off")
    lobby = refresh_message(harness, lobby)
    assert harness.t("lobby.not_ready") in text(lobby)

    again = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(again.text(), "lobby.ready_on")
    off_slash = await harness.alice.slash(
        "strife", subcommand="lobby ready", channel=harness.games_channel_id
    )
    assert harness.shows(off_slash.text(), "lobby.ready_off")

    left = await harness.bob.slash(
        "strife", subcommand="lobby leave", channel=harness.games_channel_id
    )
    assert harness.shows(left.text(), "lobby.left")
    lobby = refresh_message(harness, lobby)
    assert not shows_user(lobby, harness.bob)
    assert has_source(lobby, "join")

    await harness.bob.click(lobby, source="join")
    other = await create_lobby(harness, harness.carol, "connect_four")
    busy = await harness.bob.click(other, source="join")
    assert harness.shows(busy.text(), "errors.already_in_session")
    assert not shows_user(refresh_message(harness, other), harness.bob)


async def test_creator_leave_transfers_and_solo_leave_closes(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby_id = int(lobby["id"])
    await harness.bob.click(lobby, source="join")
    await harness.alice.click(refresh_message(harness, lobby), source="leave")
    lobby = refresh_message(harness, lobby)
    assert not shows_user(lobby, harness.alice)
    assert shows_user(lobby, harness.bob)

    kicked = await harness.bob.slash(
        "strife",
        subcommand="lobby kick",
        user=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(kicked.text(), "errors.kick_target_not_seated")

    closed = await harness.bob.click(lobby, source="leave")
    assert harness.shows(closed.text(), "lobby.closed")
    assert harness.discord.get_message(lobby_id) is None
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    assert find_lobby(harness)


async def _two_seat_lobby(harness: BotHarness) -> dict[str, Any]:
    lobby = await create_lobby(harness, harness.alice)
    await harness.bob.click(lobby, source="join")
    return refresh_message(harness, lobby)


async def _lobby_slash(actor: FakeUser, subcommand: str, /, **options: Any):
    return await actor.slash(
        "strife",
        subcommand=f"lobby {subcommand}",
        channel=actor.harness.games_channel_id,
        **options,
    )


@pytest.mark.parametrize("subcommand", ["kick", "end"])
async def test_creator_only_lobby_commands_refuse_members(
    harness: BotHarness, subcommand: str
) -> None:
    lobby = await _two_seat_lobby(harness)
    options = {"user": str(harness.alice.id)} if subcommand == "kick" else {}
    refused = await _lobby_slash(harness.bob, subcommand, **options)
    assert harness.shows(refused.text(), "lobby.creator_only")
    lobby = refresh_message(harness, lobby)
    assert shows_user(lobby, harness.alice)
    assert shows_user(lobby, harness.bob)


async def test_creator_cannot_kick_self(harness: BotHarness) -> None:
    await _two_seat_lobby(harness)
    self_kick = await _lobby_slash(harness.alice, "kick", user=str(harness.alice.id))
    assert harness.shows(self_kick.text(), "errors.cannot_kick_self")


async def test_kick_command_removes_player_and_reopens_seat(
    harness: BotHarness,
) -> None:
    lobby = await _two_seat_lobby(harness)
    kicked = await _lobby_slash(harness.alice, "kick", user=str(harness.bob.id))
    assert harness.shows(kicked.text(), "lobby.player_kicked")
    lobby = refresh_message(harness, lobby)
    assert not shows_user(lobby, harness.bob)
    assert has_source(lobby, "join")


async def test_clear_ready_command_unreadies_everyone(harness: BotHarness) -> None:
    lobby = await _two_seat_lobby(harness)
    await harness.alice.click(lobby, source="ready")
    cleared = await _lobby_slash(harness.alice, "clear-ready")
    assert harness.shows(cleared.text(), "lobby.ready_cleared")
    lobby = refresh_message(harness, lobby)
    assert harness.shows(text(lobby), "lobby.waiting_to_ready", ready=0, total=2)


async def test_privacy_command_makes_lobby_private(harness: BotHarness) -> None:
    lobby = await _two_seat_lobby(harness)
    updated = await _lobby_slash(harness.alice, "privacy", private=True)
    assert harness.shows(updated.text(), "lobby.privacy_updated")
    lobby = refresh_message(harness, lobby)
    assert harness.shows(text(lobby), "lobby.private_indicator")


async def test_reset_privacy_command_makes_lobby_public(harness: BotHarness) -> None:
    lobby = await _two_seat_lobby(harness)
    await _lobby_slash(harness.alice, "privacy", private=True)
    reset = await _lobby_slash(harness.alice, "reset-privacy")
    assert harness.shows(reset.text(), "lobby.privacy_reset")
    lobby = refresh_message(harness, lobby)
    assert not harness.shows(text(lobby), "lobby.private_indicator")


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("nope", "x", "lobby.unknown_option"),
        ("first_move", "diagonal", "lobby.invalid_option_value"),
    ],
)
async def test_option_command_rejects_bad_input(
    harness: BotHarness, key: str, value: str, expected: str
) -> None:
    await _two_seat_lobby(harness)
    refused = await _lobby_slash(harness.alice, "option", key=key, value=value)
    assert harness.shows(refused.text(), expected)


async def test_option_command_sets_choice(harness: BotHarness) -> None:
    lobby = await _two_seat_lobby(harness)
    set_opt = await _lobby_slash(
        harness.alice, "option", key="first_move", value="random"
    )
    assert harness.shows(set_opt.text(), "lobby.option_set")
    lobby = refresh_message(harness, lobby)
    assert "Random" in text(lobby)


async def test_reset_rules_command_restores_defaults(harness: BotHarness) -> None:
    lobby = await _two_seat_lobby(harness)
    # The harness defaults tic-tac-toe to first_move=creator.
    await _lobby_slash(harness.alice, "option", key="first_move", value="random")
    reset = await _lobby_slash(harness.alice, "reset-rules")
    assert harness.shows(reset.text(), "lobby.rules_reset")
    lobby = refresh_message(harness, lobby)
    assert "First Move: Host" in text(lobby)


async def test_end_command_closes_lobby(harness: BotHarness) -> None:
    lobby = await _two_seat_lobby(harness)
    ended = await _lobby_slash(harness.alice, "end")
    assert harness.shows(ended.text(), "lobby.closed")
    assert harness.discord.get_message(int(lobby["id"])) is None


async def test_private_request_approve_deny_preapprove_blacklist_commands(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, "liars_dice", private=True)
    pending = await harness.bob.click(lobby, source="join")
    assert harness.shows(pending.text(), "lobby.request_sent")
    again = await harness.bob.click(refresh_message(harness, lobby), source="join")
    assert harness.shows(again.text(), "errors.request_pending")

    no_req = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(no_req.text(), "errors.no_pending_request")

    approved = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.bob.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(approved.text(), "lobby.player_approved")
    lobby = refresh_message(harness, lobby)
    assert shows_user(lobby, harness.bob)

    public = await create_lobby(harness, harness.dave)
    not_private = await harness.dave.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.eve,
        channel=harness.games_channel_id,
    )
    assert harness.shows(not_private.text(), "errors.lobby_not_private")
    assert has_source(refresh_message(harness, public), "join")

    self_pre = await harness.alice.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.alice,
        channel=harness.games_channel_id,
    )
    assert harness.shows(self_pre.text(), "common.error")

    pre = await harness.alice.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.carol,
        channel=harness.games_channel_id,
    )
    assert harness.shows(pre.text(), "lobby.player_preapproved")
    seated_revoke = await harness.alice.slash(
        "strife",
        subcommand="lobby revoke-approval",
        user=str(harness.bob.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(seated_revoke.text(), "errors.not_preapproved")
    revoked = await harness.alice.slash(
        "strife",
        subcommand="lobby revoke-approval",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(revoked.text(), "lobby.approval_revoked")

    requested = await harness.carol.click(
        refresh_message(harness, lobby), source="join"
    )
    assert harness.shows(requested.text(), "lobby.request_sent")
    denied = await harness.alice.slash(
        "strife",
        subcommand="lobby deny",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(denied.text(), "lobby.player_denied")
    lobby = refresh_message(harness, lobby)
    blocked = await harness.carol.click(lobby, source="join")
    assert harness.shows(blocked.text(), "errors.request_denied")

    withdrawn_lobby = await create_lobby(harness, harness.carol, private=True)
    await harness.eve.click(withdrawn_lobby, source="join")
    withdrawn = await harness.eve.slash(
        "strife", subcommand="lobby leave", channel=harness.games_channel_id
    )
    assert harness.shows(withdrawn.text(), "lobby.request_withdrawn")
    stale = await harness.carol.slash(
        "strife",
        subcommand="lobby deny",
        user=str(harness.eve.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(stale.text(), "errors.no_pending_request")

    self_ban = await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-add",
        user=harness.alice,
        channel=harness.games_channel_id,
    )
    assert harness.shows(self_ban.text(), "errors.cannot_blacklist_self")
    banned = await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-add",
        user=harness.eve,
        channel=harness.games_channel_id,
    )
    assert harness.shows(banned.text(), "lobby.blacklist_added")
    blacklisted = await harness.eve.click(
        refresh_message(harness, lobby), source="join"
    )
    assert harness.shows(blacklisted.text(), "errors.blacklisted")
    pre_banned = await harness.alice.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.eve,
        channel=harness.games_channel_id,
    )
    assert harness.shows(pre_banned.text(), "errors.blacklisted")

    missing_bl = await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-remove",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(missing_bl.text(), "errors.not_blacklisted")
    removed = await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-remove",
        user=str(harness.eve.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(removed.text(), "lobby.blacklist_removed")


async def test_bot_add_remove_and_ready_reset(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    none = await harness.bob.slash(
        "strife", subcommand="bot add", channel=harness.games_channel_id
    )
    blob = none.text()
    assert harness.shows(blob, "errors.not_in_lobby") or harness.shows(
        blob, "lobby.creator_only"
    )

    unknown = await harness.alice.slash(
        "strife",
        subcommand="bot add",
        difficulty="legendary",
        channel=harness.games_channel_id,
    )
    assert harness.shows(unknown.text(), "lobby.unknown_bot_difficulty")

    added = await harness.alice.slash(
        "strife",
        subcommand="bot add",
        difficulty="easy",
        number=2,
        channel=harness.games_channel_id,
    )
    assert harness.shows(added.text(), "lobby.bot_added")
    lobby = refresh_message(harness, lobby)
    blob = text(lobby)
    assert "Bot-easy-1" in blob
    assert has_source(lobby, "ready")

    full = await harness.alice.slash(
        "strife", subcommand="bot add", channel=harness.games_channel_id
    )
    assert harness.shows(full.text(), "errors.lobby_full_creator")

    missing = await harness.alice.slash(
        "strife",
        "bot remove",
        name="Bot-missing-1",
        channel=harness.games_channel_id,
    )
    assert harness.shows(missing.text(), "lobby.bot_not_in_lobby")

    # Tic-tac-toe is full (creator + bot); Ready would start. Cover ready-reset
    # on a 3-seat lobby where one human can ready without launching.
    removed = await harness.alice.slash(
        "strife",
        "bot remove",
        name="Bot-easy-1",
        channel=harness.games_channel_id,
    )
    assert harness.shows(removed.text(), "lobby.bot_removed")
    lobby = refresh_message(harness, lobby)
    assert "Bot-easy-1" not in text(lobby)

    await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    dice = await create_lobby(harness, harness.alice, "liars_dice")
    await harness.alice.slash(
        "strife",
        subcommand="bot add",
        difficulty="easy",
        number=2,
        channel=harness.games_channel_id,
    )
    dice = refresh_message(harness, dice)
    assert "Bot-easy-1" in text(dice)
    assert "Bot-easy-2" in text(dice)
    dice = await join_lobby(harness, dice, harness.bob)
    await harness.alice.click(dice, source="ready")
    dice = refresh_message(harness, dice)
    assert harness.shows(text(dice), "lobby.ready")
    dropped = await harness.alice.slash(
        "strife",
        "bot remove",
        name="Bot-easy-1",
        channel=harness.games_channel_id,
    )
    assert harness.shows(dropped.text(), "lobby.bot_removed")
    dice = refresh_message(harness, dice)
    assert harness.shows(text(dice), "lobby.ready_reset_notice")
    assert "Bot-easy-1" not in text(dice)


async def test_liars_dice_option_types_and_clear_ready_button(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, "liars_dice")
    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    await harness.alice.click(lobby, source="ready")
    lobby = refresh_message(harness, lobby)
    assert harness.discord.newest_thread(harness.games_channel_id) is None

    bad_bool = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="wild_ones",
        value="maybe",
        channel=harness.games_channel_id,
    )
    assert harness.shows(bad_bool.text(), "lobby.invalid_option_value")
    on = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="wild_ones",
        value="off",
        channel=harness.games_channel_id,
    )
    assert harness.shows(on.text(), "lobby.option_set")
    lobby = refresh_message(harness, lobby)
    assert harness.t("lobby.off_label") in text(lobby)
    assert harness.shows(text(lobby), "lobby.ready_reset_notice")

    bad_int = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="dice_count",
        value="two",
        channel=harness.games_channel_id,
    )
    assert harness.shows(bad_int.text(), "lobby.invalid_int_option")
    ranged = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="dice_count",
        value="99",
        channel=harness.games_channel_id,
    )
    assert harness.shows(ranged.text(), "lobby.int_option_out_of_range")
    set_int = await harness.alice.slash(
        "strife",
        subcommand="lobby option",
        key="dice_count",
        value="3",
        channel=harness.games_channel_id,
    )
    assert harness.shows(set_int.text(), "lobby.option_set")
    lobby = refresh_message(harness, lobby)
    assert "Dice Count: 3" in text(lobby)

    await harness.alice.click(lobby, source="ready")
    lobby = refresh_message(harness, lobby)
    assert harness.discord.newest_thread(harness.games_channel_id) is None
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "general")
    cleared = await harness.alice.click(view, source="clear_ready")
    assert harness.shows(cleared.text(), "lobby.ready_cleared")
    lobby = refresh_message(harness, lobby)
    assert harness.discord.newest_thread(harness.games_channel_id) is None


async def test_settings_tabs_controls_readonly_and_modals(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice, "chess")
    outsider = await harness.carol.click(lobby, source="settings")
    assert harness.shows(outsider.text(), "errors.not_in_lobby")

    slash_settings = await harness.alice.slash(
        "strife", subcommand="settings", channel=harness.games_channel_id
    )
    view = _settings_view(harness.alice, slash_settings)
    assert harness.shows(text(view), "lobby.settings_title")

    view = await open_settings_tab(harness.alice, view, "access")
    assert any(sel.source == "add_blacklist" for sel in selects(view))
    assert harness.shows(text(view), "lobby.kick_empty_hint")

    view = await open_settings_tab(harness.alice, view, "rules")
    modal_btn = next(button for button in buttons(view) if button.source == "opt_modal")
    opened = await harness.alice.click(view, custom_id=modal_btn.custom_id)
    assert opened.modal, "int option did not open a modal"
    bad = await harness.alice.submit_modal(
        opened, **modal_fields(opened.modal, "nope")
    )
    assert harness.shows(bad.text(), "lobby.invalid_int_option")

    opened = await harness.alice.click(
        refresh_message(harness, view), custom_id=modal_btn.custom_id
    )
    ranged = await harness.alice.submit_modal(
        opened, **modal_fields(opened.modal, "999")
    )
    assert harness.shows(ranged.text(), "lobby.int_option_out_of_range")

    opened = await harness.alice.click(
        refresh_message(harness, view), custom_id=modal_btn.custom_id
    )
    await harness.alice.submit_modal(opened, **modal_fields(opened.modal, "10"))
    lobby = refresh_message(harness, lobby)
    assert "Clock (minutes): 10" in text(lobby)

    await harness.bob.click(refresh_message(harness, lobby), source="join")
    lobby = refresh_message(harness, lobby)
    member_view = await open_settings(harness.bob, lobby)
    assert harness.shows(text(member_view), "lobby.settings_readonly_hint")
    assert "Clock (minutes): 10" in text(member_view)
    assert not buttons(member_view) and not selects(member_view)
    # Replay a genuine host control as the member, not a disabled member control.
    view = await open_settings(harness.alice, lobby)
    priv = _select(view, "priv")
    hijack = await harness.bob.click_custom_id(
        member_view, priv.custom_id, component_type=3, values=["private"]
    )
    assert harness.shows(hijack.text(), "lobby.creator_only")
    assert not harness.shows(
        text(refresh_message(harness, lobby)), "lobby.private_indicator"
    )

    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "general")
    await harness.alice.select(view, ["private"], source="priv")
    lobby = refresh_message(harness, lobby)
    assert harness.shows(text(lobby), "lobby.private_indicator")

    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "access")
    await harness.alice.select(view, [str(harness.carol.id)], source="preapprove")
    view = refresh_message(harness, view)
    await harness.alice.select(view, [str(harness.carol.id)], source="revoke_approval")
    view = await open_settings_tab(
        harness.alice, refresh_message(harness, view), "access"
    )
    await harness.alice.select(view, [str(harness.dave.id)], source="add_blacklist")
    view = refresh_message(harness, view)
    await harness.alice.select(view, [str(harness.dave.id)], source="remove_blacklist")
    view = refresh_message(harness, view)
    kick = await harness.alice.select(view, [str(harness.bob.id)], source="kick")
    assert harness.shows(kick.text(), "lobby.player_kicked")
    lobby = refresh_message(harness, lobby)
    assert not shows_user(lobby, harness.bob)

    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    # The reset-rules button rewrites the panel; the slash command is what toasts.
    await harness.alice.click(view, source="reset_rules")
    lobby = refresh_message(harness, lobby)
    assert "Clock (minutes): 10" not in text(lobby)

    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "general")
    reset = await harness.alice.click(view, source="reset_priv")
    assert harness.shows(reset.text(), "lobby.confirm_reset_title")
    assert harness.shows(reset.text(), "lobby.confirm_reset_body")
    assert harness.shows(
        text(refresh_message(harness, lobby)), "lobby.private_indicator"
    )
    await harness.alice.click(
        refresh_message(harness, view), source="confirm_reset_priv"
    )
    lobby = refresh_message(harness, lobby)
    assert not harness.shows(text(lobby), "lobby.private_indicator")
    assert _select(refresh_message(harness, view), "priv")

    c4 = await create_lobby(harness, harness.eve, "connect_four")
    c4_view = await open_settings(harness.eve, c4)
    rule_label = harness.t("lobby.settings_tab_rules")
    assert not any((button.label or "") == rule_label for button in buttons(c4_view))
    no_bots = await harness.eve.slash(
        "strife",
        subcommand="lobby option",
        key="first_move",
        value="random",
        channel=harness.games_channel_id,
    )
    assert harness.shows(no_bots.text(), "lobby.unknown_option")


async def test_settings_bot_selects_privacy_end_and_stale_click(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    view = await open_settings(harness.alice, lobby)
    await harness.alice.select(view, ["easy"], source="bot_add")
    lobby = refresh_message(harness, lobby)
    assert "Bot-easy-1" in text(lobby)
    view = await open_settings(harness.alice, lobby)
    assert any(sel.source == "bot_remove" for sel in selects(view))
    await harness.alice.select(view, ["Bot-easy-1"], source="bot_remove")
    lobby = refresh_message(harness, lobby)
    assert "Bot-easy-1" not in text(lobby)

    view = await open_settings(harness.alice, lobby)
    await harness.alice.select(view, ["easy"], source="bot_add")
    view = await open_settings(harness.alice, refresh_message(harness, lobby))
    assert harness.shows(text(view), "lobby.bots_full_hint")
    assert not any(sel.source == "bot_add" for sel in selects(view))

    view = await open_settings(harness.alice, lobby)
    prompt = await harness.alice.click(view, source="end")
    assert harness.shows(prompt.text(), "lobby.confirm_end_body")
    await harness.alice.click(prompt.view(), label=harness.t("lobby.cancel_label"))
    assert has_source(refresh_message(harness, view), "end")
    assert "Bot-easy-1" in text(refresh_message(harness, lobby))
    prompt = await harness.alice.click(refresh_message(harness, view), source="end")
    ended = await harness.alice.click(prompt.view(), source="confirm_end")
    assert harness.shows(ended.text(), "lobby.closed")
    assert harness.discord.get_message(int(lobby["id"])) is None


async def test_private_lobby_card_approve_deny_and_leave_withdraw(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, private=True)
    await harness.bob.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    outsider = await harness.carol.select(
        lobby, [str(harness.bob.id)], source="approve"
    )
    assert harness.shows(outsider.text(), "lobby.creator_only")

    await harness.alice.select(
        refresh_message(harness, lobby), [str(harness.bob.id)], source="deny"
    )
    lobby = refresh_message(harness, lobby)
    denied = await harness.bob.click(lobby, source="join")
    assert harness.shows(denied.text(), "errors.request_denied")

    await harness.carol.click(lobby, source="join")
    lobby = refresh_message(harness, lobby)
    access = await open_settings(harness.alice, lobby)
    access = await open_settings_tab(harness.alice, access, "access")
    assert harness.shows(text(access), "lobby.pending_requests_hint")
    await harness.carol.click(lobby, source="leave")
    lobby = refresh_message(harness, lobby)
    assert not any(sel.source == "deny" for sel in selects(lobby))
    stale = await harness.alice.slash(
        "strife",
        subcommand="lobby deny",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(stale.text(), "errors.no_pending_request")

    await harness.dave.click(refresh_message(harness, lobby), source="join")
    lobby = refresh_message(harness, lobby)
    await harness.alice.select(lobby, [str(harness.dave.id)], source="approve")
    lobby = refresh_message(harness, lobby)
    assert shows_user(lobby, harness.dave)
    await harness.alice.select(access, [str(harness.carol.id)], source="preapprove")
    access = refresh_message(harness, access)
    assert (harness.carol.name, str(harness.carol.id)) in _select(
        access, "revoke_approval"
    ).options
    member_view = await open_settings(harness.dave, lobby)
    assert harness.shows(text(member_view), "lobby.settings_readonly_hint")
    assert not buttons(member_view) and not selects(member_view)
    assert not shows_user(member_view, harness.carol)
    for key in ("preapprove_title", "access_control_title", "pending_requests_hint"):
        assert not harness.shows(text(member_view), f"lobby.{key}")

    pre_join = await create_lobby(harness, harness.eve, private=True)
    await harness.eve.slash(
        "strife",
        subcommand="lobby preapprove",
        user=harness.bob,
        channel=harness.games_channel_id,
    )
    await harness.bob.click(refresh_message(harness, pre_join), source="join")
    assert shows_user(refresh_message(harness, pre_join), harness.bob)


async def test_pending_pruned_when_requester_seats_elsewhere(
    harness: BotHarness,
) -> None:
    private = await create_lobby(harness, harness.alice, private=True)
    await harness.carol.click(private, source="join")
    public = await create_lobby(harness, harness.dave)
    await harness.carol.click(public, source="join")
    private = refresh_message(harness, private)
    assert not any(sel.source == "approve" for sel in selects(private))
    stale = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(stale.text(), "errors.no_pending_request")
    assert shows_user(refresh_message(harness, public), harness.carol)


async def test_autostart_when_unready_player_leaves_or_is_removed(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, "liars_dice")
    lobby = await join_lobby(harness, lobby, harness.bob, harness.carol)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
    await harness.carol.click(refresh_message(harness, lobby), source="leave")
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

    second = await create_lobby(harness, harness.dave, "liars_dice")
    second = await join_lobby(harness, second, harness.eve, harness.carol)
    await harness.dave.click(second, source="ready")
    await harness.eve.click(refresh_message(harness, second), source="ready")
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
    lobby = await create_lobby(harness, harness.alice, "liars_dice")
    lobby = await join_lobby(harness, lobby, harness.bob, harness.carol)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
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

    other = await create_lobby(harness, harness.dave)
    other = await join_lobby(harness, other, harness.eve)
    harness.discord.fail_next(
        "POST",
        "/channels/{channel_id}/messages/{message_id}/threads",
        status=500,
    )
    await harness.dave.click(other, source="ready")
    result = await harness.eve.click(refresh_message(harness, other), source="ready")
    blob = result.text() + _visible(harness.dave)
    assert harness.shows(blob, "common.error") or harness.shows(
        blob, "lobby.already_dead"
    )
    other = refresh_message(harness, other)
    assert has_source(other, "ready")
    assert shows_user(other, harness.dave)
    assert (
        await harness.db.fetchval(
            "SELECT count(*) FROM matches WHERE game_key = 'tictactoe' AND status = 'live'"
        )
        == 0
    )


async def test_in_game_lobby_commands_and_closed_click(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    join_id = next(
        button.custom_id
        for button in buttons(lobby)
        if button.source == "join" and button.custom_id
    )
    lobby = await join_lobby(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="match did not start",
    )
    in_game = await harness.alice.slash(
        "strife", subcommand="lobby leave", channel=harness.games_channel_id
    )
    assert harness.shows(in_game.text(), "errors.in_game_use_forfeit")
    settings = await harness.alice.slash(
        "strife", subcommand="settings", channel=harness.games_channel_id
    )
    assert harness.shows(settings.text(), "errors.in_game_use_forfeit")
    stale = await harness.carol.click_custom_id(lobby, join_id)
    assert harness.shows(stale.text(), "lobby.already_dead")


async def test_restart_closes_open_lobby(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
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
    assert not harness.shows(result.text(), "errors.already_in_session")
    assert find_lobby(harness)


async def test_join_message_gone_reports_dead_lobby(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    harness.discord.fail_next(
        "PATCH",
        "/channels/{channel_id}/messages/{message_id}",
        status=404,
    )
    result = await harness.bob.click(lobby, source="join")
    assert harness.shows(result.text(), "lobby.already_dead")
    await harness.alice.slash(
        "play", game="connect_four", channel=harness.games_channel_id
    )
    assert find_lobby(harness)


_NO_LOBBY_NOTICES = [
    ("bob", "lobby join", "creator", "autocomplete.no_open_lobbies"),
    ("bob", "lobby kick", "user", "autocomplete.not_creator_kick"),
    ("bob", "lobby approve", "user", "autocomplete.not_creator_approve"),
    ("bob", "lobby deny", "user", "autocomplete.not_creator_deny"),
    ("bob", "lobby revoke-approval", "user", "autocomplete.not_creator_revoke"),
    ("bob", "lobby blacklist-remove", "user", "autocomplete.not_creator_unblacklist"),
    ("alice", "bot add", "difficulty", "autocomplete.not_creator_add_bots"),
    ("alice", "bot remove", "name", "autocomplete.not_creator_remove_bots"),
    ("alice", "lobby option", "key", "autocomplete.not_creator_change_options"),
]


@pytest.mark.parametrize(
    ("who", "subcommand", "focused", "key"),
    _NO_LOBBY_NOTICES,
    ids=[sub for _w, sub, _f, _k in _NO_LOBBY_NOTICES],
)
async def test_lobby_autocomplete_without_a_lobby_shows_a_notice(
    harness: BotHarness, who: str, subcommand: str, focused: str, key: str
) -> None:
    user = getattr(harness, who)
    choices = await user.autocomplete("strife", focused=focused, subcommand=subcommand)
    assert harness.shows(_notice_blob(choices), key)


async def test_lobby_join_autocomplete_lists_and_filters_creators(
    harness: BotHarness,
) -> None:
    await create_lobby(harness, harness.alice)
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


async def test_bot_autocomplete_difficulties_names_and_full_lobby(
    harness: BotHarness,
) -> None:
    await create_lobby(harness, harness.alice)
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


async def test_kick_and_option_autocomplete_for_the_creator(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    kick_empty = await harness.alice.autocomplete(
        "strife", focused="user", subcommand="lobby kick"
    )
    assert harness.shows(_notice_blob(kick_empty), "autocomplete.no_one_to_kick")
    await harness.bob.click(refresh_message(harness, lobby), source="join")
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


async def test_option_autocomplete_for_optionless_and_typed_settings(
    harness: BotHarness,
) -> None:
    await create_lobby(harness, harness.dave, "connect_four")
    no_opts = await harness.dave.autocomplete(
        "strife", focused="key", subcommand="lobby option"
    )
    assert harness.shows(_notice_blob(no_opts), "autocomplete.game_has_no_options")

    await create_lobby(harness, harness.carol, "liars_dice")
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


async def test_private_lobby_autocomplete_requests_preapprovals_and_blacklist(
    harness: BotHarness,
) -> None:
    private = await create_lobby(harness, harness.eve, private=True)
    empty_pending = await harness.eve.autocomplete(
        "strife", focused="user", subcommand="lobby approve"
    )
    assert harness.shows(
        _notice_blob(empty_pending), "autocomplete.no_pending_requests"
    )
    await harness.alice.click(refresh_message(harness, private), source="join")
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


def _extra_members(harness: BotHarness, names: list[str]) -> list[FakeUser]:
    users: list[FakeUser] = []
    for name in names:
        user_id = harness.discord.ids.next()
        harness.discord.add_user(user_id, name)
        harness.discord.add_member(harness.guild_id, user_id)
        users.append(FakeUser(harness, user_id, name, harness.guild_id))
    return users


@pytest.mark.timeout(120)
async def test_access_menus_stay_within_discord_option_limit(
    harness: BotHarness,
) -> None:
    blocked = _extra_members(
        harness, [f"bl{i:02d}" for i in range(25)] + ["ZzBlacklistTarget"]
    )
    approved = _extra_members(
        harness, [f"pa{i:02d}" for i in range(25)] + ["ZzPreapproveTarget"]
    )
    lobby = await create_lobby(harness, harness.alice, private=True)
    for user in blocked:
        await harness.alice.slash(
            "strife",
            subcommand="lobby blacklist-add",
            user=user,
            channel=harness.games_channel_id,
        )
    for user in approved:
        await harness.alice.slash(
            "strife",
            subcommand="lobby preapprove",
            user=user,
            channel=harness.games_channel_id,
        )

    first = await harness.alice.autocomplete(
        "strife",
        focused="user",
        subcommand="lobby blacklist-remove",
        user=blocked[0].name,
    )
    assert str(blocked[0].id) in _choice_values(first)
    last = await harness.alice.autocomplete(
        "strife",
        focused="user",
        subcommand="lobby blacklist-remove",
        user="ZzBlacklistTarget",
    )
    assert str(blocked[-1].id) in _choice_values(last)
    last_pre = await harness.alice.autocomplete(
        "strife",
        focused="user",
        subcommand="lobby revoke-approval",
        user="ZzPreapproveTarget",
    )
    assert str(approved[-1].id) in _choice_values(last_pre)

    view = await open_settings(harness.alice, lobby)
    access = await open_settings_tab(harness.alice, view, "access")
    for source in ("remove_blacklist", "revoke_approval"):
        menu = _select(access, source)
        assert len(menu.options) <= 25


async def test_access_tab_lists_display_names(harness: BotHarness) -> None:
    blocked, approved = _extra_members(harness, ["BlockedBea", "PreapprovedPat"])
    lobby = await create_lobby(harness, harness.alice, private=True)
    await harness.alice.slash(
        "strife",
        subcommand="lobby blacklist-add",
        user=blocked,
        channel=harness.games_channel_id,
    )
    await harness.alice.slash(
        "strife",
        subcommand="lobby preapprove",
        user=approved,
        channel=harness.games_channel_id,
    )
    view = await open_settings(harness.alice, lobby)
    access = await open_settings_tab(harness.alice, view, "access")
    blob = text(access)
    assert harness.shows(blob, "lobby.blacklisted_label", blacklist=blocked.name)
    assert harness.shows(blob, "lobby.preapprove_summary", names=approved.name)
    assert (blocked.name, str(blocked.id)) in _select(
        access, "remove_blacklist"
    ).options
    assert (approved.name, str(approved.id)) in _select(
        access, "revoke_approval"
    ).options


async def test_replay_autocomplete_after_completed_match(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    await harness.alice.click(lobby, source="ready")
    await harness.bob.click(refresh_message(harness, lobby), source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="tictactoe thread missing",
    )
    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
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


async def test_game_without_bots_refuses_bot_commands(boot) -> None:
    harness = await boot(
        plugins={"nobot": _write_nobot}, games={"nobot": {"enabled": True}}
    )
    nobot = await create_lobby(harness, harness.alice, "nobot")
    view = await open_settings(harness.alice, nobot)
    assert not any(sel.source == "bot_add" for sel in selects(view))
    refused = await harness.alice.slash(
        "strife", subcommand="bot add", channel=harness.games_channel_id
    )
    assert harness.shows(refused.text(), "lobby.game_has_no_bots")
    no_diff = await harness.alice.autocomplete(
        "strife", focused="difficulty", subcommand="bot add"
    )
    assert harness.shows(_notice_blob(no_diff), "autocomplete.game_has_no_bots")


# (plugin key, writer, thread name, creator, joiners, expected seat order)
_SEATING = [
    ("seatfirst", _write_seatfirst, "Seat First", "alice", ["bob"], ["alice", "bob"]),
    ("seatjoined", _write_seatjoined, "Seat Joined", "carol", ["dave"], ["carol", "dave"]),
    (
        "seatreversed",
        _write_seatreversed,
        "Seat Reversed",
        "eve",
        ["alice", "bob"],
        ["bob", "alice", "eve"],
    ),
]


@pytest.mark.parametrize(
    ("key", "writer", "thread_name", "creator", "joiners", "order"),
    _SEATING,
    ids=[case[0] for case in _SEATING],
)
async def test_player_order_decides_seats(
    boot, key, writer, thread_name, creator, joiners, order
) -> None:
    harness = await boot(plugins={key: writer}, games={key: {"enabled": True}})
    lead = getattr(harness, creator)
    others = [getattr(harness, name) for name in joiners]
    lobby = await create_lobby(harness, lead, key)
    lobby = await join_lobby(harness, lobby, *others)
    for user in [lead, *others]:
        await user.click(refresh_message(harness, lobby), source="ready")
    await harness.wait_for(
        lambda: any(
            thread_name in (ch.name or "")
            for ch in harness.discord.channels.values()
            if ch.parent_id == harness.games_channel_id
        ),
        message=f"{key} never started",
    )
    thread = harness.thread_for(harness.games_channel_id, name_contains=thread_name)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    seats = await harness.player_seats(row["id"])
    assert [getattr(harness, name).id for name in order] == sorted(
        seats, key=seats.__getitem__
    )


async def test_open_lobby_accepts_joins_past_the_minimum(boot) -> None:
    harness = await boot(
        plugins={"seatopen": _write_seatopen}, games={"seatopen": {"enabled": True}}
    )
    open_lobby = await create_lobby(harness, harness.carol, "seatopen")
    open_lobby = await join_lobby(harness, open_lobby, harness.dave, harness.eve)
    assert has_source(refresh_message(harness, open_lobby), "join")
    await harness.alice.click(refresh_message(harness, open_lobby), source="join")
    assert shows_user(refresh_message(harness, open_lobby), harness.alice)


async def test_int_option_modal_after_lobby_ends(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice, "chess")
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    modal_btn = next(button for button in buttons(view) if button.source == "opt_modal")
    opened = await harness.alice.click(view, custom_id=modal_btn.custom_id)
    assert opened.modal
    await harness.alice.slash(
        "strife", subcommand="lobby end", channel=harness.games_channel_id
    )
    result = await harness.alice.submit_modal(
        opened, **modal_fields(opened.modal, "5")
    )
    assert harness.shows(result.text(), "lobby.already_dead")


async def test_option_selects_on_rules_tab(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    await harness.alice.select(view, ["random"], source="opt")
    lobby = refresh_message(harness, lobby)
    assert "Random" in text(lobby)

    dice = await create_lobby(harness, harness.carol, "liars_dice")
    view = await open_settings(harness.carol, dice)
    view = await open_settings_tab(harness.carol, view, "rules")
    bool_sel = next(
        sel
        for sel in selects(view)
        if sel.source == "opt" and "true" in dict(sel.options).values()
    )
    await harness.carol.select(view, ["false"], custom_id=bool_sel.custom_id)
    view = refresh_message(harness, view)
    int_sel = next(
        sel
        for sel in selects(view)
        if sel.source == "opt" and "3" in {value for _, value in sel.options}
    )
    await harness.carol.select(view, ["3"], custom_id=int_sel.custom_id)
    dice = refresh_message(harness, dice)
    blob = text(dice)
    assert harness.t("lobby.off_label") in blob
    assert "Dice Count: 3" in blob
    forged = await harness.carol.select(
        refresh_message(harness, view), ["not-a-choice"], source="opt"
    )
    assert harness.shows(forged.text(), "common.error")
    assert "Dice Count: 3" in text(refresh_message(harness, dice))


async def test_access_tab_forged_self_kick_and_self_blacklist(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "access")
    self_kick = await harness.alice.select(view, [str(harness.alice.id)], source="kick")
    assert harness.shows(self_kick.text(), "errors.cannot_kick_self")
    assert shows_user(refresh_message(harness, lobby), harness.alice)

    self_ban = await harness.alice.select(
        refresh_message(harness, view), [str(harness.alice.id)], source="add_blacklist"
    )
    assert harness.shows(self_ban.text(), "errors.cannot_blacklist_self")
    lobby = refresh_message(harness, lobby)
    assert shows_user(lobby, harness.alice)
    assert not has_source(lobby, "join")
    full = await harness.carol.slash(
        "strife",
        subcommand="lobby join",
        creator=str(harness.alice.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(full.text(), "errors.lobby_full")


async def test_slash_ready_starts_match(harness: BotHarness) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)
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
    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    seats = await harness.player_seats(row["id"])
    assert harness.alice.id in seats and harness.bob.id in seats


async def test_private_busy_request_and_approve_when_full(
    harness: BotHarness,
) -> None:
    private = await create_lobby(harness, harness.alice, private=True)
    public = await create_lobby(harness, harness.dave)
    await harness.bob.click(public, source="join")
    busy = await harness.bob.click(refresh_message(harness, private), source="join")
    assert harness.shows(busy.text(), "errors.already_in_session")

    await harness.carol.click(refresh_message(harness, private), source="join")
    await harness.eve.click(refresh_message(harness, private), source="join")
    private = refresh_message(harness, private)
    approve_sel = next(sel for sel in selects(private) if sel.source == "approve")
    stale_approve_id = approve_sel.custom_id
    await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.carol.id),
        channel=harness.games_channel_id,
    )
    private = refresh_message(harness, private)
    assert shows_user(private, harness.carol)
    assert harness.shows(text(private), "lobby.approve_full_hint")
    assert not any(sel.source == "approve" for sel in selects(private))
    full = await harness.alice.slash(
        "strife",
        subcommand="lobby approve",
        user=str(harness.eve.id),
        channel=harness.games_channel_id,
    )
    assert harness.shows(full.text(), "errors.lobby_full_creator")
    stale = await harness.alice.click_custom_id(
        private,
        stale_approve_id,
        component_type=3,
        values=[str(harness.eve.id)],
    )
    assert harness.shows(stale.text(), "errors.lobby_full_creator")
    private = refresh_message(harness, private)
    # A name substring search would also match 'eve' in 'everyone is ready'.
    assert harness.eve.mention not in text(private)
    assert harness.bot.sessions.location_of(harness.eve.id) is None
    assert _select(private, "deny").options == [(harness.eve.name, str(harness.eve.id))]
    assert not has_source(private, "join")
    assert harness.t("lobby.request_join_button") not in text(private)


async def test_join_autocomplete_in_dm_has_no_guild_lobbies(
    harness: BotHarness,
) -> None:
    await create_lobby(harness, harness.alice)
    dm_id = harness.ensure_dm_channel(harness.bob)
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
