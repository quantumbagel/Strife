"""How a finished tic-tac-toe board is shown, live and in replay."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import click_tile, forfeit, start_match
from tests.harness.render import buttons, find_board, text

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

# X finishes the top row and the left column on the same move.
_DOUBLE_LINE = (
    (1, 0),
    (1, 1),
    (2, 0),
    (2, 1),
    (0, 1),
    (1, 2),
    (0, 2),
    (2, 2),
    (0, 0),
)
_DOUBLE_LINE_CELLS = {"tile_00", "tile_10", "tile_20", "tile_01", "tile_02"}


async def test_tictactoe_forfeit_uses_the_stored_forfeit_result(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    await forfeit(harness.alice, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "abandoned")
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.alice.id] == "loss"
    assert results[harness.bob.id] == "win"
    description = str((finished["outcome"] or {}).get("description") or "")
    assert description
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    assert description in text(board)
    tiles = [button for button in buttons(board) if button.source.startswith("tile_")]
    assert len(tiles) == 9
    assert all(button.disabled for button in tiles)


async def test_tictactoe_forfeit_replay_ends_on_the_finished_board(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness,
        "tictactoe",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"first_move": "creator"},
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    await click_tile(harness.alice, board, 0, 0)
    await forfeit(harness.alice, thread.id)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "abandoned")
    result = await harness.bob.slash(
        "strife",
        subcommand="replay",
        match=str(finished["code"]),
        channel=harness.games_channel_id,
    )
    view = result.view()
    if any(button.source == "last" and not button.disabled for button in buttons(view)):
        stepped = await harness.bob.click(view, source="last")
        view = stepped.view()
    blob = text(view)
    assert "to act" not in blob.lower()
    assert harness.shows(blob, "replay.action_label_detail", label="Final")
    marked = sorted(
        button.source
        for button in buttons(view)
        if (button.source or "").startswith("tile_") and button.emoji
    )
    assert marked == ["tile_00"]


async def test_tictactoe_double_line_highlights_every_winning_cell(
    harness: BotHarness,
) -> None:
    thread = await start_match(
        harness,
        "tictactoe",
        creator=harness.alice,
        joiners=[harness.bob],
        settings={"first_move": "creator"},
    )
    board = find_board(harness, thread.id, source_prefix="tile_", count=9)
    seats = (harness.alice, harness.bob)
    for turn, (col, row) in enumerate(_DOUBLE_LINE):
        board = await click_tile(seats[turn % 2], board, col, row)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "completed")
    results = await harness.player_results(int(finished["id"]))
    assert results[harness.alice.id] == "win"
    assert results[harness.bob.id] == "loss"

    def _highlighted() -> set[str]:
        current = harness.discord.get_message(int(board["id"])) or board
        return {
            button.source
            for button in buttons(current)
            if (button.source or "").startswith("tile_") and button.style == 3
        }

    await harness.wait_for(
        lambda: _highlighted() == _DOUBLE_LINE_CELLS,
        message="double line never highlighted every winning cell",
    )
