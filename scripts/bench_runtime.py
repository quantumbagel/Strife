"""python -m scripts.bench_runtime [--postgres] [--repeat 5]. No Discord connection."""

from __future__ import annotations

import argparse
import asyncio
import gc
import random
import tracemalloc
from pathlib import Path
from statistics import median
from time import perf_counter, process_time
from types import SimpleNamespace

from strife.config.emoji import load_emoji_config
from strife.engine.players import Player
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext
from strife.games.chess import game as chess_game
from strife.presentation.compiler import Compiler
from strife.presentation.emoji import EmojiResolver
from strife.presentation.message import ViewSurface, to_discord_files
from strife.routing.cache import InMemoryPayloadCache
from strife.routing.custom_id import CustomIdEncoder

ROOT = Path.cwd()
# Anderssen–Kieseritzky, London 1851. Includes checks, captures and mate.
MOVES = """e4 e5 f4 exf4 Bc4 Qh4+ Kf1 b5 Bxb5 Nf6 Nf3 Qh6 d3 Nh5 Nh4 Qg5
           Nf5 c6 g4 Nf6 Rg1 cxb5 h4 Qg6 h5 Qg5 Qf3 Ng8 Bxf4 Qf6 Nc3 Bc5
           Nd5 Qxb2 Bd6 Bxg1 e5 Qxa1+ Ke2 Na6 Nxg7+ Kd8 Qf6+ Nxf6 Be7#""".split()  # noqa: SIM905
EMOJI = EmojiResolver(load_emoji_config(ROOT / "config/emoji.yaml")).bind_game("chess")


def game():
    return chess_game.Chess(
        [Player(i, i + 1, name) for i, name in enumerate(("White", "Black"))],
        {},
        random.Random(1),
    )


def encoder():
    return CustomIdEncoder(InMemoryPayloadCache(), signing_key=b"benchmark")


def report(label, samples):
    print(f"{label}: median {median(samples) * 1000:.3f} ms")


def routes(repeat):
    ids = encoder()
    payload = {"value": "x" * 96}

    def churn(n):
        for i in range(n):
            cid = ids.encode("g:", i, "choose", payload)
            route = ids.decode(cid)
            assert route.payload == payload

    churn(4096)
    samples = []
    for _ in range(repeat):
        start = perf_counter()
        churn(1000)
        samples.append(perf_counter() - start)
    report("1,000 oversized signed controls at capacity", samples)


async def replay(log, repeat):
    async def rebuild():
        render = getattr(chess_game, "_board_png", None)
        if render:
            render.cache_clear()
        return await run_replay(game(), log, emoji=EMOJI, started_at=None)

    wall, cpu, first, browse = [], [], [], []
    for _ in range(repeat):
        t, c = perf_counter(), process_time()
        frames = await rebuild()
        wall.append(perf_counter() - t)
        cpu.append(process_time() - c)
        for i, frame in enumerate(frames):
            files = await asyncio.to_thread(to_discord_files, frame.view.files)
            assert files[0].fp.read(8) == b"\x89PNG\r\n\x1a\n"
            files[0].close()
            if i == 0:
                first.append(perf_counter() - t)
        browse.append(perf_counter() - t)
    report("Chess replay build", wall)
    report("Chess replay build CPU", cpu)
    report("Build + first attachment", first)
    report("Build + every attachment", browse)
    del frames
    gc.collect()
    tracemalloc.start()
    frames = await rebuild()
    gc.collect()
    retained, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print(f"{len(frames)} frames: traced retained {retained:,} B, peak {peak:,} B")


async def uploads():
    uploaded = []

    async def edit(**kwargs):
        uploaded.extend(f.fp.getbuffer().nbytes for f in kwargs.get("attachments", []))
        return message

    message = SimpleNamespace(id=1, edit=edit)
    surface = ViewSurface(Compiler(EMOJI, encoder()), prefix="g:", resource_id=1)
    surface.bind(message)
    board = game()
    ctx = MockContext(board, emoji=EMOJI, script=[])
    for lead in ("To move", "Illegal move", "Try again"):
        await surface.update(board.render(ctx, lead=lead))
    board.board.push_san("e4")
    await surface.update(board.render(ctx, lead="To move"))
    print(
        f"4 board edits (2 status only): {len(uploaded)} uploads, {sum(uploaded):,} B file bodies"
    )


async def chat(repeat):
    from strife.bot import StrifeBot

    # Only the inherited command processor; no HTTP, event dispatch or cog time.
    bot = StrifeBot(None)
    bot._connection.user = SimpleNamespace(id=1)
    message = SimpleNamespace(
        content="good game",
        author=SimpleNamespace(id=2, bot=False),
        _state=bot._connection,
    )
    samples = []
    for _ in range(repeat):
        t = perf_counter()
        for _ in range(10000):
            await bot.on_message(message)
        samples.append(perf_counter() - t)
    report("10,000 ordinary chat command checks", samples)


async def discord_views(count=1000):
    import discord

    from strife.games.tictactoe.game import TicTacToe

    client = discord.Client(intents=discord.Intents.none(), max_messages=None)
    channel = client.get_partial_messageable(1)
    compiler = Compiler(EMOJI.bind_game("tictactoe"), encoder())
    board = TicTacToe(game().players, {}, random.Random(1))
    view = board.render(MockContext(board, emoji=compiler.emoji))

    # Exercise discord.py's actual send/registration path, replacing only HTTP.
    async def send(channel_id, *, params):
        return {
            "id": str(mid),
            "channel_id": str(channel_id),
            "type": 0,
            "author": {
                "id": "1",
                "username": "bot",
                "discriminator": "0",
                "avatar": None,
            },
            "content": "",
            "attachments": [],
            "embeds": [],
            "edited_timestamp": None,
            "pinned": False,
            "mention_everyone": False,
            "tts": False,
            "components": params.payload["components"],
        }

    client.http.send_message = send
    gc.collect()
    tracemalloc.start()
    try:
        for mid in range(1, count + 1):
            await channel.send(
                view=compiler.compile(view, resource_id=mid, prefix="g:")
            )
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0]
        print(
            f"{count} sent boards: {len(client.persistent_views)} persistent views, {retained:,} B traced retained"
        )
    finally:
        tracemalloc.stop()
        await client.close()


async def waiting(repeat, count=2000):
    from time import monotonic

    from strife.config.games import load_games_config
    from strife.lifecycle.service import LifecycleService
    from strife.matchmaking.registries import SessionRegistries
    from strife.session.game_session import GameSession, PendingInput

    registry = SessionRegistries()
    config = SimpleNamespace(games=load_games_config(ROOT / "config/games.yaml"))
    service = LifecycleService(None, registry, None, None, None, config, EMOJI)
    loop = asyncio.get_running_loop()
    for i in range(count):
        board = game()
        session = GameSession(
            thread_id=i,
            guild_id=i,
            game=board,
            players=board.players,
            settings={},
            seed=1,
            surface=None,
            text=None,
            finalizer=None,
            game_key="chess",
        )
        session.pending[0] = PendingInput(
            {0}, {"move"}, loop.create_future(), deadline_at=monotonic() + 90
        )
        registry.active_games[i] = session
    samples = []
    for trial in range(repeat + 1):
        if trial == repeat:
            tracemalloc.start()
        t = perf_counter()
        await service._tick()
        tasks = len(service._session_tasks)
        # One loop turn for scheduled tasks and one for completion callbacks.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not service._session_tasks
        samples.append(perf_counter() - t)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    report(f"{count} waiting matches: {tasks} AFK tasks, peak {peak:,} B", samples[:-1])


async def database(pg, log, repeat):
    from strife.persistence.migrator import Migrator
    from strife.persistence.pool import create_pool
    from strife.persistence.repositories import (
        FinishedMatch,
        GuildRepository,
        LiveMatchStart,
        MatchPlayer,
        MatchRepository,
    )

    url = await pg.create_database()
    try:
        pool = await create_pool(url, min_size=1)
        try:
            await Migrator(pool, ROOT / "migrations").run()
            await GuildRepository(pool).upsert(1)
            repo = MatchRepository(pool)
            players = [
                MatchPlayer(i, i + 1, False, None, name, None, None)
                for i, name in enumerate(("White", "Black"))
            ]
            single, pairs, finish = [], [], []
            for trial in range(repeat + 1):
                args = {
                    "code": None,
                    "game_key": "chess",
                    "guild_id": 1,
                    "thread_id": trial + 1,
                    "seed": 1,
                    "settings": {},
                    "players": players,
                }
                mid, _ = await repo.start_live(LiveMatchStart(**args))
                for i in range(0, len(log), 2):
                    t = perf_counter()
                    if trial % 2:
                        await repo.append_moves(mid, log[i : i + 2])
                    else:
                        for m in log[i : i + 2]:
                            await repo.append_moves(mid, [m])
                    if trial:
                        (pairs if trial % 2 else single).append(perf_counter() - t)
                for p in players:
                    p.result = "loss" if p.seat_index else "win"
                t = perf_counter()
                await repo.finish(
                    FinishedMatch(
                        **args,
                        match_id=mid,
                        moves=log,
                        status="completed",
                        outcome={},
                        total_turns=len(log),
                    )
                )
                if trial:
                    finish.append(perf_counter() - t)
                for p in players:
                    p.result = None
            for label, times in [
                ("2 individual appends", single),
                ("2 rows batched", pairs),
                (f"Finish ({len(log)} rows + stats)", finish),
            ]:
                if times:
                    report(label, times)
            async with pool.acquire() as conn:
                print(
                    "Stored rows, logical bytes:",
                    tuple(
                        await conn.fetchrow(
                            "SELECT count(*), sum(pg_column_size(m)) FROM moves m"
                        )
                    ),
                )
        finally:
            await pool.close()
    finally:
        await pg.drop_database(url)


async def main(args, pg):
    board = game()
    ctx = MockContext(
        board,
        emoji=EMOJI,
        script=[(i % 2, "move", {"move": m}) for i, m in enumerate(MOVES)],
    )
    outcome = await board.play(ctx)
    assert outcome.summary["reason"] == "checkmate"
    log = list(ctx.recorded)
    assert len(log) == 2 * len(MOVES)
    await chat(args.repeat)
    await discord_views()
    await waiting(args.repeat)
    routes(args.repeat)
    await replay(log, args.repeat)
    await uploads()
    if pg:
        await database(pg, log, args.repeat)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument(
        "--postgres", action="store_true", help="use the disposable test DB harness"
    )
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    pg = None
    if args.postgres:
        from tests.harness.postgres import PostgresProvider

        pg = PostgresProvider.start()
    try:
        asyncio.run(main(args, pg))
    finally:
        if pg:
            pg.stop()
