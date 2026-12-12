from __future__ import annotations

import discord

from strife.matchmaking.lobby import (
    Lobby,
    QueuedBot,
    allocate_bot_name,
    parse_snowflake,
)
from strife.routing.custom_id import Route


class LobbyModerationMixin:
    async def _selected_user_id(
        self, lobby: Lobby, values: list, interaction: discord.Interaction
    ) -> int | None:
        """The user a select picked; a forged non-id value gets ``unknown_user``."""
        target_id = parse_snowflake(values[0])
        if target_id is None:
            await self._error(interaction, "errors.unknown_user", lobby=lobby)
        return target_id

    async def _approve(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        values = interaction.data.get("values") if interaction.data else []
        if values:
            target_id = await self._selected_user_id(lobby, values, interaction)
            if target_id is None:
                return
            if target_id not in lobby.pending_requests:
                # Withdrawn, or seated elsewhere, since this card was drawn.
                await self._error(interaction, "errors.no_pending_request", lobby=lobby)
                await self._refresh(lobby, interaction)
                return
            meta = self._meta(lobby.game_key)
            if lobby.is_full(meta):
                await self._error(interaction, "errors.lobby_full_creator", lobby=lobby)
                return
            if target_id in lobby.blacklist:
                await self._error(interaction, "errors.blacklisted", lobby=lobby)
                return
            display_name = lobby.pending_requests[target_id]
            if not self._is_lobby_member(lobby, target_id) and not await self._seat_member(
                lobby, target_id, display_name, interaction
            ):
                await self._refresh(lobby, interaction)
                return
            lobby.pending_requests.pop(target_id, None)
            lobby.approved.add(target_id)
            lobby.denied.discard(target_id)
        await self._sync_lobby_after_creator_edit(lobby, interaction, route)

    async def _deny(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        values = interaction.data.get("values") if interaction.data else []
        if values:
            target_id = await self._selected_user_id(lobby, values, interaction)
            if target_id is None:
                return
            if target_id not in lobby.pending_requests:
                await self._error(interaction, "errors.no_pending_request", lobby=lobby)
                await self._refresh(lobby, interaction)
                return
            if self._is_lobby_member(lobby, target_id):
                lobby.pending_requests.pop(target_id, None)
                await self._error(interaction, "errors.no_pending_request", lobby=lobby)
                await self._refresh(lobby, interaction)
                return
            lobby.pending_requests.pop(target_id, None)
            lobby.denied.add(target_id)
        await self._sync_lobby_after_creator_edit(lobby, interaction, route)

    async def _add_blacklist(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        values = interaction.data.get("values") if interaction.data else []
        if values:
            target_id = await self._selected_user_id(lobby, values, interaction)
            if target_id is None:
                return
            if target_id == lobby.creator_id:
                await self._error(
                    interaction, "errors.cannot_blacklist_self", lobby=lobby
                )
                return
            lobby.blacklist.add(target_id)
            lobby.approved.discard(target_id)
            lobby.pending_requests.pop(target_id, None)
            await self._eject_member(lobby, target_id)
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="access", edit=True)
        await self._refresh(lobby, interaction)

    async def _remove_blacklist(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        values = interaction.data.get("values") if interaction.data else []
        if values:
            target_id = await self._selected_user_id(lobby, values, interaction)
            if target_id is None:
                return
            if target_id not in lobby.blacklist:
                await self._error(interaction, "errors.not_blacklisted", lobby=lobby)
                return
            lobby.blacklist.discard(target_id)
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="access", edit=True)
        await self._refresh(lobby, interaction)

    async def _bot_add(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        meta = self._meta(lobby.game_key)
        values = interaction.data.get("values") if interaction.data else []
        if values:
            difficulty = values[0]
            valid = {spec.difficulty for spec in meta.bots}
            if difficulty not in valid:
                await self._error(interaction, "common.error", lobby=lobby)
                return
            if lobby.is_full(meta):
                await self._error(interaction, "errors.lobby_full_creator", lobby=lobby)
                return
            lobby.bots.append(
                QueuedBot(
                    name=allocate_bot_name(lobby.bots, difficulty),
                    difficulty=difficulty,
                )
            )
            lobby.reset_ready()
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="general", edit=True)
        await self._refresh(lobby, interaction)

    async def _bot_remove(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        values = interaction.data.get("values") if interaction.data else []
        if values:
            name = values[0]
            if not any(bot.name == name for bot in lobby.bots):
                await self._error(interaction, "common.error", lobby=lobby)
                return
            lobby.bots = [bot for bot in lobby.bots if bot.name != name]
            lobby.reset_ready()
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="general", edit=True)
        await self._refresh(lobby, interaction)

    async def _kick(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        values = interaction.data.get("values") if interaction.data else []
        kicked_name: str | None = None
        if values:
            target_id = await self._selected_user_id(lobby, values, interaction)
            if target_id is None:
                return
            if target_id == lobby.creator_id:
                await self._error(interaction, "errors.cannot_kick_self", lobby=lobby)
                return
            member = next((m for m in lobby.members if m.user_id == target_id), None)
            if member is None:
                await self._error(
                    interaction, "errors.kick_target_not_seated", lobby=lobby
                )
                return
            kicked_name = member.display_name
            lobby.approved.discard(target_id)
            lobby.pending_requests.pop(target_id, None)
            await self._eject_member(lobby, target_id)
            if not lobby.members:
                if not interaction.response.is_done():
                    await interaction.response.defer(ephemeral=True)
                await self._teardown(lobby, interaction)
                return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="access", edit=True)
        if await self._refresh(lobby, interaction) and kicked_name:
            await self._success(interaction, "lobby.player_kicked", name=kicked_name)

    async def _clear_ready(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        lobby.ready.clear()
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="general", edit=True)
        if await self._refresh(lobby, interaction):
            await self._success(interaction, "lobby.ready_cleared")

    async def _pre_approve(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        if not lobby.private:
            await self._error(interaction, "common.error", lobby=lobby)
            return
        values = interaction.data.get("values") if interaction.data else []
        approved_name: str | None = None
        if values:
            target_id = await self._selected_user_id(lobby, values, interaction)
            if target_id is None:
                return
            if target_id == lobby.creator_id:
                await self._error(interaction, "common.error", lobby=lobby)
                return
            if target_id in lobby.blacklist:
                await self._error(interaction, "errors.blacklisted", lobby=lobby)
                return
            lobby.approved.add(target_id)
            lobby.denied.discard(target_id)
            lobby.pending_requests.pop(target_id, None)
            approved_name = await self._display_name(interaction.guild, target_id)
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="access", edit=True)
        if await self._refresh(lobby, interaction) and approved_name:
            await self._success(
                interaction, "lobby.player_preapproved", name=approved_name
            )

    async def _revoke_approval(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        values = interaction.data.get("values") if interaction.data else []
        revoked_name: str | None = None
        if values:
            target_id = await self._selected_user_id(lobby, values, interaction)
            if target_id is None:
                return
            seated_ids = {member.user_id for member in lobby.members}
            if target_id not in lobby.approved or target_id in seated_ids:
                await self._error(interaction, "common.error", lobby=lobby)
                return
            lobby.approved.discard(target_id)
            revoked_name = await self._display_name(interaction.guild, target_id)
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="access", edit=True)
        if revoked_name:
            await self._success(
                interaction, "lobby.approval_revoked", name=revoked_name
            )
