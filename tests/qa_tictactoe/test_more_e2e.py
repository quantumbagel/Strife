"""More adversarial tic-tac-toe cases through the fake Discord harness."""

from __future__ import annotations

import asyncio

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import click_tile, forfeit, start_match
from tests.harness.render import (
    all_public_text,
    buttons,
    find_board,
    text,
    tile_button,
)
from tests.qa_tictactoe.test_e2e import (
    _mark,
    _open_replay_last,
    _tile_moves,
    _to_act,
    _wait_free,
)

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_LINES = (
    (0, 1, 2),
    (3, 4, 5),
    (6, 7, 8),
    (0, 3, 6),
    (1, 4, 7),
    (2, 5, 8),
    (0, 4, 8),
    (2, 4, 6),
)


def _grid(board: dict) -> list[str]:
    """Return nine mark labels in row-major order (``x``, ``o``, or ``""``)."""
    cells = []
    for row in range(3):
        for col in range(3):
            button = tile_button(board, col, row)
            cells.append(_mark(button.emoji))
    return cells


def _winner_mark(cells: list[str]) -> str | None:
    for line in _LINES:
        vals = [cells[i] for i in line]
        if vals[0] and vals[0] == vals[1] == vals[2]:
            return vals[0]
    return None


async def _finish_as_bob(harness: BotHarness, thread_id: int) -> None:
    """Bob always takes the lexicographically first open tile."""
    for _ in range(12):
        row = await harness.match_row(thread_id=thread_id)
        assert row is not None
        if row["status"] != "live":
            return
        board = find_board(harness, thread_id, source_prefix="tile_", count=9)
        if f"{harness.bob.mention} to act" not in text(board):
            await asyncio.sleep(0.05)
            continue
        empties = sorted(
            button.source
            for button in buttons(board)
            if (button.source or "").startswith("tile_")
            and not button.disabled
            and not button.emoji
        )
        assert empties, text(board)
        await harness.bob.click(board, source=empties[0])
    raise AssertionError("bob never finished the match")


async def test_opponent_forfeit_on_the_opponents_turn_losses_the_forfeiter(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    await forfeit(harness.bob, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "abandoned")
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.bob.id] == "loss", results
    assert results[harness.alice.id] == "win", results
    assert await _tile_moves(harness, int(finished["id"])) == []


async def test_resume_and_replay_when_creator_is_seat_one(harness: BotHarness) -> None:
    seated = False
    for _ in range(10):
        thread = await start_match(
            harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
        )
        row = await harness.match_row(thread_id=thread.id)
        assert row is not None
        match_id = int(row["id"])
        seats = await harness.player_seats(match_id)
        if seats[harness.alice.id] != 1:
            await forfeit(harness.alice, thread.id)
            await harness.wait_status(match_id, "abandoned")
            await _wait_free(harness)
            continue
        seated = True
        board = await click_tile(
            harness.alice,
            find_board(harness, thread.id, source_prefix="tile_", count=9),
            1,
            1,
        )
        assert _mark(tile_button(board, 1, 1).emoji) == "x"
        assert _to_act(harness, thread.id, [harness.alice, harness.bob]).id == (
            harness.bob.id
        )
        await harness.wait_for(
            lambda: _logged(harness, match_id, "tile_11"),
            message="center mark was not persisted before restart",
        )
        await harness.restart()
        await harness.wait_for(
            lambda: harness.shows(
                all_public_text(harness, thread.id), "match.session_resumed"
            ),
            message="seat-1 creator match did not resume",
        )
        live = await harness.match_row(match_id=match_id)
        assert live is not None and live["status"] == "live", live
        board = find_board(harness, thread.id, source_prefix="tile_", count=9)
        assert _mark(tile_button(board, 1, 1).emoji) == "x", text(board)
        assert _to_act(harness, thread.id, [harness.alice, harness.bob]).id == (
            harness.bob.id
        )
        board = await click_tile(harness.bob, board, 0, 0)
        assert _mark(tile_button(board, 0, 0).emoji) == "o"
        # X already owns the center. Anti-diagonal (2,0), (1,1), (0,2) wins.
        board = await click_tile(harness.alice, board, 2, 0)
        board = await click_tile(harness.bob, board, 2, 1)
        board = await click_tile(harness.alice, board, 0, 2)
        await harness.wait_status(match_id, "completed")
        results = await harness.player_results(match_id)
        assert results[harness.alice.id] == "win", results
        assert results[harness.bob.id] == "loss"
        finished = await harness.match_row(match_id=match_id)
        assert finished is not None
        last = await _open_replay_last(
            harness.alice, str(finished["code"]), harness.games_channel_id
        )
        blob = text(last)
        assert "won" in blob.lower(), blob
        assert harness.alice.mention in blob
        assert "to act" not in blob.lower(), blob
        cells = _grid(last)
        assert _winner_mark(cells) == "x", cells
        assert cells[4] == "x" and cells[0] == "o"
        return
    assert seated, "creator was never shuffled into seat 1"


async def test_afk_takeover_board_matches_stored_results(boot) -> None:
    harness = await boot(
        games={
            "tictactoe": {
                "turn_timeout_seconds": 6,
                "turn_warning_seconds": 1,
                "settings_overrides": {"first_move": "creator"},
            }
        },
        defaults={
            "turn_timeout_seconds": 6,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 40,
        },
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    await harness.wait_for(
        lambda: _at_least_one_tile(harness, match_id),
        timeout=20,
        message="AFK takeover never played a tile",
    )
    await _finish_as_bob(harness, thread.id)
    finished = await harness.wait_status(match_id, "completed", "abandoned")
    results = await harness.player_results(match_id)
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    blob = text(board)
    cells = _grid(board)
    line = _winner_mark(cells)
    stats = {
        int(item["user_id"]): item
        for item in await harness.db.fetch(
            "SELECT user_id, wins, losses, draws, played FROM user_game_stats "
            "WHERE game_key = 'tictactoe'"
        )
    }
    outcome = finished["outcome"]
    description = ""
    if isinstance(outcome, dict):
        description = str(outcome.get("description") or "")
    problems = []
    if "won" in blob.lower() and line is None:
        problems.append(f"board claims a win with no line: {blob!r} cells={cells}")
    if harness.alice.mention in blob and "won" in blob.lower():
        if results.get(harness.alice.id) != "win":
            problems.append(
                f"board says alice won but stored {results} description={description!r}"
            )
    if "draw" in blob.lower() and results.get(harness.alice.id) == "loss":
        problems.append(f"board is a draw but alice stored as loss: {results}")
    card = all_public_text(harness, harness.games_channel_id)
    alice_stats = stats.get(harness.alice.id)
    bob_stats = stats.get(harness.bob.id)
    if alice_stats and bob_stats:
        wins = int(alice_stats["wins"]) + int(bob_stats["wins"])
        losses = int(alice_stats["losses"]) + int(bob_stats["losses"])
        if wins != losses and int(alice_stats["draws"]) == int(bob_stats["draws"]):
            problems.append(
                f"status={finished['status']} board={blob!r} cells={cells} "
                f"description={description!r} results={results} "
                f"wins={wins} losses={losses} "
                f"alice={dict(alice_stats)} bob={dict(bob_stats)} "
                f"card={card[:500]!r}"
            )
    if "Loss (AFK" in card and "won" in blob.lower() and harness.alice.mention in blob:
        problems.append(f"results card contradicts the board\nboard={blob!r}\ncard={card!r}")
    assert not problems, problems


async def _at_least_one_tile(harness: BotHarness, match_id: int) -> bool:
    return len(await _tile_moves(harness, match_id)) >= 1


async def _logged(harness: BotHarness, match_id: int, source: str) -> bool:
    return any(move["source"] == source for move in await harness.moves(match_id))


async def test_both_players_timing_out_does_not_invent_a_win(boot) -> None:
    harness = await boot(
        games={
            "tictactoe": {
                "turn_timeout_seconds": 3,
                "turn_warning_seconds": 1,
                "settings_overrides": {"first_move": "creator"},
            }
        },
        defaults={
            "turn_timeout_seconds": 3,
            "turn_warning_seconds": 1,
            "play_hang_seconds": 30,
        },
    )
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    match_id = int(row["id"])
    finished = await harness.wait_status(
        match_id, "completed", "abandoned", timeout=25
    )
    results = await harness.player_results(match_id)
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    blob = text(board)
    cells = _grid(board)
    line = _winner_mark(cells)
    problems = []
    if finished["status"] == "live":
        problems.append("match still live after both players sat out")
    if "won" in blob.lower() and line is None:
        problems.append(
            f"status={finished['status']} results={results} board={blob!r} cells={cells}"
        )
    if results.get(harness.alice.id) == "loss" and results.get(harness.bob.id) == "loss":
        if "won" in blob.lower():
            problems.append(
                f"both stored as losses while the board says won: {blob!r} {results}"
            )
    assert not problems, problems
