"""Connect Four's finished line is marked apart from the other discs."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import start_match
from tests.harness.render import buttons, text
from tests.harness.users import FakeUser

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

# First player completes the bottom row; the other player dumps in column 6.
_HORIZONTAL = (0, 6, 1, 6, 2, 6, 3)


def _to_act(harness: BotHarness, thread_id: int, humans: list[FakeUser]) -> FakeUser:
    for message in reversed(harness.thread_messages(thread_id)):
        blob = text(message)
        for human in humans:
            if f"{human.mention} to act" in blob:
                return human
    raise AssertionError("no current actor")


def _board(harness: BotHarness, thread_id: int) -> dict:
    for message in reversed(harness.thread_messages(thread_id)):
        cols = [b for b in buttons(message) if (b.source or "").startswith("col_")]
        if len(cols) >= 7:
            return message
    raise AssertionError(f"no connect-four columns in thread {thread_id}")


async def _drop(user: FakeUser, board: dict, col: int) -> dict:
    await user.click(board, source=f"col_{col}")
    updated = user.harness.discord.get_message(int(board["id"]))
    assert updated is not None
    return updated


def _grid_lines(blob: str) -> list[str]:
    return [line for line in blob.splitlines() if line and not line.startswith("#")]


async def test_connect_four_winning_line_is_marked(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "connect_four", creator=harness.alice, joiners=[harness.bob]
    )
    humans = [harness.alice, harness.bob]
    board = _board(harness, thread.id)
    first = _to_act(harness, thread.id, humans)
    second = next(human for human in humans if human.id != first.id)
    actors = (first, second)
    for turn, col in enumerate(_HORIZONTAL):
        board = await _drop(actors[turn % 2], board, col)
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    finished = await harness.wait_status(int(row["id"]), "completed")
    results = await harness.player_results(int(finished["id"]))
    assert results[first.id] == "win"
    assert results[second.id] == "loss"

    def _marked() -> int | None:
        current = harness.discord.get_message(int(board["id"])) or board
        blob = text(current)
        header = next(
            (
                line
                for line in blob.splitlines()
                if line.startswith("###") and "won" in line.lower()
            ),
            None,
        )
        if header is None:
            return None
        mark = header.removeprefix("###").strip().split()[0]
        return sum(line.count(mark) for line in _grid_lines(blob))

    await harness.wait_for(
        lambda: _marked() == 4,
        message="winning discs were not marked",
    )
