"""Rows written straight to Postgres.

Only for resume-after-crash fixtures and match-history setup that no Discord
action can produce (see tests/README.md). Everything else goes through users.
"""

from __future__ import annotations

from typing import Any

from tests.harness.bot import BotHarness

# strife/persistence/repositories: match codes use this alphabet.
CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def nth_code(index: int) -> str:
    """A deterministic, valid six-character match code for *index*."""
    n = index
    chars: list[str] = []
    for _ in range(6):
        chars.append(CODE_ALPHABET[n % 32])
        n //= 32
    return "".join(reversed(chars))


async def next_turn_index(harness: BotHarness, match_id: int) -> int:
    moves = await harness.moves(match_id)
    return max((int(m["turn_index"]) for m in moves), default=-1) + 1


async def insert_move(
    harness: BotHarness,
    match_id: int,
    *,
    source: str,
    kind: str,
    actor_seat: int | None,
    arguments: dict[str, Any] | None = None,
    turn_index: int | None = None,
) -> None:
    """Plant a stored log row the next boot will load."""
    idx = (
        turn_index
        if turn_index is not None
        else await next_turn_index(harness, match_id)
    )
    await harness.db.execute(
        """
        INSERT INTO moves (match_id, turn_index, actor_seat, source, arguments, kind)
        VALUES ($1, $2, $3, $4, $5::jsonb, $6)
        """,
        match_id,
        idx,
        actor_seat,
        source,
        arguments or {},
        kind,
    )


async def clone_match(harness: BotHarness, src_id: int, code: str) -> int:
    """Copy a finished match (players and moves) under a new *code*."""
    new_id = await harness.db.fetchval(
        """
        INSERT INTO matches (
            code, game_key, guild_id, thread_id, seed, settings, status, outcome,
            total_turns, created_at, started_at, ended_at, log_format, game_version,
            game_build, board_message_id, header_message_id, lobby_channel_id,
            lobby_message_id, turn_timeout_seconds, turn_timeout_max_strikes,
            turn_timeout_consequence, lobby_private, lobby_creator_id
        )
        SELECT $2, game_key, guild_id, NULL, seed, settings, status, outcome,
            total_turns, created_at, started_at, ended_at, log_format, game_version,
            game_build, NULL, NULL, lobby_channel_id, NULL, turn_timeout_seconds,
            turn_timeout_max_strikes, turn_timeout_consequence, lobby_private,
            lobby_creator_id
        FROM matches WHERE id = $1
        RETURNING id
        """,
        src_id,
        code,
    )
    assert new_id is not None
    await harness.db.execute(
        """
        INSERT INTO match_players (
            match_id, seat_index, user_id, is_bot, bot_difficulty,
            display_name, role_key, result
        )
        SELECT $2, seat_index, user_id, is_bot, bot_difficulty,
            display_name, role_key, result
        FROM match_players WHERE match_id = $1
        """,
        src_id,
        new_id,
    )
    await harness.db.execute(
        """
        INSERT INTO moves (
            match_id, turn_index, actor_seat, source, arguments, kind, created_at
        )
        SELECT $2, turn_index, actor_seat, source, arguments, kind, created_at
        FROM moves WHERE match_id = $1
        """,
        src_id,
        new_id,
    )
    return int(new_id)


__all__ = [
    "CODE_ALPHABET",
    "clone_match",
    "insert_move",
    "next_turn_index",
    "nth_code",
]
