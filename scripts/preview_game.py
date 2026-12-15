#!/usr/bin/env python3
"""Run real game code up to a chosen board update, without starting StrifeBot."""

from __future__ import annotations

import argparse
import asyncio
import copy
import os
import random
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import discord

from scripts.preview_discord import CompiledFrame, publish
from scripts.run_game import _load_emoji, _parse_scripted
from strife.engine.players import Player
from strife.engine.registry import GameRegistry
from strife.engine.testing import MockContext, ScriptExhausted
from strife.presentation.compiler import Compiler, LayoutError
from strife.presentation.components import LayoutView, move_sources, query_sources
from strife.presentation.emoji import EmojiResolver
from strife.presentation.emoji_context import bind_emoji, reset_emoji
from strife.presentation.mentions import install_discord_mentions
from strife.routing.cache import InMemoryPayloadCache
from strife.routing.custom_id import CustomIdEncoder
from strife.session.types import guard_bot_move


@dataclass
class Frame:
    number: int
    label: str
    view: LayoutView


class PreviewComplete(Exception):
    """Stop before the game consumes an input for the last requested board."""


class PreviewContext(MockContext):
    def __init__(self, game, emoji: EmojiResolver, args: argparse.Namespace):
        super().__init__(game, emoji=emoji, script=_parse_scripted(args.move))
        # MockContext chooses the winning bot in an 'any' window independently.
        self._rng.seed(args.seed)
        self.args = args
        self.frames: list[Frame] = []
        self.number = 0

    async def update(self, view: LayoutView) -> None:
        self.number += 1
        if self.args.frame is None:
            # With just --move, stop at the first update after the script.
            if self._script_index < len(self._script):
                return
        elif self.number < self.args.frame:
            return

        seat = self.args.seat
        label = self._game.replay_label() or "board"
        if self.args.query:
            source = self.args.query
            if source not in query_sources(view):
                raise ValueError(f"Query {source!r} not offered on frame {self.number}")
            self.queries.clear()
            await self._game.handle_query(seat, source, self)
            if not self.queries:
                raise ValueError(f"No {source!r} response for seat {seat}")
            view = self.queries[-1]
            label = f"{label}, seat {seat} query {source}"
        elif seat is not None:
            private = next((v for s, v in reversed(self.private) if s == seat), None)
            if private is None:
                raise ValueError(
                    f"No DM for seat {seat} by frame {self.number}; try --query peek"
                )
            view = private
            label = f"{label}, seat {seat} latest DM"

        self.frames.append(Frame(self.number, label, copy.deepcopy(view)))
        if len(self.frames) == self.args.count:
            raise PreviewComplete


async def simulate(args: argparse.Namespace, emoji: EmojiResolver) -> list[Frame]:
    registry = GameRegistry()
    registry.discover()
    game_cls = registry.get(args.game)
    meta = game_cls.metadata
    n = meta.player_count.min_players if args.players is None else args.players
    if n < 1 or not meta.player_count.is_valid(n):
        raise ValueError(f"{args.game} requires {meta.player_count.describe()} players")
    if args.seat is not None and not 0 <= args.seat < n:
        raise ValueError(f"Seat must be between 0 and {n - 1}")
    difficulty = None
    if args.bots:
        choices = [bot.difficulty for bot in meta.bots]
        if not choices:
            raise ValueError(f"{args.game} has no bots; use --move")
        difficulty = args.difficulty or choices[0]
        if difficulty not in choices:
            raise ValueError(f"Choose a difficulty from {choices}")
    players = [
        Player(
            i, None if args.bots else 1000 + i, f"Player {i + 1}", args.bots, difficulty
        )
        for i in range(n)
    ]
    settings = {opt.key: opt.default for opt in meta.settings}
    game = game_cls(players, settings, random.Random(args.seed))
    game.bot_rng.seed(args.seed)
    guard_bot_move(game)
    ctx = PreviewContext(game, emoji, args)
    token = bind_emoji(emoji)
    try:
        async with asyncio.timeout(60):
            outcome = await game.play(ctx)
            final = await game.final_view(ctx, outcome)
            if final is not None:
                await ctx.update(final)
    except PreviewComplete:
        pass
    except ScriptExhausted as exc:
        if not ctx.frames:
            raise ValueError(f"{exc}; supply --move or --bots to advance") from exc
        print(f"Stopped: {exc}")
    finally:
        reset_emoji(token)
    if not ctx.frames:
        raise ValueError(f"No matching frame; game ended after {ctx.number} updates")
    return ctx.frames


async def render(args: argparse.Namespace, emoji: EmojiResolver) -> list[CompiledFrame]:
    frames = await simulate(args, emoji)
    # A preview control should look live, but must never route to a real match.
    encoder = CustomIdEncoder(
        InMemoryPayloadCache(), signing_key=secrets.token_bytes(32)
    )
    compiler = Compiler(emoji, encoder)
    rendered = []
    for frame in frames:
        view = frame.view
        compiled = compiler.compile(view, resource_id=frame.number, prefix="preview:")
        print(
            f"Frame {frame.number}: {frame.label} | files: {[f.filename for f in view.files]}"
        )
        print(
            f"  controls: {sorted(move_sources(view))} | queries: {sorted(query_sources(view))}"
        )
        rendered.append(CompiledFrame(frame.number, compiled, view.files))
    return rendered


async def run(args: argparse.Namespace) -> None:
    emoji = _load_emoji().bind_game(args.game)
    if args.publish:
        await publish(
            emoji, lambda: render(args, emoji), capture=args.capture, delay=args.delay
        )
    else:
        await render(args, emoji)
        print("Local only. No Discord messages sent.")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game", help="Registered game key")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--players", type=int, help="Default: game's minimum")
    parser.add_argument(
        "--move", action="append", default=[], help="Repeatable seat:source:args_json"
    )
    parser.add_argument(
        "--bots", action="store_true", help="Let bots play unscripted inputs"
    )
    parser.add_argument(
        "--difficulty", help="Default: first bot difficulty offered by the game"
    )
    parser.add_argument(
        "--frame",
        type=int,
        help="First board update (1-based; default: after scripted moves)",
    )
    parser.add_argument(
        "--count", type=int, default=1, help="Up to 30 consecutive frames"
    )
    parser.add_argument(
        "--seat", type=int, help="Show latest DM for this zero-based seat instead"
    )
    parser.add_argument(
        "--query", help="With --seat: show a query response instead of a DM"
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Send/edit the configured preview message",
    )
    parser.add_argument(
        "--allow-private",
        action="store_true",
        help="Allow posting a simulated private view in the channel",
    )
    parser.add_argument(
        "--capture",
        action="store_true",
        help="Capture the configured Discord region after each publish",
    )
    parser.add_argument(
        "--delay", type=float, default=1.5, help="Seconds to wait before each capture"
    )
    args = parser.parse_args(argv)
    if args.frame is not None and not 1 <= args.frame <= 1000:
        parser.error("--frame must be between 1 and 1000")
    if not 1 <= args.count <= 30 or not 0 <= args.delay <= 60:
        parser.error("--count must be 1–30 and --delay must be 0–60")
    if args.query and args.seat is None:
        parser.error("--query requires --seat")
    if args.publish and args.seat is not None and not args.allow_private:
        parser.error(
            "Private views become channel messages. Use --allow-private to confirm."
        )
    if args.capture and not args.publish:
        parser.error("--capture requires --publish")
    if args.difficulty and not args.bots:
        parser.error("--difficulty requires --bots")
    return args


if __name__ == "__main__":
    os.chdir(ROOT)
    args = parse_args()
    if args.bots:
        install_discord_mentions()
    try:
        asyncio.run(run(args))
    except (
        ValueError,
        KeyError,
        OSError,
        RuntimeError,
        LayoutError,
        discord.DiscordException,
    ) as exc:
        sys.exit(f"Preview failed: {exc or type(exc).__name__}")
