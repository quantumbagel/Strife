"""End-to-end tic-tac-toe through real bot wiring and a fake Discord."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.render import buttons, find_message, text, tile_button

pytestmark = pytest.mark.e2e

_WIN_MOVES = (
    (0, 0),  # alice
    (1, 0),  # bob
    (1, 1),  # alice
    (2, 0),  # bob
    (2, 2),  # alice wins on the diagonal
)


async def _start_tictactoe(harness: BotHarness) -> dict:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    await harness.bob.click(lobby, label="Join")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await harness.alice.click(lobby, label="Ready")
    lobby = harness.discord.get_message(int(lobby["id"]))
    assert lobby is not None
    await harness.bob.click(lobby, label="Ready")
    await harness.wait_for(
        lambda: harness.discord.newest_thread(harness.games_channel_id) is not None,
        message="game thread was not created after both players readied",
    )
    return lobby


def _board_in_thread(harness: BotHarness, thread_id: int) -> dict:
    for message in reversed(harness.discord.messages_in(thread_id)):
        tiles = [b for b in buttons(message) if (b.source or "").startswith("tile_")]
        if len(tiles) == 9:
            return message
    raise AssertionError(f"no 3x3 board in thread {thread_id}")


async def _click_tile(
    harness: BotHarness, user, board: dict, col: int, row: int
) -> dict:
    tile = tile_button(board, col, row)
    await user.click(board, custom_id=tile.custom_id)
    updated = harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


async def test_tictactoe_full_flow_replay_and_stats(harness: BotHarness) -> None:
    await _start_tictactoe(harness)
    thread = harness.thread_for(harness.games_channel_id, name_contains="Tic-Tac-Toe")
    board = _board_in_thread(harness, thread.id)

    actors = (harness.alice, harness.bob)
    for i, (col, row) in enumerate(_WIN_MOVES):
        board = await _click_tile(harness, actors[i % 2], board, col, row)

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

    rematch_messages = harness.discord.messages_in(harness.games_channel_id)
    rematch = None
    for message in reversed(rematch_messages):
        if any((b.label or "").startswith("Rematch") for b in buttons(message)):
            rematch = message
            break
    assert rematch is not None, "rematch offer was not posted after tictactoe finished"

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
    assert "Action " in replay_text
    # Opening frame plus one frame per played tile.
    assert any("Action 1/" in text(p) or "1/" in text(p) for p in replay_payloads), (
        replay_text
    )


async def test_tictactoe_survives_restart_mid_game(harness: BotHarness) -> None:
    await _start_tictactoe(harness)
    thread = harness.thread_for(harness.games_channel_id, name_contains="Tic-Tac-Toe")
    board = _board_in_thread(harness, thread.id)
    board_id = int(board["id"])

    board = await _click_tile(harness, harness.alice, board, 0, 0)
    board = await _click_tile(harness, harness.bob, board, 1, 0)
    live_before = await harness.db.fetch("SELECT id, status FROM matches")
    assert len(live_before) == 1
    assert live_before[0]["status"] == "live"
    match_id = live_before[0]["id"]

    await harness.restart()

    board = harness.discord.get_message(board_id)
    assert board is not None, "board message missing after restart"
    await harness.wait_for(
        lambda: any(
            (b.source or "").startswith("tile_") and not b.disabled
            for b in buttons(harness.discord.get_message(board_id) or {})
        ),
        message="resumed board never became clickable",
    )
    board = harness.discord.get_message(board_id)
    assert board is not None

    for i, (col, row) in enumerate(_WIN_MOVES[2:]):
        actor = harness.alice if i % 2 == 0 else harness.bob
        board = await _click_tile(harness, actor, board, col, row)

    async def _finished() -> bool:
        status = await harness.db.fetchval(
            "SELECT status FROM matches WHERE id = $1", match_id
        )
        return status == "completed"

    await harness.wait_for(_finished, message="match did not finish after resume")

    rows = await harness.db.fetch("SELECT id, status FROM matches")
    assert len(rows) == 1
    assert rows[0]["status"] == "completed"

    moves = await harness.db.fetch(
        "SELECT turn_index, source FROM moves WHERE match_id = $1 AND source LIKE 'tile_%' "
        "ORDER BY turn_index",
        match_id,
    )
    sources = [row["source"] for row in moves]
    assert sources == [f"tile_{c}{r}" for c, r in _WIN_MOVES]
