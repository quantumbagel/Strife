"""Prove harness capabilities: config merge, Discord-side events, drivers."""

from __future__ import annotations

import random

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import is_finished_status, play_until_finished, start_match
from tests.harness.render import buttons, text

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_ENABLED_PLAY = (
    ("tictactoe", 1, 0),
    ("connect_four", 1, 0),
    ("coup", 1, 0),
    ("liars_dice", 1, 0),
    ("mafia", 1, 2),
    ("spyfall", 1, 1),
    ("chess", 1, 0),
)


async def _assert_replay(harness: BotHarness, code: str) -> None:
    result = await harness.alice.slash(
        "strife", subcommand="replay", match=code, channel=harness.games_channel_id
    )
    payloads = [
        p for p in (result.message, *result.followups, *harness.alice.ephemerals()) if p
    ]
    blob = "\n".join(text(p) for p in payloads)
    assert code in blob
    assert harness.shows(blob, "replay.action_label") or any(
        b.source in {"next", "last", "first"} for p in payloads for b in buttons(p)
    )


@pytest.mark.slow
@pytest.mark.timeout(300)
@pytest.mark.parametrize(("game_key", "n_joiners", "n_bots"), _ENABLED_PLAY)
async def test_start_and_play_until_finished(
    harness: BotHarness, game_key: str, n_joiners: int, n_bots: int
) -> None:
    pool = [harness.bob, harness.carol, harness.dave]
    joiners = pool[:n_joiners]
    humans = [harness.alice, *joiners]
    thread = await start_match(
        harness, game_key, creator=harness.alice, joiners=joiners, bots=n_bots
    )
    # Wall-clock budgets only. Spyfall mixed tables sit in until=any windows
    # while input.py delays bots (~2s at the harness default turn timeout) and
    # the discussion timer can run that full default; do not cap with steps.
    if game_key == "chess":
        budget = 240.0
    elif game_key == "spyfall":
        budget = 150.0
    elif game_key == "coup":
        budget = 60.0
    else:
        budget = 40.0
    match_id = await play_until_finished(
        harness,
        thread_id=thread.id,
        humans=humans,
        rng=random.Random(game_key),
        budget_seconds=budget,
    )
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert is_finished_status(row["status"]), (
        f"{game_key} match stayed {row['status']!r} after UI play"
    )
    await _assert_replay(harness, row["code"])
