from __future__ import annotations

from collections.abc import Callable

import discord
from discord import app_commands

from strife.commands.about import AboutService
from strife.commands.autocomplete import (
    bot_add_difficulty_choices,
    bot_remove_name_choices,
    catalog_game_choices,
    named_id_choices,
    notice_choices,
    open_lobby_creator_choices,
    option_key_choices,
    option_value_choices,
    parse_user_id,
    replay_match_choices_or_notice,
    user_name_pairs,
)
from strife.commands.catalog import CatalogService
from strife.commands.server_settings import ServerSettingsService
from strife.lifecycle.service import LifecycleService
from strife.logging import get_logger
from strife.matchmaking.service import LobbyService
from strife.presentation.forfeit import forfeit_target, send_forfeit_prompt
from strife.presentation.user_error import ErrorContext
from strife.replay.profile import ProfileService
from strife.replay.service import ReplayService
from strife.session.errors import SessionError

log = get_logger("commands.strife")


def register_strife_group(
    tree: app_commands.CommandTree,
    *,
    lobby: LobbyService,
    lifecycle: LifecycleService,
    replay: ReplayService,
    profile: ProfileService,
    catalog: CatalogService,
    about: AboutService,
    server_settings: ServerSettingsService,
    registry,
    live_resume_user_pending: Callable[[int], bool] | None = None,
) -> None:
    group = app_commands.Group(
        name="strife",
        description="Strife platform commands",
        guild_only=True,
        allowed_contexts=app_commands.AppCommandContext(guild=True),
    )

    def _creator_lobby_meta(user_id: int):
        lobby_obj = lobby.lobby_by_creator(user_id)
        if lobby_obj is None:
            return None, None
        try:
            return lobby_obj, registry.metadata(lobby_obj.game_key)
        except KeyError:
            return lobby_obj, None

    @group.command(name="catalog", description="Browse available games")
    @app_commands.describe(page="Page number")
    async def catalog_cmd(interaction: discord.Interaction, page: int = 1) -> None:
        await catalog.show(interaction, max(0, page - 1))

    @group.command(name="profile", description="View player stats and recent matches")
    @app_commands.describe(
        user="Player to look up", game="Filter by game", page="Page number"
    )
    async def profile_cmd(
        interaction: discord.Interaction,
        user: discord.User | None = None,
        game: str | None = None,
        page: int = 1,
    ) -> None:
        target = user or interaction.user
        game_key = None
        if game:
            game_key = _resolve_game_key(game)
            if game_key is None:
                await lobby.user_errors.send(interaction, "errors.unknown_game")
                return
        await profile.show(interaction, target, game_key, max(0, page - 1))

    @profile_cmd.autocomplete("game")
    async def profile_game_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return catalog_game_choices(
            list(registry.all()),
            current,
            lobby.text,
            empty_key="autocomplete.no_games",
        )

    async def _require_user_id(
        interaction: discord.Interaction, raw: str
    ) -> int | None:
        user_id = parse_user_id(raw)
        if user_id is None:
            await lobby.user_errors.send(interaction, "errors.unknown_user")
            return None
        return user_id

    def _resolve_game_key(raw: str) -> str | None:
        """Accept a game key or its display name (any case), as typed or picked."""
        needle = raw.strip().casefold()
        for meta in registry.all():
            if needle in (meta.key.casefold(), meta.name.casefold()):
                return meta.key
        return None

    def _game_name(game_key: str) -> str:
        try:
            return registry.metadata(game_key).name
        except KeyError:
            return game_key

    @group.command(name="settings", description="Open lobby settings")
    async def settings_cmd(interaction: discord.Interaction) -> None:
        await lobby.open_settings(interaction)

    @group.command(name="server", description="Configure server-level Strife settings")
    async def server_cmd(interaction: discord.Interaction) -> None:
        await server_settings.open(interaction)

    @group.command(name="forfeit", description="Forfeit your current game")
    async def forfeit_cmd(interaction: discord.Interaction) -> None:
        loc = lobby.registries.location_of(interaction.user.id)
        if (
            (loc is None or loc.kind == "lobby")
            and live_resume_user_pending is not None
            and live_resume_user_pending(interaction.user.id)
        ):
            # Seated in a match deferred at boot: it isn't registered yet,
            # but it is still live, so "not in a game" would be wrong.
            await lobby.user_errors.send(interaction, "errors.match_resuming")
            return
        if loc is None:
            await lobby.user_errors.send(
                interaction,
                "errors.not_in_game",
                context=ErrorContext(interaction=interaction),
            )
            return
        if loc.kind == "lobby":
            await lobby.user_errors.send(
                interaction,
                "errors.not_in_game",
                context=ErrorContext(interaction=interaction, location=loc),
            )
            return
        if loc.kind == "game":
            try:
                session = forfeit_target(lifecycle, loc.thread_id, interaction.user.id)
                await send_forfeit_prompt(interaction, lobby, session)
            except SessionError as e:
                code = {
                    "no_session": "errors.no_session",
                    "game_ending": "errors.game_ending",
                    "match_resuming": "errors.match_resuming",
                }.get(e.code, "common.error")
                await lobby.user_errors.send(interaction, code)
            except PermissionError:
                await lobby.user_errors.send(
                    interaction,
                    "errors.not_in_game",
                    context=ErrorContext(interaction=interaction, location=loc),
                )

    @group.command(name="replay", description="Open a match replay")
    @app_commands.describe(match="6-character match code")
    async def replay_cmd(interaction: discord.Interaction, match: str) -> None:
        await replay.open(interaction, match)

    @replay_cmd.autocomplete("match")
    async def replay_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            if interaction.guild_id is None:
                return replay_match_choices_or_notice(
                    [], has_completed=False, current=current, text=replay.text
                )
            matches = await replay.autocomplete_matches(
                interaction.user.id, interaction.guild_id, limit=25
            )
            choices: list[app_commands.Choice[str]] = []
            has_completed = False
            for match in matches:
                if match.status != "completed":
                    continue
                has_completed = True
                game_name = _game_name(match.game_key)

                result = getattr(match, "result", None)
                result_str = result.capitalize() if result else ""

                duration_str = ""
                if match.started_at and match.ended_at:
                    diff = match.ended_at - match.started_at
                    seconds = int(diff.total_seconds())
                    mins, secs = divmod(seconds, 60)
                    duration_str = f"{mins}m {secs}s"
                elif match.total_turns:
                    duration_str = f"{match.total_turns} actions"

                start_time = match.started_at or match.created_at

                parts = [f"#{match.code}", game_name]
                if result_str:
                    parts.append(result_str)
                if match.player_count is not None:
                    parts.append(f"{match.player_count} players")
                if duration_str:
                    parts.append(duration_str)
                parts.append(start_time.strftime("%Y-%m-%d"))
                label = " · ".join(parts)

                if (
                    current.lower() not in label.lower()
                    and current.lower() not in match.code.lower()
                ):
                    continue
                choices.append(app_commands.Choice(name=label[:100], value=match.code))
            return replay_match_choices_or_notice(
                choices,
                has_completed=has_completed,
                current=current,
                text=replay.text,
            )
        except Exception:
            log.exception("Slash autocomplete failed for option %r", "match")
            return notice_choices(replay.text.get("autocomplete.no_matching_options"))

    @group.command(name="about", description="Information about the Strife platform")
    async def about_cmd(interaction: discord.Interaction) -> None:
        await about.show(interaction)

    bot_group = app_commands.Group(
        name="bot", description="Manage lobby bots", parent=group
    )

    @bot_group.command(name="add", description="Add bots to your lobby")
    @app_commands.describe(difficulty="Bot difficulty", number="How many bots (1-5)")
    async def bot_add(
        interaction: discord.Interaction,
        difficulty: str | None = None,
        number: app_commands.Range[int, 1, 5] = 1,
    ) -> None:
        await lobby.add_bots(interaction, difficulty, int(number))

    @bot_add.autocomplete("difficulty")
    async def bot_add_difficulty_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        lobby_obj, meta = _creator_lobby_meta(interaction.user.id)
        return bot_add_difficulty_choices(lobby_obj, meta, lobby.text, current)

    @bot_group.command(name="remove", description="Remove a bot from your lobby")
    @app_commands.describe(name="Bot name")
    async def bot_remove(interaction: discord.Interaction, name: str) -> None:
        await lobby.remove_bot(interaction, name)

    @bot_remove.autocomplete("name")
    async def bot_remove_name_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        lobby_obj, _meta = _creator_lobby_meta(interaction.user.id)
        return bot_remove_name_choices(lobby_obj, lobby.text, current)

    lobby_group = app_commands.Group(
        name="lobby", description="Manage game lobbies", parent=group
    )

    @lobby_group.command(name="join", description="Join a lobby by host")
    @app_commands.describe(creator="Host of the lobby to join")
    async def lobby_join(interaction: discord.Interaction, creator: str) -> None:
        creator_id = await _require_user_id(interaction, creator)
        if creator_id is None:
            return
        await lobby.join_by_creator(interaction, creator_id)

    @lobby_join.autocomplete("creator")
    async def lobby_join_creator_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return open_lobby_creator_choices(
            lobby.registries.lobbies.values(),
            guild_id=interaction.guild_id,
            game_name=_game_name,
            current=current,
            text=lobby.text,
        )

    @lobby_group.command(name="leave", description="Leave your current lobby")
    async def lobby_leave(interaction: discord.Interaction) -> None:
        await lobby.leave_current(interaction)

    @lobby_group.command(name="ready", description="Toggle ready in your lobby")
    async def lobby_ready(interaction: discord.Interaction) -> None:
        await lobby.toggle_ready(interaction)

    @lobby_group.command(name="kick", description="Kick a player from your lobby")
    @app_commands.describe(user="Player to kick")
    async def lobby_kick(interaction: discord.Interaction, user: str) -> None:
        user_id = await _require_user_id(interaction, user)
        if user_id is None:
            return
        await lobby.kick_member(interaction, user_id)

    @lobby_kick.autocomplete("user")
    async def lobby_kick_user_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        lobby_obj, _meta = _creator_lobby_meta(interaction.user.id)
        kickable = []
        if lobby_obj is not None:
            kickable = [
                (member.user_id, member.display_name)
                for member in lobby_obj.members
                if member.user_id != lobby_obj.creator_id
            ]
        return named_id_choices(
            kickable,
            current,
            lobby.text,
            lobby=lobby_obj,
            empty_key="autocomplete.no_one_to_kick",
            not_creator_key="autocomplete.not_creator_kick",
        )

    @lobby_group.command(name="end", description="End your lobby")
    async def lobby_end(interaction: discord.Interaction) -> None:
        await lobby.end_lobby(interaction)

    @lobby_group.command(
        name="clear-ready", description="Clear ready for everyone in your lobby"
    )
    async def lobby_clear_ready(interaction: discord.Interaction) -> None:
        await lobby.clear_ready(interaction)

    @lobby_group.command(name="privacy", description="Set lobby privacy")
    @app_commands.describe(private="Whether the lobby requires join approval")
    async def lobby_privacy(interaction: discord.Interaction, private: bool) -> None:
        await lobby.set_privacy(interaction, private)

    @lobby_group.command(
        name="reset-privacy",
        description="Immediately open the lobby and clear all access lists",
    )
    async def lobby_reset_privacy(interaction: discord.Interaction) -> None:
        await lobby.reset_privacy(interaction)

    @lobby_group.command(name="reset-rules", description="Reset game rules to defaults")
    async def lobby_reset_rules(interaction: discord.Interaction) -> None:
        await lobby.reset_rules(interaction)

    @lobby_group.command(
        name="option", description="Set a game rule option for your lobby"
    )
    @app_commands.describe(key="Option to change", value="New value")
    async def lobby_option(
        interaction: discord.Interaction, key: str, value: str
    ) -> None:
        await lobby.set_option(interaction, key, value)

    @lobby_option.autocomplete("key")
    async def lobby_option_key_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        lobby_obj, meta = _creator_lobby_meta(interaction.user.id)
        return option_key_choices(lobby_obj, meta, lobby.text, current)

    @lobby_option.autocomplete("value")
    async def lobby_option_value_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        key = None
        if interaction.namespace is not None:
            key = getattr(interaction.namespace, "key", None)
        lobby_obj, meta = _creator_lobby_meta(interaction.user.id)
        return option_value_choices(lobby_obj, meta, key, lobby.text, current)

    @lobby_group.command(name="approve", description="Approve a pending join request")
    @app_commands.describe(user="Player to approve")
    async def lobby_approve(interaction: discord.Interaction, user: str) -> None:
        user_id = await _require_user_id(interaction, user)
        if user_id is None:
            return
        await lobby.approve_request(interaction, user_id)

    @lobby_approve.autocomplete("user")
    async def lobby_approve_user_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        lobby_obj, _meta = _creator_lobby_meta(interaction.user.id)
        pending = []
        if lobby_obj is not None:
            pending = list(lobby_obj.pending_requests.items())
        return named_id_choices(
            pending,
            current,
            lobby.text,
            lobby=lobby_obj,
            empty_key="autocomplete.no_pending_requests",
            not_creator_key="autocomplete.not_creator_approve",
        )

    @lobby_group.command(name="deny", description="Deny a pending join request")
    @app_commands.describe(user="Player to deny")
    async def lobby_deny(interaction: discord.Interaction, user: str) -> None:
        user_id = await _require_user_id(interaction, user)
        if user_id is None:
            return
        await lobby.deny_request(interaction, user_id)

    @lobby_deny.autocomplete("user")
    async def lobby_deny_user_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        lobby_obj, _meta = _creator_lobby_meta(interaction.user.id)
        pending = []
        if lobby_obj is not None:
            pending = list(lobby_obj.pending_requests.items())
        return named_id_choices(
            pending,
            current,
            lobby.text,
            lobby=lobby_obj,
            empty_key="autocomplete.no_pending_requests",
            not_creator_key="autocomplete.not_creator_deny",
        )

    @lobby_group.command(
        name="preapprove", description="Pre-approve a player for a private lobby"
    )
    @app_commands.describe(user="Player to pre-approve")
    async def lobby_preapprove(
        interaction: discord.Interaction, user: discord.User
    ) -> None:
        await lobby.preapprove_user(interaction, user.id)

    @lobby_group.command(
        name="revoke-approval", description="Revoke a player's pre-approval"
    )
    @app_commands.describe(user="Player to revoke")
    async def lobby_revoke_approval(
        interaction: discord.Interaction, user: str
    ) -> None:
        user_id = await _require_user_id(interaction, user)
        if user_id is None:
            return
        await lobby.revoke_approval(interaction, user_id)

    @lobby_revoke_approval.autocomplete("user")
    async def lobby_revoke_user_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        lobby_obj, _meta = _creator_lobby_meta(interaction.user.id)
        preapproved = []
        if lobby_obj is not None:
            seated = {member.user_id for member in lobby_obj.members}
            preapproved = await user_name_pairs(
                interaction,
                [user_id for user_id in lobby_obj.approved if user_id not in seated],
                lobby.text,
                guild_id=lobby_obj.guild_id,
            )
        return named_id_choices(
            preapproved,
            current,
            lobby.text,
            lobby=lobby_obj,
            empty_key="autocomplete.no_preapproved_users",
            not_creator_key="autocomplete.not_creator_revoke",
        )

    @lobby_group.command(
        name="blacklist-add",
        description="Remove a player and block them from joining this lobby",
    )
    @app_commands.describe(user="Player to blacklist")
    async def lobby_blacklist_add(
        interaction: discord.Interaction, user: discord.User
    ) -> None:
        await lobby.blacklist_add(interaction, user.id)

    @lobby_group.command(
        name="blacklist-remove", description="Unblock a player in this lobby"
    )
    @app_commands.describe(user="Player to unblacklist")
    async def lobby_blacklist_remove(
        interaction: discord.Interaction, user: str
    ) -> None:
        user_id = await _require_user_id(interaction, user)
        if user_id is None:
            return
        await lobby.blacklist_remove(interaction, user_id)

    @lobby_blacklist_remove.autocomplete("user")
    async def lobby_blacklist_remove_user_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        lobby_obj, _meta = _creator_lobby_meta(interaction.user.id)
        blocked = []
        if lobby_obj is not None:
            blocked = await user_name_pairs(
                interaction,
                list(lobby_obj.blacklist),
                lobby.text,
                guild_id=lobby_obj.guild_id,
            )
        return named_id_choices(
            blocked,
            current,
            lobby.text,
            lobby=lobby_obj,
            empty_key="autocomplete.no_blacklisted_users",
            not_creator_key="autocomplete.not_creator_unblacklist",
        )

    tree.add_command(group)
