"""How a finished tic-tac-toe board is shown."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import forfeit, start_match
from tests.harness.render import buttons, find_board, text

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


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
