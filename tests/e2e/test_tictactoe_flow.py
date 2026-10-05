"""End-to-end tic-tac-toe through real bot wiring and a fake Discord."""

from __future__ import annotations

from typing import Any

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import click_tile
from tests.harness.render import buttons, find_board, text

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_WIN_MOVES = (
    (0, 0),  # alice
    (1, 0),  # bob
    (1, 1),  # alice
    (2, 0),  # bob
    (2, 2),  # alice wins on the diagonal
)


def _find_source(messages: list[dict[str, Any]], source: str) -> dict[str, Any]:
    for message in reversed(messages):
        if any(b.source == source for b in buttons(message)):
            return message
    raise AssertionError(f"no message with source={source!r}")


async def _start_tictactoe(harness: BotHarness) -> dict:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = _find_source(harness.discord.messages_in(harness.games_channel_id), "join")
    await harness.bob.click(lobby, source="join")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await harness.alice.click(lobby, source="ready")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await harness.bob.click(lobby, source="ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="game thread was not created after both players readied",
    )
    return lobby


def _board_in_thread(harness: BotHarness, thread_id: int) -> dict:
    return find_board(harness, thread_id, source_prefix="tile_", count=9)


async def test_tictactoe_full_flow_replay_and_stats(harness: BotHarness) -> None:
    await _start_tictactoe(harness)
    thread = harness.thread_for(
        harness.games_channel_id, name_contains=harness.game_name("tictactoe")
    )
    board = _board_in_thread(harness, thread.id)

    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN_MOVES):
        board = await click_tile(actors[i % 2], board, col, row)

    await harness.wait_for(
        lambda: (
            "won" in text(harness.discord.get_message(int(board["id"])) or {}).lower()
        ),
        message="final board never showed a winner",
    )
    board = harness.discord.get_message(int(board["id"]))
    assert board is not None
    blob = text(board)
    assert harness.alice.mention in blob or harness.alice.name in blob
    assert "won" in blob.lower()

    match = await harness.db.fetchrow(
        "SELECT id, code, status, outcome FROM matches WHERE game_key = 'tictactoe'"
    )
    assert match is not None, "no matches row"
    assert match["status"] == "completed"
    assert await harness.db.fetchval("SELECT count(*) FROM matches") == 1

    players = {
        row["user_id"]: row
        for row in await harness.db.fetch(
            "SELECT user_id, result FROM match_players WHERE match_id = $1",
            match["id"],
        )
    }
    assert players[harness.alice.id]["result"] == "win"
    assert players[harness.bob.id]["result"] == "loss"

    stats = {
        row["user_id"]: row
        for row in await harness.db.fetch(
            "SELECT user_id, wins, losses, draws, played FROM user_game_stats "
            "WHERE game_key = 'tictactoe'"
        )
    }
    assert stats[harness.alice.id]["wins"] == 1
    assert stats[harness.alice.id]["played"] == 1
    assert stats[harness.bob.id]["losses"] == 1
    assert stats[harness.bob.id]["played"] == 1

    rematch = _find_source(
        harness.discord.messages_in(harness.games_channel_id), "vote"
    )
    rematch_btn = next(b for b in buttons(rematch) if b.source == "vote")
    assert not rematch_btn.disabled

    result = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=match["code"],
        channel=harness.games_channel_id,
    )
    replay_payloads = [result.message, *result.followups, *harness.alice.ephemerals()]
    replay_payloads = [p for p in replay_payloads if p]
    replay_text = "\n".join(text(p) for p in replay_payloads)
    assert match["code"] in replay_text
    assert harness.shows(replay_text, "replay.action_label", current=1), replay_text
    assert any(
        b.source in {"next", "last"} and not b.disabled
        for p in replay_payloads
        for b in buttons(p)
    ), replay_text
