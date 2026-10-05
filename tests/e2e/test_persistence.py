"""Database behavior through the real bot: migrations, stats, replay, abandon."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.render import buttons, text, tile_button
from tests.harness.users import FakeUser

pytestmark = pytest.mark.e2e

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "migrations"

_WIN_MOVES = (
    (0, 0),  # creator
    (1, 0),  # joiner
    (1, 1),  # creator
    (2, 0),  # joiner
    (2, 2),  # creator wins on the diagonal
)
_DRAW_MOVES = (
    (0, 0),
    (1, 0),
    (2, 0),
    (1, 1),
    (0, 1),
    (2, 2),
    (2, 1),
    (0, 2),
    (1, 2),
)

_DIRTY_GUILD_ID = 9_001
_DIRTY_DUP_THREAD_ID = 2_000
_UNKNOWN_CODE = "ABCDEF"

_EXPECTED_MIGRATIONS = sorted(
    path.stem for path in MIGRATIONS_DIR.glob("*.sql") if path.name != "reset.sql"
)


def _find_board(harness: BotHarness, thread_id: int) -> dict[str, Any] | None:
    for message in reversed(harness.discord.messages_in(thread_id)):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            return message
    return None


def _board_in_thread(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    board = _find_board(harness, thread_id)
    if board is None:
        raise AssertionError(f"no 3x3 board in thread {thread_id}")
    return board


async def _wait_board(harness: BotHarness, thread_id: int) -> dict[str, Any]:
    await harness.wait_for(
        lambda: _find_board(harness, thread_id) is not None,
        message=f"no 3x3 board appeared in thread {thread_id}",
    )
    return _board_in_thread(harness, thread_id)


async def _click_tile(
    harness: BotHarness, user: FakeUser, board: dict[str, Any], col: int, row: int
) -> dict[str, Any]:
    current = harness.discord.get_message(int(board["id"])) or board
    tile = tile_button(current, col, row)
    await user.click(current, custom_id=tile.custom_id)
    updated = harness.discord.get_message(int(board["id"]))
    assert updated is not None, f"board {board['id']} disappeared after click"
    return updated


async def _play_sequence(
    harness: BotHarness,
    thread_id: int,
    first: FakeUser,
    second: FakeUser,
    moves: tuple[tuple[int, int], ...],
) -> dict[str, Any]:
    board = await _wait_board(harness, thread_id)
    actors = (first, second)
    for i, (col, row) in enumerate(moves):
        board = await _click_tile(harness, actors[i % 2], board, col, row)
    return board


async def _start_tictactoe(
    harness: BotHarness, creator: FakeUser, joiner: FakeUser
) -> Any:
    return await start_match(harness, "tictactoe", creator=creator, joiners=[joiner])


def _interaction_text(user: FakeUser, result) -> str:
    payloads = [p for p in (result.message, *result.followups, *user.ephemerals()) if p]
    return "\n".join(text(p) for p in payloads)


async def _tile_sources(harness: BotHarness, match_id: int) -> list[str]:
    rows = await harness.moves(match_id)
    return [
        str(row["source"]) for row in rows if str(row["source"]).startswith("tile_")
    ]


async def _stats_map(harness: BotHarness) -> dict[int, asyncpg.Record]:
    rows = await harness.db.fetch(
        "SELECT user_id, wins, losses, draws, played FROM user_game_stats "
        "WHERE game_key = 'tictactoe'"
    )
    return {int(row["user_id"]): row for row in rows}


async def _apply_through_0005(database_url: str, _config_dir, _plugins_dir) -> None:
    """Mimic Migrator bookkeeping through 0005 so boot only applies 0006."""
    conn = await asyncpg.connect(database_url)
    try:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name == "reset.sql":
                continue
            version = path.stem
            if version >= "0006":
                continue
            sql = path.read_text(encoding="utf-8")
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute(
                    "INSERT INTO schema_migrations(version) VALUES($1)",
                    version,
                )

        await conn.execute(
            "INSERT INTO guilds(guild_id) VALUES($1)",
            _DIRTY_GUILD_ID,
        )
        await conn.execute(
            """
            INSERT INTO matches (
                code, game_key, guild_id, thread_id, seed, settings, status, outcome,
                started_at
            )
            VALUES
              ('ERRO01', 'tictactoe', $1, 1001, 1, '{}'::jsonb, 'errored', '{}'::jsonb, now()),
              ('CANC01', 'tictactoe', $1, 1002, 2, '{}'::jsonb, 'cancelled', '{}'::jsonb, now()),
              ('DONE01', 'tictactoe', $1, 1003, 3, '{}'::jsonb, 'completed', '{}'::jsonb, now()),
              (
                'DROP01', 'tictactoe', $1, $2, 4, '{}'::jsonb, 'live', '{}'::jsonb,
                now() - interval '2 hours'
              ),
              (
                'KEEP01', 'tictactoe', $1, $2, 5, '{}'::jsonb, 'live', '{}'::jsonb,
                now() - interval '1 hour'
              ),
              ('NULL01', 'tictactoe', $1, NULL, 6, '{}'::jsonb, 'live', '{}'::jsonb, now())
            """,
            _DIRTY_GUILD_ID,
            _DIRTY_DUP_THREAD_ID,
        )
    finally:
        await conn.close()


async def test_fresh_database_applies_every_migration_once(harness: BotHarness) -> None:
    rows = await harness.db.fetch(
        "SELECT version, applied_at FROM schema_migrations ORDER BY version"
    )
    versions = [row["version"] for row in rows]
    assert versions == _EXPECTED_MIGRATIONS
    applied_at = [row["applied_at"] for row in rows]
    assert applied_at == sorted(applied_at), "migrations were not applied in order"

    assert (
        await harness.db.fetchval("SELECT to_regclass('public.active_games')") is None
    )
    assert (
        await harness.db.fetchval(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'matches'
              AND column_name = 'game_build'
            """
        )
        == 1
    )
    assert (
        await harness.db.fetchval(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'moves'
              AND column_name = 'kind'
            """
        )
        == 1
    )
    assert (
        await harness.db.fetchval(
            """
            SELECT 1 FROM pg_constraint
            WHERE conname = 'matches_status_check' AND conrelid = 'matches'::regclass
            """
        )
        == 1
    )

    snapshot = [(row["version"], row["applied_at"]) for row in rows]
    await harness.restart()
    after = await harness.db.fetch(
        "SELECT version, applied_at FROM schema_migrations ORDER BY version"
    )
    assert [(row["version"], row["applied_at"]) for row in after] == snapshot


async def test_migration_0006_cleans_dirty_pre_0006_data(boot) -> None:
    harness = await boot(before_boot=_apply_through_0005)

    applied = [
        row["version"]
        for row in await harness.db.fetch(
            "SELECT version FROM schema_migrations ORDER BY version"
        )
    ]
    assert applied == _EXPECTED_MIGRATIONS
    assert "0006_live_integrity" in applied

    by_code = {
        row["code"]: row
        for row in await harness.db.fetch(
            "SELECT code, status, thread_id, started_at, ended_at, outcome FROM matches"
        )
    }
    assert set(by_code) == {"ERRO01", "CANC01", "DONE01", "DROP01", "KEEP01", "NULL01"}
    assert by_code["ERRO01"]["status"] == "abandoned"
    assert by_code["CANC01"]["status"] == "abandoned"
    assert by_code["DONE01"]["status"] == "completed"
    assert by_code["DROP01"]["status"] == "abandoned"
    assert by_code["DROP01"]["ended_at"] is not None
    assert by_code["DROP01"]["thread_id"] == _DIRTY_DUP_THREAD_ID

    live_on_dup = [
        row
        for row in by_code.values()
        if row["status"] == "live" and row["thread_id"] == _DIRTY_DUP_THREAD_ID
    ]
    assert len(live_on_dup) <= 1
    if live_on_dup:
        assert live_on_dup[0]["code"] == "KEEP01"
    else:
        assert by_code["KEEP01"]["status"] == "abandoned"

    await harness.db.execute(
        """
        INSERT INTO matches (code, game_key, guild_id, thread_id, seed, status, settings, outcome)
        VALUES ('NEWLV1', 'tictactoe', $1, 9999, 7, 'live', $2, $3)
        """,
        _DIRTY_GUILD_ID,
        {},
        {},
    )
    with pytest.raises(asyncpg.UniqueViolationError) as unique_exc:
        await harness.db.execute(
            """
            INSERT INTO matches (code, game_key, guild_id, thread_id, seed, status, settings, outcome)
            VALUES ('NEWLV2', 'tictactoe', $1, 9999, 8, 'live', $2, $3)
            """,
            _DIRTY_GUILD_ID,
            {},
            {},
        )
    assert unique_exc.value.constraint_name == "matches_live_thread_uidx"

    with pytest.raises(asyncpg.CheckViolationError) as check_exc:
        await harness.db.execute(
            """
            INSERT INTO matches (code, game_key, guild_id, thread_id, seed, status, settings, outcome)
            VALUES ('BADSTA', 'tictactoe', $1, 1004, 9, 'errored', $2, $3)
            """,
            _DIRTY_GUILD_ID,
            {},
            {},
        )
    assert check_exc.value.constraint_name == "matches_status_check"


async def test_stats_across_wins_and_draw_match_profile(harness: BotHarness) -> None:
    alice, bob = harness.alice, harness.bob

    thread = await _start_tictactoe(harness, alice, bob)
    board = await _play_sequence(harness, thread.id, alice, bob, _WIN_MOVES)
    await harness.wait_for(
        lambda: (
            "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="first match never showed a winner",
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "completed"

    thread = await _start_tictactoe(harness, alice, bob)
    board = await _play_sequence(harness, thread.id, alice, bob, _WIN_MOVES)
    await harness.wait_for(
        lambda: (
            "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="second match never showed a winner",
    )

    thread = await _start_tictactoe(harness, alice, bob)
    board = await _play_sequence(harness, thread.id, alice, bob, _DRAW_MOVES)
    await harness.wait_for(
        lambda: (
            "draw" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="third match never showed a draw",
    )
    draw_row = await harness.match_row(thread_id=thread.id)
    assert draw_row is not None and draw_row["status"] == "completed"

    statuses = [
        r["status"]
        for r in await harness.db.fetch(
            "SELECT status FROM matches WHERE game_key = 'tictactoe' ORDER BY id"
        )
    ]
    assert statuses == ["completed", "completed", "completed"]

    stats = await _stats_map(harness)
    assert stats[alice.id]["wins"] == 2
    assert stats[alice.id]["losses"] == 0
    assert stats[alice.id]["draws"] == 1
    assert stats[alice.id]["played"] == 3
    assert stats[bob.id]["wins"] == 0
    assert stats[bob.id]["losses"] == 2
    assert stats[bob.id]["draws"] == 1
    assert stats[bob.id]["played"] == 3

    alice_profile = await alice.slash(
        "strife",
        subcommand="profile",
        game="tictactoe",
        channel=harness.games_channel_id,
    )
    alice_blob = _interaction_text(alice, alice_profile)
    assert harness.shows(alice_blob, "profile.stats_title")
    assert harness.shows(alice_blob, "profile.stats", wins=2, losses=0, draws=1)
    assert harness.shows(alice_blob, "profile.stats_sub", played=3, rate=67)

    bob_profile = await bob.slash(
        "strife",
        subcommand="profile",
        game="tictactoe",
        channel=harness.games_channel_id,
    )
    bob_blob = _interaction_text(bob, bob_profile)
    assert harness.shows(bob_blob, "profile.stats", wins=0, losses=2, draws=1)
    assert harness.shows(bob_blob, "profile.stats_sub", played=3, rate=0)


async def test_concurrent_finishes_do_not_deadlock(harness: BotHarness) -> None:
    alice, bob, carol, dave = harness.alice, harness.bob, harness.carol, harness.dave
    thread_a = await _start_tictactoe(harness, alice, bob)

    blocked = await alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    blocked_blob = _interaction_text(alice, blocked)
    assert harness.shows(blocked_blob, "errors.already_in_session"), blocked_blob

    thread_b = await _start_tictactoe(harness, carol, dave)

    board_a = await _play_sequence(harness, thread_a.id, alice, bob, _WIN_MOVES[:-1])
    board_b = await _play_sequence(harness, thread_b.id, carol, dave, _WIN_MOVES[:-1])

    col, row = _WIN_MOVES[-1]
    await asyncio.gather(
        _click_tile(harness, alice, board_a, col, row),
        _click_tile(harness, carol, board_b, col, row),
    )

    async def _both_completed() -> bool:
        a = await harness.match_row(thread_id=thread_a.id)
        b = await harness.match_row(thread_id=thread_b.id)
        return (
            a is not None
            and b is not None
            and a["status"] == "completed"
            and b["status"] == "completed"
        )

    await harness.wait_for(
        _both_completed, timeout=12.0, message="concurrent finishes stalled"
    )

    row_a = await harness.match_row(thread_id=thread_a.id)
    row_b = await harness.match_row(thread_id=thread_b.id)
    assert row_a is not None and row_b is not None
    assert row_a["id"] != row_b["id"]

    results = {
        (int(r["match_id"]), int(r["user_id"])): r["result"]
        for r in await harness.db.fetch(
            "SELECT match_id, user_id, result FROM match_players "
            "WHERE match_id = ANY($1::bigint[])",
            [row_a["id"], row_b["id"]],
        )
    }
    assert results[(row_a["id"], alice.id)] == "win"
    assert results[(row_a["id"], bob.id)] == "loss"
    assert results[(row_b["id"], carol.id)] == "win"
    assert results[(row_b["id"], dave.id)] == "loss"

    stats = await _stats_map(harness)
    assert stats[alice.id]["wins"] == 1 and stats[alice.id]["played"] == 1
    assert stats[bob.id]["losses"] == 1 and stats[bob.id]["played"] == 1
    assert stats[carol.id]["wins"] == 1 and stats[carol.id]["played"] == 1
    assert stats[dave.id]["losses"] == 1 and stats[dave.id]["played"] == 1


async def test_moves_persist_while_match_is_live(harness: BotHarness) -> None:
    thread = await _start_tictactoe(harness, harness.alice, harness.bob)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live"
    match_id = int(row["id"])

    board = await _wait_board(harness, thread.id)
    expected: list[str] = []
    actors = (harness.alice, harness.bob)
    for i, (col, row_xy) in enumerate(_WIN_MOVES[:3]):
        board = await _click_tile(harness, actors[i % 2], board, col, row_xy)
        expected.append(f"tile_{col}{row_xy}")

        async def _caught_up() -> bool:
            sources = await _tile_sources(harness, match_id)
            return sources == expected

        await harness.wait_for(
            _caught_up,
            message=f"moves table did not catch up after {expected[-1]}",
        )
        live = await harness.match_row(match_id=match_id)
        assert live is not None and live["status"] == "live"

    moves = await harness.moves(match_id)
    turn_indexes = [int(m["turn_index"]) for m in moves]
    assert turn_indexes == sorted(turn_indexes)
    assert len(turn_indexes) == len(set(turn_indexes))
    tile_rows = [m for m in moves if str(m["source"]).startswith("tile_")]
    assert [m["source"] for m in tile_rows] == expected
    seats = await harness.player_seats(match_id)
    expected_seats = [seats[actors[i % 2].id] for i in range(len(expected))]
    assert [int(m["actor_seat"]) for m in tile_rows] == expected_seats


async def test_replay_code_resolves_and_unknown_is_friendly(
    harness: BotHarness,
) -> None:
    thread = await _start_tictactoe(harness, harness.alice, harness.bob)
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None
    live_code = live["code"]

    still_live = await harness.alice.slash(
        "strife", subcommand="replay", match=live_code, channel=harness.games_channel_id
    )
    live_blob = _interaction_text(harness.alice, still_live)
    assert harness.shows(live_blob, "common.replay_still_live"), live_blob

    board = await _play_sequence(
        harness, thread.id, harness.alice, harness.bob, _WIN_MOVES
    )
    await harness.wait_for(
        lambda: (
            "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="match never finished for replay",
    )
    finished = await harness.match_row(thread_id=thread.id)
    assert finished is not None and finished["status"] == "completed"
    code = finished["code"]
    assert code == live_code

    result = await harness.alice.slash(
        "strife", subcommand="replay", match=code, channel=harness.games_channel_id
    )
    blob = _interaction_text(harness.alice, result)
    assert code in blob, blob
    assert harness.shows(blob, "replay.action_label"), blob
    assert any(
        harness.shows(text(p), "replay.action_label", current=1)
        for p in (result.message, *result.followups, *harness.alice.ephemerals())
        if p
    ), blob

    missing = await harness.bob.slash(
        "strife",
        subcommand="replay",
        match=_UNKNOWN_CODE,
        channel=harness.games_channel_id,
    )
    missing_blob = _interaction_text(harness.bob, missing)
    assert harness.shows(missing_blob, "common.match_not_found"), missing_blob
    assert harness.shows(missing_blob, "common_help.match_not_found"), missing_blob


async def test_abandoned_thread_delete_does_not_count_stats(
    harness: BotHarness,
) -> None:
    thread = await _start_tictactoe(harness, harness.alice, harness.bob)
    board = await _wait_board(harness, thread.id)
    await _click_tile(harness, harness.alice, board, 0, 0)

    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"
    match_id = int(live["id"])

    harness.discord.user_delete_channel(thread.id)
    await harness.settle()

    async def _left_live() -> bool:
        row = await harness.match_row(match_id=match_id)
        return row is not None and row["status"] != "live"

    await harness.wait_for(
        _left_live,
        timeout=8.0,
        message="deleted-thread match stayed live",
    )

    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert row["status"] == "abandoned"

    players = await harness.db.fetch(
        "SELECT user_id, result FROM match_players WHERE match_id = $1",
        match_id,
    )
    assert {int(p["user_id"]) for p in players} == {harness.alice.id, harness.bob.id}
    assert all(p["result"] not in {"win", "loss", "draw"} for p in players)

    stats = await _stats_map(harness)
    assert harness.alice.id not in stats
    assert harness.bob.id not in stats

    profile = await harness.alice.slash(
        "strife",
        subcommand="profile",
        game="tictactoe",
        channel=harness.games_channel_id,
    )
    blob = _interaction_text(harness.alice, profile)
    assert harness.shows(blob, "profile.stats", wins=0, losses=0, draws=0), blob
    assert harness.shows(blob, "profile.stats_sub", played=0), blob
    assert harness.shows(blob, "profile.result_abandoned"), blob
