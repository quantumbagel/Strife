from __future__ import annotations

import math

import discord

from strife.config import AppConfig
from strife.config.text import TextConfig
from strife.engine.registry import GameRegistry
from strife.presentation import style
from strife.presentation.about_view import add_back
from strife.presentation.compiler import Compiler
from strife.presentation.components import (
    Button,
    Container,
    LayoutView,
    Section,
    TextDisplay,
)
from strife.presentation.emoji import EmojiResolver
from strife.presentation.modals import edit_pager_message, open_page_jump
from strife.routing import prefixes as P


class CatalogService:
    def __init__(
        self,
        registry: GameRegistry,
        config: AppConfig,
        compiler: Compiler,
        emoji: EmojiResolver,
        text: TextConfig,
    ) -> None:
        self.registry = registry
        self.config = config
        self.compiler = compiler
        self.emoji = emoji
        self.text = text
        self._page_size = 3

    def _enabled_games(self) -> list:
        return [
            m for m in self.registry.all() if self.config.games.for_game(m.key).enabled
        ]

    def build(self, page: int = 0, *, from_about: bool = False) -> LayoutView:
        games = self._enabled_games()
        pages = max(1, math.ceil(len(games) / self._page_size))
        page = max(0, min(page, pages - 1))
        chunk = games[page * self._page_size : (page + 1) * self._page_size]
        container = Container()
        text, icon = self.text.get, self.emoji.get
        style.add_header(
            container,
            text("catalog.header", forward=icon("forward")),
            emoji=icon("logo"),
        )
        if games:
            key = "catalog.one_game" if len(games) == 1 else "catalog.subtitle"
            style.add_meta(container, text(key, count=len(games)))
        else:
            style.add_body(container, text("catalog.empty"))

        for meta in chunk:
            style.add_divider(container)
            section = Section(
                accessory=Button(
                    source="play",
                    label=text("catalog.play_now"),
                    emoji="play",
                    route_prefix=P.CAT_NAV,
                    payload={"play": meta.key},
                )
            )
            players = meta.player_count.describe()
            count_key = "catalog.one_player" if players == "1" else "catalog.players"
            details = [
                f"{icon('user')} {text(count_key, count=players)}",
                f"{icon('time')} {meta.time_estimate}",
            ]
            if meta.supports_bots:
                details.append(f"{icon('bot')} {text('catalog.bots')}")
            section.add_text(
                TextDisplay(
                    f"{self.emoji.get_game_emoji(meta.key)} **{meta.name}**\n"
                    f"{meta.summary}\n-# {' · '.join(details)}"
                )
            )
            container.add_section(section)

        style.add_pager(
            container,
            self.text,
            page=page,
            pages=pages,
            prefix=P.CAT_NAV,
            payload={"from_about": True} if from_about else None,
        )
        if from_about:
            add_back(container, self.text)
        return LayoutView().add_container(container)

    async def show(self, interaction: discord.Interaction, page: int = 0) -> None:
        compiled = self.compiler.compile(
            self.build(page), resource_id=interaction.user.id, prefix=P.CAT_NAV
        )
        await interaction.response.send_message(view=compiled, ephemeral=True)

    async def navigate(
        self, interaction: discord.Interaction, page: int, *, from_about: bool = False
    ) -> None:
        compiled = self.compiler.compile(
            self.build(page, from_about=from_about),
            resource_id=interaction.user.id,
            prefix=P.CAT_NAV,
        )
        await edit_pager_message(interaction, view=compiled)

    async def open_jump_modal(
        self,
        interaction: discord.Interaction,
        *,
        pages: int,
        page: int = 0,
        from_about: bool = False,
    ) -> None:
        async def on_submit(
            modal_interaction: discord.Interaction, new_page: int
        ) -> None:
            await self.navigate(modal_interaction, new_page, from_about=from_about)

        await open_page_jump(
            interaction, self.compiler, self.text, page, pages, on_submit
        )
