from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import discord

from strife.config.text import TextConfig
from strife.logging import get_logger
from strife.presentation.feedback import (
    disable_feedback_actions,
    view_belongs_to_clicked_resource,
)
from strife.presentation.forfeit import (
    cancel_forfeit_prompt,
    forfeit_target,
    offers_forfeit_action,
    send_forfeit_prompt,
)
from strife.presentation.user_error import ErrorContext, UserErrorPresenter
from strife.routing import prefixes as P
from strife.routing.custom_id import CustomIdEncoder, CustomIdError, PayloadExpired
from strife.session.errors import SessionError

log = get_logger("routing.router")


@dataclass
class InteractionInput:
    actor: discord.abc.User
    source: str
    args: dict
    interaction: discord.Interaction
    values: list[str] | None = None


_RUNTIME_ERROR_CODES = {
    "cannot_act": "common.cannot_act",
    "not_a_player": "errors.not_a_player",
    "invalid_action": "errors.invalid_action",
    "rematch_expired": "errors.rematch_expired",
    "rematch_not_eligible": "errors.rematch_not_eligible",
    "rematch_unavailable": "errors.rematch_unavailable",
    "no_session": "errors.no_session",
    "unknown_game": "errors.unknown_game",
    "query_failed": "common.error",
    "already_in_session": "errors.already_in_session",
    "game_ending": "errors.game_ending",
    "match_resuming": "errors.match_resuming",
}


class InteractionRouter:
    def __init__(
        self,
        *,
        sessions: object,
        replay: object | None,
        lobby: object | None,
        lifecycle: object | None,
        profile: object | None,
        catalog: object | None,
        about: object | None = None,
        server_settings: object | None = None,
        encoder: CustomIdEncoder,
        text: TextConfig,
        user_errors: UserErrorPresenter,
        wait_until_live_resumed: Callable[[], Awaitable[None]] | None = None,
        live_resume_pending: Callable[[int], bool] | None = None,
    ) -> None:
        self.sessions = sessions
        self.replay = replay
        self.lobby = lobby
        self.lifecycle = lifecycle
        self.profile = profile
        self.catalog = catalog
        self.about = about
        self.server_settings = server_settings
        self.encoder = encoder
        self.text = text
        self.user_errors = user_errors
        self._wait_until_live_resumed = wait_until_live_resumed
        self._live_resume_pending = live_resume_pending

    async def _error(
        self,
        interaction: discord.Interaction,
        code: str,
        *,
        user_id: int | None = None,
    ) -> None:
        await self.user_errors.send(
            interaction,
            code,
            context=ErrorContext(
                interaction=interaction,
                user_id=user_id or interaction.user.id,
                location=(
                    self.sessions.location_of(user_id or interaction.user.id)
                    if hasattr(self.sessions, "location_of")
                    else None
                ),
            ),
        )

    async def dispatch(self, interaction: discord.Interaction) -> None:
        custom_id = interaction.data.get("custom_id") if interaction.data else None
        if not custom_id:
            return
        try:
            route = self.encoder.decode(custom_id)
        except PayloadExpired, CustomIdError:
            await self._error(interaction, "common.button_expired")
            return
        except (KeyError, ValueError, TypeError) as exc:
            log.warning("Bad custom_id %s: %s", custom_id, exc)
            await self._error(interaction, "common.error")
            return

        if route.prefix == P.REPLAY_NOOP:
            await self._defer(interaction)
            return

        try:
            if route.prefix in P.GAME_PREFIXES:
                await self._handle_game(route, interaction)
            elif route.prefix == P.R_NAV:
                await self._handle_replay(route, interaction)
            elif route.prefix == P.REMATCH:
                await self._handle_rematch(route, interaction)
            elif route.prefix in P.LOBBY_PREFIXES:
                await self._handle_lobby(route, interaction)
            elif route.prefix == P.CAT_NAV:
                await self._handle_catalog(route, interaction)
            elif route.prefix == P.PROF_NAV:
                await self._handle_profile(route, interaction)
            elif route.prefix == P.ABOUT_NAV:
                await self._handle_about(route, interaction)
            elif route.prefix == P.FORFEIT:
                await self._handle_forfeit(route, interaction)
            elif route.prefix in P.SERVER_PREFIXES:
                await self._handle_server(route, interaction)
            else:
                log.warning("Unknown prefix %s", route.prefix)
                await self._error(interaction, "common.error")
        except PermissionError:
            await self._error(interaction, "common.forbidden")
        except SessionError as exc:
            code = _RUNTIME_ERROR_CODES.get(exc.code)
            if code:
                await self._error(interaction, code)
            else:
                log.exception("Router session error")
                await self._error(interaction, "common.error")
        except Exception:
            log.exception("Unhandled router error")
            await self._error(interaction, "common.error")

    async def _handle_game(self, route, interaction: discord.Interaction) -> None:
        session = self.sessions.get_game(route.resource_id)
        if session is None and self._wait_until_live_resumed is not None:
            # After a restart, live matches register one by one; don't call a
            # still-resuming match ended (that would disable its board).
            await self._defer(interaction)
            await self._wait_until_live_resumed()
            session = self.sessions.get_game(route.resource_id)
        if (
            session is None
            and self._live_resume_pending is not None
            and self._live_resume_pending(route.resource_id)
        ):
            # Resume was deferred (Discord or the DB failed at boot); the
            # match is still live, so keep its board enabled.
            await self._error(interaction, "errors.match_resuming")
            return
        if session is None:
            await self._disable_and_report_ended(interaction, "common.game_ended")
            return

        args = dict(route.payload)
        is_query = bool(args.pop("q", None))
        if is_query:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True, thinking=False)
            if await session.handle_query(route.source, interaction):
                return
            await self._error(interaction, "errors.invalid_action")
            return

        values = interaction.data.get("values") if interaction.data else None
        if values:
            args["values"] = values
            if len(values) == 1:
                args["value"] = values[0]
        await self._defer(interaction)
        waiting_on_others = await session.submit(
            InteractionInput(
                actor=interaction.user,
                source=route.source,
                args=args,
                interaction=interaction,
                values=values,
            )
        )
        if waiting_on_others and self.lobby is not None:
            await self.lobby.user_success.send(interaction, "game.action_received")

    def _replay_open_target(
        self, route, interaction: discord.Interaction
    ) -> str | int | None:
        """Signed match id, or a select's match code.

        ``MatchRepository.get`` treats an int as a primary key. Those ids only
        come from the signed custom_id (a ``fresh`` results button). A profile
        select's values are match codes. A client integer is neither, and used
        to open whatever match that id happened to be.
        """
        if route.payload.get("fresh"):
            return route.resource_id
        data = interaction.data if interaction.data else None
        values = data.get("values") if data else None
        if not values:
            return route.resource_id
        raw = values[0]
        if isinstance(raw, str):
            return raw
        return None

    async def _handle_replay(self, route, interaction: discord.Interaction) -> None:
        if self.replay is None:
            await self._error(interaction, "common.error")
            return
        if route.source == "open" or route.payload.get("fresh"):
            target = self._replay_open_target(route, interaction)
            if target is None:
                await self._error(interaction, "common.match_not_found")
                return
            await self.replay.open(interaction, target)
            return
        owner_id = int(route.payload.get("owner", interaction.user.id))
        if "owner" in route.payload and owner_id != interaction.user.id:
            await self._error(interaction, "common.replay_owner_only")
            return
        if route.payload.get("jump"):
            total = int(route.payload.get("total", 1))
            frame = int(route.payload.get("frame", 0))
            await self.replay.open_jump_modal(
                interaction,
                route.resource_id,
                owner_id=owner_id,
                total=total,
                frame=frame,
            )
            return
        frame = int(route.payload.get("frame", 0))
        await self.replay.render_frame(
            route.resource_id, frame, interaction, owner_id=owner_id
        )

    async def _handle_rematch(self, route, interaction: discord.Interaction) -> None:
        if self.lifecycle is None:
            await self._error(interaction, "common.error")
            return
        await self._defer(interaction)
        try:
            await self.lifecycle.register_rematch_vote(
                route.resource_id, interaction.user
            )
        except SessionError as exc:
            busy_id = getattr(exc, "user_id", None)
            if exc.code != "rematch_member_busy" or busy_id is None:
                raise
            await self.user_errors.send(
                interaction,
                "errors.rematch_member_busy",
                context=ErrorContext(
                    interaction=interaction,
                    user_id=interaction.user.id,
                    reason_kwargs={"player": f"<@{busy_id}>"},
                ),
            )

    async def _handle_lobby(self, route, interaction: discord.Interaction) -> None:
        if self.lobby is None:
            await self._error(interaction, "common.error")
            return
        await self.lobby.handle(route, interaction)

    async def _handle_catalog(self, route, interaction: discord.Interaction) -> None:
        if self.catalog is None:
            await self._error(interaction, "common.error")
            return
        from_about = bool(route.payload.get("from_about"))
        if route.payload.get("jump"):
            pages = int(route.payload.get("pages", 1))
            page = int(route.payload.get("page", 0))
            await self.catalog.open_jump_modal(
                interaction, pages=pages, page=page, from_about=from_about
            )
            return
        play_game = route.payload.get("play")
        if play_game:
            if self.lobby is None:
                await self._error(interaction, "common.error")
                return
            await self.lobby.create_lobby(interaction, play_game, private=False)
            return
        page = int(route.payload.get("page", 0))
        if interaction.message is not None:
            await self.catalog.navigate(interaction, page, from_about=from_about)
        else:
            await self.catalog.show(interaction, page)

    async def _handle_profile(self, route, interaction: discord.Interaction) -> None:
        if self.profile is None:
            await self._error(interaction, "common.error")
            return
        if route.payload.get("jump"):
            await self.profile.open_jump_modal(interaction, route)
            return
        if route.source == "profile" and not interaction.response.is_done():
            await self.profile.show(interaction, interaction.user, None, 0)
        else:
            await self.profile.navigate(interaction, route)

    async def _handle_server(self, route, interaction: discord.Interaction) -> None:
        if self.server_settings is None:
            await self._error(interaction, "common.error")
            return
        member = interaction.user
        if (
            not isinstance(member, discord.Member)
            or not member.guild_permissions.administrator
        ):
            await self._error(interaction, "errors.admin_required")
            return
        if route.prefix == P.SERVER_CHANNEL:
            values = interaction.data.get("values") if interaction.data else []
            if not values:
                await self._defer(interaction)
                return
            await self.server_settings.set_channel(interaction, int(values[0]))
            return
        if route.prefix == P.SERVER_CLEAR:
            await self.server_settings.clear_channel(interaction)
            return
        await self._defer(interaction)

    async def _handle_about(self, route, interaction: discord.Interaction) -> None:
        if self.about is None:
            await self._error(interaction, "common.error")
            return
        await self.about.navigate(interaction, route)

    async def _defer(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()

    async def _disable_and_report_ended(
        self, interaction: discord.Interaction, message_key: str
    ) -> None:
        if interaction.message:
            try:
                view = discord.ui.LayoutView.from_message(interaction.message)
                if view_belongs_to_clicked_resource(view, interaction):
                    for item in view.walk_children():
                        if hasattr(item, "disabled"):
                            item.disabled = True

                    if not interaction.response.is_done():
                        await interaction.response.edit_message(view=view)
                    else:
                        await interaction.message.edit(view=view)

                    await self._error(interaction, message_key)
                    return
            except Exception as exc:  # noqa: BLE001
                log.warning("Failed to disable components on old message: %s", exc)

        await self._error(interaction, message_key)

    async def _handle_forfeit(self, route, interaction: discord.Interaction) -> None:
        if self.lifecycle is None or self.lobby is None:
            await self._error(interaction, "common.error")
            return
        thread_id = route.resource_id
        user_id = interaction.user.id
        if route.source != "forfeit":
            if route.source not in ("confirm", "cancel") or not offers_forfeit_action(
                interaction
            ):
                await self._error(interaction, "common.button_expired")
                return
            if route.payload.get("u") != user_id:
                await self._error(interaction, "common.forbidden")
                return
            if route.source == "cancel":
                await cancel_forfeit_prompt(interaction, self.lobby, thread_id)
                return
            await self._defer(interaction)

        if (
            self.sessions.get_game(thread_id) is None
            and self._live_resume_pending is not None
            and self._live_resume_pending(thread_id)
        ):
            # Keep the button: the match is live and the forfeit works once
            # it resumes.
            await self._error(interaction, "errors.match_resuming")
            return

        try:
            session = forfeit_target(self.lifecycle, thread_id, user_id)
            if route.source == "forfeit":
                if offers_forfeit_action(interaction):
                    await disable_feedback_actions(interaction)
                await send_forfeit_prompt(interaction, self.lobby, session)
                return
            # No await between checking the signed match and lifecycle's lookup.
            if route.payload.get("m") != session._match_id:
                raise SessionError("no_session")
            await self.lifecycle.forfeit(thread_id, user_id)
            await self.lobby.user_success.send(interaction, "match.forfeited")
        except SessionError as e:
            await self._error(
                interaction, _RUNTIME_ERROR_CODES.get(e.code, "common.error")
            )
            if e.code == "match_resuming":
                return
        except PermissionError:
            await self._error(interaction, "errors.not_in_game")
        if route.source == "confirm":
            # Success and terminal errors are private followups. Another click
            # may have already retired the same prompt.
            try:
                await interaction.delete_original_response()
            except discord.NotFound:
                pass
