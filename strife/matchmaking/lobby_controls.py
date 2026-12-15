from __future__ import annotations

import discord

from strife.commands.autocomplete import user_name_pairs
from strife.engine.metadata import OptionType
from strife.matchmaking.lobby import Lobby, LobbyGone
from strife.matchmaking.settings_view import (
    access_pages,
    build_lobby_confirmation,
    build_settings_view,
    normalize_settings_tab,
)
from strife.presentation.compiler import LayoutError
from strife.presentation.modals import IntRangeModal
from strife.presentation.settings import int_setting_bounds
from strife.routing import prefixes as P
from strife.routing.custom_id import Route


class LobbyControlsMixin:
    @staticmethod
    def _panel_offers(
        interaction: discord.Interaction, *, check_choice: bool = False
    ) -> bool:
        data = interaction.data or {}
        custom_id = data.get("custom_id")
        if not custom_id or interaction.message is None:
            return False
        panel = discord.ui.LayoutView.from_message(interaction.message)
        for item in panel.walk_children():
            if getattr(item, "custom_id", None) != custom_id:
                continue
            if check_choice and data.get("values"):
                # The signed ID binds the page, not the user-supplied selection.
                return isinstance(item, discord.ui.Select) and any(
                    data["values"] == [option.value] for option in item.options
                )
            return True
        return False

    async def _send_settings(
        self,
        lobby: Lobby,
        interaction: discord.Interaction,
        *,
        tab: str = "general",
        edit: bool = False,
    ) -> None:
        meta = self._meta(lobby.game_key)
        tab = normalize_settings_tab(tab)
        if tab == "rules" and not meta.settings:
            tab = "general"
        readonly = interaction.user.id != lobby.creator_id
        access_names: dict[int, str] | None = None
        pages = None
        if tab == "access" and not readonly:
            pages = access_pages(
                lobby, interaction.extras.get("lobby_access_pages", {})
            )
            wanted = [uid for page in pages for uid in page.ids]
            if wanted:
                pairs = await user_name_pairs(
                    interaction, wanted, self.text, guild_id=lobby.guild_id
                )
                access_names = dict(pairs)
        try:
            view = build_settings_view(
                lobby,
                meta,
                self.emoji,
                self.text,
                interaction,
                tab=tab,
                readonly=readonly,
                owner_ids=self.owner_ids(),
                access_names=access_names,
                pages=pages,
            )
            compiled = self.compiler.compile(
                view, resource_id=lobby.thread_id, prefix=P.LOBBY_SETTINGS
            )
        except LayoutError:
            await self._error(interaction, "common.error", lobby=lobby)
            return
        if edit or interaction.response.is_done():
            await interaction.edit_original_response(view=compiled)
        else:
            await interaction.response.send_message(view=compiled, ephemeral=True)

    async def _sync_lobby_after_creator_edit(
        self,
        lobby: Lobby,
        interaction: discord.Interaction,
        route: Route,
        *,
        default_settings_tab: str | None = None,
    ) -> None:
        settings_tab = route.payload.get("settings_tab", default_settings_tab)
        if settings_tab:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
            await self._refresh(lobby, interaction)
            await self._send_settings(lobby, interaction, tab=settings_tab, edit=True)
            return
        await self._refresh(lobby, interaction)

    async def _settings(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if not self._is_lobby_member(lobby, interaction.user.id):
            await self._error(interaction, "errors.not_in_lobby", lobby=lobby)
            return
        tab = normalize_settings_tab(route.payload.get("tab"))
        if route.source == "tab":
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
            await self._send_settings(lobby, interaction, tab=tab, edit=True)
            return
        await self._send_settings(lobby, interaction, tab=tab, edit=False)

    async def _privacy(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        values = interaction.data.get("values") if interaction.data else []
        if values:
            if values not in (["public"], ["private"]):
                await self._error(interaction, "common.error", lobby=lobby)
                return
            lobby.private = values[0] == "private"
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="general", edit=True)
        await self._refresh(lobby, interaction)

    async def _confirmed_host_action(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> bool:
        # Both clicks go through handle's channel, live lobby, frozen state and
        # host checks under the lobby lock. Bind the second to this host/panel too.
        end = route.prefix == P.LOBBY_END
        action = "end" if end else "reset_priv"
        if not self._panel_offers(interaction):
            await self._error(interaction, "common.error", lobby=lobby)
            return False
        if route.source == action:
            view = build_lobby_confirmation(
                lobby,
                self._meta(lobby.game_key),
                self.emoji,
                self.text,
                end=end,
                message_id=interaction.message.id,
            )
            compiled = self.compiler.compile(
                view, resource_id=lobby.thread_id, prefix=route.prefix
            )
            await interaction.edit_original_response(view=compiled)
            return False
        if (
            route.source != f"confirm_{action}"
            or route.payload.get("actor") != interaction.user.id
            or route.payload.get("message") != interaction.message.id
        ):
            await self._error(interaction, "common.error", lobby=lobby)
            return False
        return True

    async def _reset_privacy(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if not await self._confirmed_host_action(lobby, route, interaction):
            return
        lobby.private = False
        lobby.approved.clear()
        lobby.pending_requests.clear()
        lobby.denied.clear()
        lobby.blacklist.clear()
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="general", edit=True)
        await self._refresh(lobby, interaction)

    def _apply_int_setting(self, lobby: Lobby, option, value: int) -> bool:
        minimum, maximum = int_setting_bounds(option)
        if value < minimum or value > maximum:
            return False
        lobby.settings[option.key] = value
        return True

    async def _option(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        key = route.payload.get("option_key")
        opt_type = route.payload.get("option_type")
        values = interaction.data.get("values") if interaction.data else []
        before = dict(lobby.settings)
        if key and values:
            meta = self._meta(lobby.game_key)
            option = next((o for o in meta.settings if o.key == key), None)
            if option is None:
                await self._error(interaction, "common.error", lobby=lobby)
                return
            raw = values[0]
            if opt_type == OptionType.BOOL.value:
                if raw not in {"true", "false"}:
                    await self._error(interaction, "common.error", lobby=lobby)
                    return
                lobby.settings[key] = raw == "true"
            elif opt_type == OptionType.INT.value:
                try:
                    value = int(raw)
                except ValueError:
                    await self._error(interaction, "common.error", lobby=lobby)
                    return
                if not self._apply_int_setting(lobby, option, value):
                    await self._error(interaction, "common.error", lobby=lobby)
                    return
            else:
                if (
                    option.type == OptionType.CHOICE
                    and option.choices
                    and raw not in option.choices
                ):
                    await self._error(interaction, "common.error", lobby=lobby)
                    return
                lobby.settings[key] = raw
        if lobby.settings != before:
            lobby.reset_ready()
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="rules", edit=True)
        await self._refresh(lobby, interaction)

    async def _option_modal(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        key = route.payload.get("option_key")
        if not key:
            await self._error(interaction, "common.error", lobby=lobby)
            return
        meta = self._meta(lobby.game_key)
        option = next((o for o in meta.settings if o.key == key), None)
        if option is None or option.type != OptionType.INT:
            await self._error(interaction, "common.error", lobby=lobby)
            return
        minimum, maximum = int_setting_bounds(option)
        current = int(lobby.settings.get(option.key, option.default))

        async def on_submit(modal_interaction: discord.Interaction, value: int) -> None:
            try:
                await apply(modal_interaction, value)
            except LobbyGone:
                await self._error(modal_interaction, "lobby.already_dead")

        async def apply(modal_interaction: discord.Interaction, value: int) -> None:
            # The modal can sit open while the lobby starts, ends, or changes hands.
            if not modal_interaction.response.is_done():
                await modal_interaction.response.defer()
            async with lobby.lock:
                if self.registries.get_lobby(lobby.thread_id) is not lobby:
                    await self._error(modal_interaction, "lobby.already_dead")
                    return
                if modal_interaction.user.id != lobby.creator_id:
                    await self._error(
                        modal_interaction, "lobby.creator_only", lobby=lobby
                    )
                    return
                if await self._reject_frozen_lobby(lobby, modal_interaction):
                    return
                before = dict(lobby.settings)
                self._apply_int_setting(lobby, option, value)
                if lobby.settings != before:
                    lobby.reset_ready()
                await self._send_settings(
                    lobby, modal_interaction, tab="rules", edit=True
                )
                await self._refresh(lobby, modal_interaction)

        modal = IntRangeModal(
            title=self.text.get("lobby.int_option_modal_title", title=option.title),
            label=self.text.get(
                "lobby.int_option_modal_label", minimum=minimum, maximum=maximum
            ),
            placeholder=self.text.get("lobby.int_option_modal_placeholder"),
            default=current,
            minimum=minimum,
            maximum=maximum,
            on_submit_cb=on_submit,
            error_message=self.text.get("lobby.invalid_int_option"),
            range_error_message=self.text.get(
                "lobby.int_option_out_of_range", minimum=minimum, maximum=maximum
            ),
            compiler=self.compiler,
            emoji=self.emoji,
            text=self.text,
        )
        await interaction.response.send_modal(modal)

    async def _reset_rules(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if interaction.user.id != lobby.creator_id:
            await self._error(interaction, "lobby.creator_only", lobby=lobby)
            return
        before = lobby.settings
        lobby.settings = self._default_settings(self._meta(lobby.game_key))
        if lobby.settings != before:
            lobby.reset_ready()
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        await self._send_settings(lobby, interaction, tab="rules", edit=True)
        await self._refresh(lobby, interaction)

    async def _end(
        self, lobby: Lobby, route: Route, interaction: discord.Interaction
    ) -> None:
        if not await self._confirmed_host_action(lobby, route, interaction):
            return
        await self._teardown(lobby, interaction)
        # The normal close feedback is a followup; retire the confirmation panel.
        await interaction.delete_original_response()
