"""Preview Strife command screens with synthetic data, not live slash commands."""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import discord

from scripts.preview_discord import CompiledFrame, publish
from strife.changelog import ChangelogCatalog
from strife.commands.about import AboutService
from strife.commands.catalog import CatalogService
from strife.commands.server_settings import ServerSettingsService
from strife.config import AppConfig, load_app_config
from strife.engine.players import GameOutcome, Move, Player, Result
from strife.engine.registry import GameRegistry
from strife.engine.replay import run_replay
from strife.lifecycle.results import build_results_view
from strife.matchmaking.lobby import Lobby, LobbyMember
from strife.matchmaking.lobby_view import build_lobby_view
from strife.matchmaking.registries import SessionRegistries
from strife.matchmaking.settings_view import (
    build_lobby_confirmation,
    build_settings_view,
)
from strife.persistence.repositories import (
    MatchDetail,
    MatchPlayer,
    UserMatchSummary,
    UserStats,
)
from strife.plugins.manager import PluginManager
from strife.presentation.compiler import Compiler, LayoutError
from strife.presentation.components import LayoutView
from strife.presentation.emoji import EmojiResolver
from strife.presentation.forfeit import send_forfeit_prompt
from strife.presentation.user_error import UserErrorPresenter
from strife.presentation.user_success import UserSuccessPresenter
from strife.replay.profile import ProfileService
from strife.replay.view import build_replay_view
from strife.routing.cache import InMemoryPayloadCache
from strife.routing.custom_id import CustomIdEncoder

SCREENS = (
    "about",
    "background",
    "attributions",
    "changes",
    "changes-bot",
    "changes-platform",
    "changes-games",
    "changes-game",
    "catalog",
    "lobby",
    "settings",
    "settings-access",
    "settings-rules",
    "confirm-end",
    "confirm-reset",
    "forfeit",
    "results",
    "profile",
    "profile-empty",
    "replay",
    "server",
    "error",
    "success",
)


class PreviewEncoder(CustomIdEncoder):
    def encode(self, prefix, resource_id, source, payload):
        # Command components can override the compiler prefix with live routes.
        return super().encode("preview:", resource_id, source, payload)


async def replay_view(
    registry: GameRegistry, config: AppConfig, emoji: EmojiResolver, page: int
) -> LayoutView:
    game_cls = registry.get("tictactoe")
    players = [Player(i, None, f"Player {i + 1}", True) for i in range(2)]
    game = game_cls(players, {"first_move": "creator"}, random.Random(1))
    moves = [
        Move(i % 2, f"tile_{tile}", turn_index=i + 1)
        for i, tile in enumerate(("00", "01", "10", "11", "20"))
    ]
    frames = await run_replay(game, moves, emoji=emoji, started_at=None)
    if page > len(frames):
        raise ValueError(f"This sample replay has {len(frames)} frames")
    frame = frames[page - 1]
    match = MatchDetail(
        id=1,
        code="ABC234",
        game_key="tictactoe",
        status="completed",
        outcome={"winner": 0},
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        total_turns=len(moves),
        log_format=1,
        players=[
            MatchPlayer(p.seat, None, True, None, p.display_name, None, None)
            for p in players
        ],
    )
    return build_replay_view(
        match,
        page - 1,
        len(frames),
        owner_id=1,
        frame_view=frame.view,
        turn_label=frame.turn_label,
        text=config.text,
        game_name=game_cls.metadata.name,
        emoji=emoji,
    )


class ScreenPreview:
    def __init__(self, config: AppConfig, emoji: EmojiResolver):
        self.config = config
        self.emoji = emoji
        self.registry = GameRegistry()
        plugins = PluginManager.from_paths(
            config_dir=ROOT / "config", plugins_dir=ROOT / "plugins"
        )
        plugins.load(self.registry)
        self.changes = ChangelogCatalog()
        self.changes.load_host(ROOT / "changelog")
        self.changes.load_plugins(plugins.active_records())
        self.compiler = Compiler(
            emoji,
            PreviewEncoder(InMemoryPayloadCache(), signing_key=secrets.token_bytes(32)),
        )

    async def build(self, name: str, args: argparse.Namespace) -> discord.ui.LayoutView:
        compiler, emoji, text = self.compiler, self.emoji, self.config.text
        page = args.page - 1
        if name in ("about", "background", "attributions") or name.startswith(
            "changes"
        ):
            about = AboutService(
                compiler, emoji, text, self.changes, self.registry, self.config
            )
            tab, _, scope = name.partition("-")
            if scope == "game":
                self.registry.metadata(args.game)
            view = about.build(
                "main" if tab == "about" else tab,
                scope=scope or "hub",
                game_key=args.game if scope == "game" else None,
                page=page,
            )
        elif name == "lobby" or name.startswith(("settings", "confirm-")):
            meta = self.registry.metadata(args.game)
            lobby = Lobby(
                thread_id=1,
                guild_id=1,
                channel_id=1,
                game_key=meta.key,
                creator_id=1,
                private=False,
                members=[LobbyMember(1, "Player 1")],
                settings={opt.key: opt.default for opt in meta.settings},
            )
            if name == "lobby":
                view = build_lobby_view(lobby, meta, emoji, text)
            elif name.startswith("confirm-"):
                view = build_lobby_confirmation(
                    lobby, meta, emoji, text, end=name == "confirm-end", message_id=1
                )
            else:
                tab = name.partition("-")[2] or "general"
                if tab == "rules" and not meta.settings:
                    raise ValueError(f"{meta.key} has no rules tab")
                view = build_settings_view(
                    lobby, meta, emoji, text, tab=tab, readonly=args.readonly
                )
        elif name == "results":
            meta = self.registry.metadata("tictactoe")
            view = build_results_view(
                game_name=meta.name,
                game_key=meta.key,
                outcome=GameOutcome(
                    {0: Result.WIN, 1: Result.LOSS}, {"winner": 0}, "Player 1 won", {}
                ),
                players=[
                    Player(0, 1, "Player 1"),
                    Player(1, None, "Player 2", True, "easy"),
                ],
                thread_id=1,
                match_id=1,
                match_code="ABC234",
                text=text,
                emoji=emoji,
                rematch_expires_at=int(datetime.now(UTC).timestamp()) + 120,
            )
        elif name == "replay":
            compiler = compiler.for_game("tictactoe")
            view = await replay_view(
                self.registry, self.config, compiler.emoji, args.page
            )
        else:
            return await self.command_response(name, page)
        return compiler.compile(view, resource_id=1, prefix="preview:")

    async def command_response(self, name: str, page: int) -> discord.ui.LayoutView:
        # Intercept the actual service response; never dispatch against a running bot.
        compiler, emoji, text = self.compiler, self.emoji, self.config.text
        interaction = Mock(spec=discord.Interaction, guild_id=1)
        interaction.user = Mock(spec=discord.Member, id=1, display_name="Player 1")
        interaction.response = Mock(spec=discord.InteractionResponse)
        interaction.response.is_done.return_value = False
        response = AsyncMock()
        interaction.response.send_message = response
        interaction.edit_original_response = response
        errors = UserErrorPresenter(compiler, emoji, text, SessionRegistries())
        success = UserSuccessPresenter(compiler, emoji, text)
        if name == "catalog":
            catalog = CatalogService(self.registry, self.config, compiler, emoji, text)
            await catalog.show(interaction, page)
        elif name == "server":
            interaction.user.guild_permissions = discord.Permissions(administrator=True)
            guilds = AsyncMock()
            guilds.get_default_channel.return_value = None
            service = ServerSettingsService(
                guilds, compiler, emoji, text, errors, success
            )
            await service.open(interaction)
        elif name in ("profile", "profile-empty"):
            users, matches = AsyncMock(), AsyncMock()
            history = []
            if name == "profile":
                history.append(
                    UserMatchSummary(
                        id=1,
                        code="ABC234",
                        game_key="tictactoe",
                        status="completed",
                        outcome={},
                        created_at=datetime(2026, 1, 1, tzinfo=UTC),
                        total_turns=5,
                        player_count=2,
                        result="win",
                    )
                )
            users.get_stats.return_value = UserStats(
                wins=len(history), played=len(history)
            )
            matches.count_for_user.return_value = len(history)
            matches.list_for_user.return_value = history
            interaction.response.is_done.return_value = True
            profile = ProfileService(users, matches, compiler, text, self.registry)
            await profile.show(interaction, interaction.user, None, page)
        elif name == "forfeit":
            lobby = Mock(compiler=compiler, emoji=emoji, text=text)
            session = Mock(
                thread_id=1, game_key="tictactoe", _match_code="ABC234", _match_id=1
            )
            session.game.metadata = self.registry.metadata(session.game_key)
            await send_forfeit_prompt(interaction, lobby, session)
        elif name == "error":
            await errors.send(interaction, "errors.not_in_game")
        elif name == "success":
            await success.send(interaction, "match.forfeited")
        else:
            raise ValueError(f"Unknown screen: {name}")
        response.assert_awaited_once()
        return response.await_args.kwargs["view"]


async def run(args: argparse.Namespace) -> None:
    config = load_app_config(ROOT / "config")
    emoji = EmojiResolver(config.emoji)
    preview = ScreenPreview(config, emoji)

    async def render() -> list[CompiledFrame]:
        frames = []
        for index, name in enumerate(args.screens, 1):
            view = await preview.build(name, args)
            controls = []
            for item in view.walk_children():
                if isinstance(item, discord.ui.Button):
                    controls.append(item.label or "Icon button")
                elif isinstance(
                    item,
                    (
                        discord.ui.Select,
                        discord.ui.ChannelSelect,
                        discord.ui.UserSelect,
                    ),
                ):
                    controls.append(item.placeholder or "Select")
            print(f"Frame {index}: {name} | controls: {controls}")
            frames.append(CompiledFrame(index, view, []))
        return frames

    if args.publish:
        await publish(emoji, render, capture=args.capture, delay=args.delay)
    else:
        await render()
        print("Local only. No Discord messages sent.")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "screens", choices=SCREENS, nargs="+", help="Screens to preview in order"
    )
    parser.add_argument(
        "--game",
        default="chess",
        help="Lobby, settings or game changelog (default: chess)",
    )
    parser.add_argument(
        "--page",
        type=int,
        default=1,
        help="Catalog, changelog or sample Tic-Tac-Toe replay page",
    )
    parser.add_argument(
        "--readonly", action="store_true", help="Show settings as a non-creator"
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Post as ordinary channel messages, not ephemeral replies",
    )
    parser.add_argument(
        "--capture",
        action="store_true",
        help="Capture the configured Discord region after each edit",
    )
    parser.add_argument(
        "--delay", type=float, default=1.5, help="Seconds before capture"
    )
    args = parser.parse_args(argv)
    if args.capture and not args.publish:
        parser.error("--capture requires --publish")
    if not 0 <= args.delay <= 60 or args.page < 1 or len(args.screens) > 30:
        parser.error("Use a positive page, 0–60 second delay and at most 30 screens")
    return args


if __name__ == "__main__":
    os.chdir(ROOT)
    try:
        asyncio.run(run(parse_args()))
    except (
        ValueError,
        KeyError,
        OSError,
        RuntimeError,
        LayoutError,
        discord.DiscordException,
    ) as exc:
        sys.exit(f"Screen preview failed: {exc or type(exc).__name__}")
