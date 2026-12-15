"""Work-count and parity checks. Wall-clock comparisons live in scripts/bench_runtime.py."""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import chess.svg
import pytest
import resvg_py

from strife.bot import StrifeBot
from strife.config.emoji import load_emoji_config
from strife.config.games import load_games_config
from strife.engine.players import Move, Player
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext
from strife.games.chess.game import BOARD_COLORS, VARIANT_CHOICES, Chess, _board_png
from strife.lifecycle.service import LifecycleService
from strife.matchmaking.registries import SessionRegistries
from strife.persistence.migrator import Migrator
from strife.persistence.pool import create_pool
from strife.persistence.repositories import (
    FinishedMatch,
    GuildRepository,
    LiveMatchStart,
    MatchNotLive,
    MatchRepository,
    MoveConflict,
    MoveRepository,
)
from strife.presentation.compiler import Compiler
from strife.presentation.components import ActionRow, Button, LayoutView, ViewFile
from strife.presentation.emoji import EmojiResolver
from strife.presentation.message import ViewSurface
from strife.routing import cache as routing
from strife.routing.custom_id import CustomIdEncoder
from strife.session.game_session import GameSession, PendingInput

ROOT = Path(__file__).resolve().parents[1]
EMOJI = EmojiResolver(load_emoji_config(ROOT / "config/emoji.yaml")).bind_game("chess")


async def test_chat_skips_contexts_but_preserves_both_mention_forms_and_custom_prefixes():
    bot = StrifeBot(None)
    assert bot.intents.guilds and bot.intents.members
    assert bot.intents.messages and bot.intents.message_content
    assert not bot.intents.typing and not bot.intents.reactions
    bot.process_commands = AsyncMock()
    await bot.on_message(SimpleNamespace(content="good game"))
    bot.process_commands.assert_not_awaited()
    for content in ("<@123> help", "<@!123> help"):
        await bot.on_message(SimpleNamespace(content=content))
    bot.command_prefix = "!"
    await bot.on_message(SimpleNamespace(content="!help"))
    assert bot.process_commands.await_count == 3


async def test_compiled_controls_serialize_without_registering_callback_views():
    ids = CustomIdEncoder(routing.InMemoryPayloadCache(), signing_key=b"test")
    view = LayoutView().add_action_row(
        ActionRow().add_button(Button(source="play", label="Play"))
    )
    compiled = Compiler(EMOJI, ids).compile(view, resource_id=123, prefix="g:")
    assert compiled.is_finished()  # discord.py must not retain it in ViewStore
    button = compiled.to_components()[0]["components"][0]
    assert not button.get("disabled")
    route = ids.decode(button["custom_id"])
    assert (route.prefix, route.resource_id, route.source) == ("g:", 123, "play")


def _game(variant="standard"):
    return Chess(
        [Player(0, 11, "A"), Player(1, 12, "B")], {"variant": variant}, random.Random(1)
    )


def _reference_png(board):
    svg = chess.svg.board(
        board,
        lastmove=board.peek() if board.move_stack else None,
        check=board.king(board.turn) if board.is_check() else None,
        colors=BOARD_COLORS,
    )
    return resvg_py.svg_to_bytes(svg_string=svg, width=450, height=450)


@pytest.mark.parametrize("variant", VARIANT_CHOICES)
def test_board_snapshot_matches_original_png_after_board_changes(variant):
    game = _game(variant)
    board = game.board
    if variant == "crazyhouse":
        for san in ("e4", "d5", "exd5", "Nf6", "P@e4"):
            board.push_san(san)
    else:
        board.push(next(iter(board.legal_moves)))
    expected = _reference_png(board)
    ctx = SimpleNamespace(is_replay=True, emoji=EMOJI)
    file = game.render(ctx, lead="Test").files[0]
    board.pop()
    assert file.data == expected


async def test_replay_renders_only_requested_images_and_keeps_check_highlight():
    game = _game()
    ctx = MockContext(
        game,
        emoji=EMOJI,
        script=[
            (i % 2, "move", {"move": san})
            for i, san in enumerate(("f3", "e5", "g4", "Qh4#"))
        ],
    )
    await game.play(ctx)
    _board_png.cache_clear()
    frames = await run_replay(_game(), ctx.recorded, emoji=EMOJI, started_at=None)
    assert _board_png.cache_info().misses == 0
    assert frames[-1].view.files[0].data == _reference_png(game.board)
    assert frames[-1].view.files[0].data == ctx.updates[-1].files[0].data
    assert _board_png.cache_info().misses == 1
    assert _board_png.cache_info().hits == 1


async def test_attachment_reuse_requires_confirmed_identical_upload_on_same_message():
    surface = ViewSurface(Mock(), prefix="g:", resource_id=1)
    first, second = AsyncMock(), AsyncMock()
    view = LayoutView(files=[ViewFile(b"a", "board.png", "Board")])
    surface.bind(first)
    await surface.update(view)
    await surface.update(view)
    assert "attachments" in first.edit.await_args_list[0].kwargs
    assert "attachments" not in first.edit.await_args_list[1].kwargs
    view.files[0].data = b"b"
    await surface.update(view)
    assert "attachments" in first.edit.await_args.kwargs
    view.files[0].description = "New"
    await surface.update(view)
    assert "attachments" in first.edit.await_args.kwargs
    surface.bind(second)
    await surface.update(view)
    assert "attachments" in second.edit.await_args.kwargs
    second.edit.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await surface.update(view)
    second.edit.side_effect = None
    await surface.update(view)
    assert "attachments" in second.edit.await_args.kwargs


def test_payload_eviction_is_earliest_expiry_then_oldest_and_bounded(monkeypatch):
    now = 10.0
    monkeypatch.setattr(routing, "time", SimpleNamespace(monotonic=lambda: now))
    cache = routing.InMemoryPayloadCache(max_entries=3)
    a = cache.put(b"a", ttl=90, resource_id=1)
    b = cache.put(b"b", ttl=30, resource_id=2)
    c = cache.put(b"c", ttl=30, resource_id=3)
    d = cache.put(b"d", ttl=10, resource_id=1)
    assert cache.get(b) is None and cache.get(c) == b"c"
    cache.invalidate(1)
    assert cache.get(a) is None and cache.get(d) is None
    for i in range(1000):
        cache.put(b"x", resource_id=10 + i)
        cache.invalidate(10 + i)
    assert len(cache._expiry) <= 34
    now = 40
    assert cache.get(c) == b"c"
    now += 0.01
    assert cache.get(c) is None
    assert not cache._store and not cache._by_resource


async def test_afk_skips_only_definitely_idle_sessions(monkeypatch):
    registry = SessionRegistries()
    config = SimpleNamespace(games=load_games_config(ROOT / "config/games.yaml"))
    cfg = config.games.for_game("chess")
    cfg.turn_warning_seconds = 30
    service = LifecycleService(None, registry, None, None, None, config, EMOJI)
    seen = []

    async def check(session):
        seen.append(session.thread_id)

    monkeypatch.setattr(service, "_check_session", check)
    for i in range(6):
        g = _game()
        s = GameSession(
            thread_id=i,
            guild_id=100,
            game=g,
            players=g.players,
            settings={},
            seed=1,
            surface=None,
            text=None,
            finalizer=None,
            game_key="chess",
        )
        registry.active_games[i] = s
        if i != 1:
            s.pending[0] = PendingInput(
                {0},
                None,
                asyncio.get_running_loop().create_future(),
                deadline_at=time.monotonic() + 90,
            )
    sessions = registry.active_games
    sessions[2]._bot_stall_since = time.monotonic()
    sessions[3].pending[1] = PendingInput(
        {1},
        None,
        asyncio.get_running_loop().create_future(),
        deadline_at=time.monotonic() + 5,
    )
    sessions[4].pending[0].deadline_at = None
    async with sessions[5].lock:
        await service._tick()
        await asyncio.gather(*service._session_tasks.values())
    assert sorted(seen) == [1, 2, 3, 4, 5]


async def test_db_retries_conflicts_atomic_batches_and_backfill(pg):
    url = await pg.create_database()
    try:
        pool = await create_pool(url)
        try:
            await Migrator(pool, ROOT / "migrations").run()
            await GuildRepository(pool).upsert(1)
            repo, moves = MatchRepository(pool), MoveRepository(pool)
            start = LiveMatchStart(None, "chess", 1, 2, 3, {}, [])
            mid, code = await repo.start_live(start)
            a = Move(0, "move", {"path": (1, 2)}, turn_index=0)
            b = Move(1, "move", {"path": [3]}, turn_index=1)
            await asyncio.gather(
                repo.append_moves(mid, [a]), repo.append_moves(mid, [a])
            )
            await repo.append_moves(mid, [replace(a, args={"path": [1, 2]})])
            with pytest.raises(MoveConflict):
                await repo.append_moves(mid, [replace(a, source="different")])
            with pytest.raises(MoveConflict):
                await repo.append_moves(mid, [b, replace(a, actor_seat=1)])
            with pytest.raises(MoveConflict):
                await repo.append_moves(mid, [b, replace(b, args={})])
            assert len(await moves.list_for_match(mid)) == 1
            await repo.finish(
                FinishedMatch(
                    code,
                    "chess",
                    1,
                    2,
                    3,
                    {},
                    "completed",
                    {},
                    2,
                    [],
                    [a, b],
                    match_id=mid,
                )
            )
            with pytest.raises(MatchNotLive):
                await repo.append_moves(mid, [replace(b, turn_index=2)])
            assert [m.turn_index for m in await moves.list_for_match(mid)] == [0, 1]
        finally:
            await pool.close()
    finally:
        await pg.drop_database(url)
