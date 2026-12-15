from __future__ import annotations

import math

import discord

from strife.config.text import TextConfig
from strife.engine.registry import GameRegistry
from strife.lifecycle.results import result_icon
from strife.persistence.repositories import (
    MatchRepository,
    UserMatchSummary,
    UserRepository,
    UserStats,
)
from strife.presentation import style
from strife.presentation.compiler import Compiler
from strife.presentation.components import (
    ActionRow,
    Button,
    ButtonStyle,
    Container,
    LayoutView,
    Select,
    SelectChoice,
    small_text,
)
from strife.presentation.modals import edit_pager_message, open_page_jump
from strife.replay.service import ReplayService
from strife.routing import prefixes as P
from strife.routing.custom_id import Route


class ProfileService:
    def __init__(
        self,
        users: UserRepository,
        matches: MatchRepository,
        compiler: Compiler,
        text: TextConfig,
        registry: GameRegistry | None = None,
        replay: ReplayService | None = None,
    ) -> None:
        self.users = users
        self.matches = matches
        self.compiler = compiler
        self.text = text
        self.registry = registry
        self.replay = replay
        self._page_size = 6

    def _game_name(self, game_key: str) -> str:
        if self.registry is not None:
            try:
                return self.registry.metadata(game_key).name
            except KeyError:
                pass  # History can outlive an installed game.
        return game_key

    def _duration_str(self, match: UserMatchSummary) -> str | None:
        if match.started_at and match.ended_at:
            seconds = int((match.ended_at - match.started_at).total_seconds())
            mins, secs = divmod(seconds, 60)
            return f"{mins}m {secs}s" if mins else f"{secs}s"
        if match.total_turns == 1:
            return self.text.get("profile.action_count")
        if match.total_turns:
            return self.text.get("profile.actions_count", count=match.total_turns)
        return None

    def _result_desc(self, match: UserMatchSummary) -> tuple[str, str]:
        """Keep the stored seat's result icon even with a game-specific caption."""
        result = match.result
        if result in {"win", "loss", "draw"}:
            label = self.text.get(f"profile.result_{result}")
        elif result:
            label = result.capitalize()
        else:
            label = self.text.get("profile.result_completed")

        if match.status == "completed":
            outcome = match.outcome or {}
            summary = outcome.get("summary") or {}
            descriptions = outcome.get("player_descriptions") or (
                summary.get("player_descriptions")
                if isinstance(summary, dict)
                else None
            )
            if descriptions and match.seat_index is not None:
                label = descriptions.get(str(match.seat_index)) or label
            return result_icon(result), label
        if match.status == "abandoned":
            if result:
                return "error", self.text.get("profile.result_forfeit", result=label)
            return "error", self.text.get("profile.result_abandoned")
        return "loading", self.text.get("profile.result_active")

    def _add_history(
        self, container: Container, matches: list[UserMatchSummary]
    ) -> None:
        emoji = self.compiler.emoji
        text = self.text
        style.add_section(container, text.get("profile.recent"))
        choices = []
        for match in matches:
            game_name = self._game_name(match.game_key)
            game_icon = emoji.get_game_emoji(match.game_key)
            icon, result = self._result_desc(match)
            role = f" ({match.role_key.title()})" if match.role_key else ""
            details = []
            if match.player_count == 1:
                details.append(text.get("profile.player_count"))
            elif match.player_count is not None:
                details.append(
                    text.get("profile.players_count", count=match.player_count)
                )
            duration = self._duration_str(match)
            if duration:
                details.append(duration)
            started = match.started_at or match.created_at
            meta = " • ".join(
                [f"`#{match.code}`", *details, f"<t:{int(started.timestamp())}:R>"]
            )
            style.add_body(
                container,
                f"{game_icon} **{game_name}**  {emoji.get(icon)} {result}{role}\n{small_text(meta)}",
            )
            if match.status == "completed":
                choices.append(
                    SelectChoice(
                        label=f"{game_name} — #{match.code}",
                        value=match.code,
                        description=" • ".join([result, *details]),
                        emoji=icon,
                    )
                )

        if choices:
            container.add_action_row(
                ActionRow().add_select(
                    Select(
                        source="open",
                        placeholder=text.get("profile.replay_select_placeholder"),
                        choices=choices,
                        route_prefix=P.R_NAV,
                    )
                )
            )
        else:
            style.add_meta(container, text.get("profile.no_completed_replays"))

    def _build_view(
        self,
        user: discord.User,
        *,
        game: str | None,
        page: int,
        pages: int,
        stats: UserStats,
        matches: list[UserMatchSummary],
        rate: int,
    ) -> LayoutView:
        container = Container()
        emoji = self.compiler.emoji
        text = self.text
        forward = emoji.get("forward")
        name = discord.utils.escape_markdown(user.display_name)
        title = text.get("profile.title", name=name, forward=forward)
        if game:
            title += f" {forward} {emoji.get_game_emoji(game)} {self._game_name(game)}"
        style.add_header(container, title, emoji=emoji.get("user"))
        style.add_spacer(container)

        actions = ActionRow()
        if matches:
            style.add_section(
                container,
                text.get("profile.stats_title"),
                text.get(
                    "profile.stats",
                    wins=stats.wins,
                    losses=stats.losses,
                    draws=stats.draws,
                ),
            )
            style.add_meta(
                container, text.get("profile.stats_sub", played=stats.played, rate=rate)
            )
            style.add_divider(container)
            self._add_history(container, matches)
            if pages > 1:
                style.add_pager(
                    container,
                    text,
                    page=page,
                    pages=pages,
                    prefix=P.PROF_NAV,
                    payload={"user": user.id, "game": game},
                )
        else:
            style.add_body(
                container,
                text.get(
                    "profile.no_filtered_matches" if game else "profile.no_matches"
                ),
            )
            actions.add_button(
                Button(
                    source="catalog",
                    label=text.get("errors.browse_games"),
                    style=ButtonStyle.PRIMARY,
                    emoji="game",
                    route_prefix=P.CAT_NAV,
                    payload={"page": 0},
                )
            )
        if game:
            actions.add_button(
                Button(
                    source="clear_filter",
                    label=text.get("profile.clear_filter"),
                    route_prefix=P.PROF_NAV,
                    payload={"user": user.id, "game": None, "page": 0},
                )
            )
        if game or not matches:
            container.add_action_row(actions)
        view = LayoutView()
        view.add_container(container)
        return view

    async def show(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        game: str | None,
        page: int,
        *,
        edit: bool = False,
    ) -> None:
        # Profiles only show what was played in this server.
        guild_id = interaction.guild_id
        if guild_id is None:
            if self.replay is not None:
                await self.replay.user_errors.send(interaction, "errors.guild_only")
            return
        if not interaction.response.is_done():
            if edit:
                await interaction.response.defer()
            else:
                await interaction.response.defer(ephemeral=True, thinking=True)
        stats = await self.users.get_stats(user.id, game, guild_id=guild_id)
        total_matches = await self.matches.count_for_user(
            user.id, game, guild_id=guild_id
        )
        pages = max(1, math.ceil(total_matches / self._page_size))
        page = max(0, min(page, pages - 1))
        match_list = await self.matches.list_for_user(
            user.id,
            game,
            guild_id=guild_id,
            limit=self._page_size,
            offset=page * self._page_size,
        )
        rate = round((stats.wins / stats.played) * 100) if stats.played else 0
        view = self._build_view(
            user,
            game=game,
            page=page,
            pages=pages,
            stats=stats,
            matches=match_list,
            rate=rate,
        )
        compiled = self.compiler.compile(view, resource_id=user.id, prefix=P.PROF_NAV)
        await edit_pager_message(interaction, view=compiled)

    async def _show_page(
        self, interaction: discord.Interaction, route: Route, page: int
    ) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()
        user_id = route.payload.get("user")
        if user_id is not None:
            user = interaction.client.get_user(int(user_id))
            if user is None:
                user = await interaction.client.fetch_user(int(user_id))
        else:
            user = interaction.user
        await self.show(interaction, user, route.payload.get("game"), page, edit=True)

    async def navigate(self, interaction: discord.Interaction, route: Route) -> None:
        await self._show_page(interaction, route, int(route.payload.get("page", 0)))

    async def open_jump_modal(
        self, interaction: discord.Interaction, route: Route
    ) -> None:
        async def on_submit(
            modal_interaction: discord.Interaction, new_page: int
        ) -> None:
            await self._show_page(modal_interaction, route, new_page)

        await open_page_jump(
            interaction,
            self.compiler,
            self.text,
            int(route.payload.get("page", 0)),
            int(route.payload.get("pages", 1)),
            on_submit,
        )
