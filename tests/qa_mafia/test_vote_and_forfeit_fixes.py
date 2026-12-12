"""Mafia regressions: Skip ballots, night DM flags, night actors after a
removal, and results for players who left."""

from __future__ import annotations

import random

import pytest

from strife.engine.log import LogEntryKind
from strife.engine.players import Result
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext
from strife.presentation.components import LayoutView
from tests.qa_mafia.test_logic import (
    EMOJI,
    _events,
    _force_roles,
    _game,
    _play,
    _private,
    _through_day,
    _through_night,
    _view_text,
)

_SMALL = {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
_FULL = {"mafia_count": 1, "enable_doctor": True, "enable_detective": True}
_SIX = {
    0: "mafia",
    1: "doctor",
    2: "detective",
    3: "villager",
    4: "villager",
    5: "villager",
}


def _removed(seat: int) -> tuple:
    return (
        seat,
        "forfeit",
        {"reason": "forfeit", "removed": True},
        LogEntryKind.SYSTEM,
    )


async def _day_result(votes: dict[int, str]) -> int | None:
    game = _game(4, _SMALL)
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    script = [(0, "kill", {"value": "skip"})]
    script += [(seat, "vote", {"value": value}) for seat, value in votes.items()]
    ctx = await _through_day(game, script)
    return _events(ctx, "day_outcome")[0]["lynched"]


@pytest.mark.asyncio
async def test_skip_counts_as_a_ballot_option() -> None:
    # Two for seat 1 beat one Skip and one vote for seat 2.
    assert await _day_result({0: "1", 1: "2", 2: "1", 3: "skip"}) == 1
    # Two for seat 1 tie two Skips: no lynch.
    assert await _day_result({0: "1", 1: "skip", 2: "1", 3: "skip"}) is None
    # Skip outvotes the top player: no lynch.
    assert await _day_result({0: "1", 1: "skip", 2: "skip", 3: "skip"}) is None
    # Skip alone: no lynch.
    assert await _day_result({0: "skip", 1: "skip", 2: "skip", 3: "skip"}) is None
    # A clear majority still lynches.
    assert await _day_result({0: "0", 1: "0", 2: "0", 3: "skip"}) == 0


@pytest.mark.asyncio
async def test_six_skips_stop_a_single_vote_lynch() -> None:
    """The reported case: 1 vote for X against 6 Skip used to lynch X."""
    game = _game(7, _SMALL)
    roles = {seat: "villager" for seat in range(7)}
    roles[0] = "mafia"
    _force_roles(game, roles)
    script = [(0, "kill", {"value": "skip"}), (0, "vote", {"value": "5"})]
    script += [(seat, "vote", {"value": "skip"}) for seat in range(1, 7)]
    ctx = await _through_day(game, script)
    assert _events(ctx, "day_outcome")[0]["lynched"] is None
    assert 5 in game.alive


def test_day_board_explains_the_skip_rule() -> None:
    game = _game(4, _SMALL)
    game.alive = {0, 1, 2, 3}
    blob = _view_text(game._day_view(MockContext(game, emoji=EMOJI)))
    assert "more votes than Skip" in blob
    assert "tie means no lynch" in blob


class _DMRecorder(MockContext):
    def __init__(self, game, script):
        super().__init__(game, emoji=EMOJI, script=script)
        self.flags: list[tuple[int, bool]] = []

    async def send_private(
        self, seat: int, view: LayoutView, *, announce_failure: bool = True
    ) -> None:
        self.flags.append((seat, announce_failure))
        await super().send_private(seat, view, announce_failure=announce_failure)


@pytest.mark.asyncio
async def test_no_mafia_dm_announces_a_failure_in_the_thread() -> None:
    """After a restart only night roles get their night DM re-sent (and by day
    villagers get their role DM), so an announced failure would mark the seat."""
    game = _game(6, _FULL)
    _force_roles(game, _SIX)
    ctx = _DMRecorder(
        game,
        [
            (0, "kill", {"value": "3"}),
            (1, "protect", {"value": "4"}),
            (2, "investigate", {"value": "0"}),
            (0, "vote", {"value": "0"}),
            (1, "vote", {"value": "0"}),
            (2, "vote", {"value": "0"}),
            (4, "vote", {"value": "0"}),
            (5, "vote", {"value": "skip"}),
        ],
    )
    outcome = await game.play(ctx)
    assert outcome.summary["winning_faction"] == "town"
    # Role DMs to all six, three night prompts, one detective result.
    assert len(ctx.flags) == 10, ctx.flags
    assert all(flag is False for _seat, flag in ctx.flags), ctx.flags


@pytest.mark.asyncio
async def test_night_actors_skip_a_seat_removed_before_night_start() -> None:
    """A forfeit logged while the night board updates is applied at
    night_start. The detective who left must not be prompted or waited on."""
    game = _game(6, _FULL)
    _force_roles(game, _SIX)
    script = [
        (None, "roles_assigned", {"roles": dict(game.role)}),
        _removed(2),
        (None, "night_start", {"day": 1}),
        (0, "kill", {"value": "3"}),
        (1, "protect", {"value": "4"}),
    ]
    ctx = await _through_night(game, script)
    night = _events(ctx, "night_outcome")
    assert night and night[0]["victim"] == 3, night
    assert 2 not in game.alive and 2 in game.forfeited
    assert "Choose a target" not in _private(ctx, 2)
    assert not _events(ctx, "detective_reveal")
    sources = [m.source for m in ctx.recorded]
    assert (
        sources.index("forfeit") < sources.index("night_start") < sources.index("kill")
    )


@pytest.mark.asyncio
async def test_dead_player_who_leaves_takes_a_loss_when_their_side_wins() -> None:
    game = _game(4, _SMALL)
    _force_roles(game, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    outcome, ctx = await _play(
        game,
        [
            (0, "kill", {"value": "3"}),
            # Seat 3 is already dead when this lands (at night_outcome).
            _removed(3),
            (0, "vote", {"value": "0"}),
            (1, "vote", {"value": "0"}),
            (2, "vote", {"value": "0"}),
        ],
    )
    assert outcome.summary["winning_faction"] == "town"
    assert 3 in game.forfeited
    assert outcome.results[3] == Result.LOSS
    assert outcome.player_descriptions[3] == "Forfeited"
    assert outcome.results[1] == Result.WIN and outcome.results[2] == Result.WIN
    assert outcome.results[0] == Result.LOSS
    # Leaving while dead does not add a history line, so old logs still replay.
    assert not any("left the game" in line for line in game.history)
    clone = _game(4, _SMALL)
    _force_roles(clone, {0: "mafia", 1: "villager", 2: "villager", 3: "villager"})
    await run_replay(clone, ctx.recorded, emoji=EMOJI, started_at=None)


def test_undecided_forfeit_end_scores_like_a_finished_game() -> None:
    game = _game(
        7, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}
    )
    roles = {seat: "villager" for seat in range(7)}
    roles[0] = "mafia"
    _force_roles(game, roles)
    # Seat 5 was killed; seat 6 was killed and then left.
    for seat in (5, 6):
        game._eliminate_player(seat)
        game.death_reason[seat] = "night"
    game.remove_player(6)
    outcome = game.forfeit_end_outcome(1, "forfeit")
    assert outcome.summary["winning_faction"] == "town"
    assert outcome.description == "Town won"
    assert outcome.results[0] == Result.LOSS
    assert outcome.results[1] == Result.LOSS
    assert outcome.results[5] == Result.WIN
    assert outcome.results[6] == Result.LOSS
    assert all(outcome.results[seat] == Result.WIN for seat in (2, 3, 4))


@pytest.mark.asyncio
async def test_all_bot_mafia_games_finish_and_replay() -> None:
    for n in range(4, 13):
        for seed in range(15):
            settings = {
                "mafia_count": 1 + seed % 4,
                "enable_doctor": bool(seed % 2),
                "enable_detective": bool(seed % 3),
            }
            game = _game(n, settings, seed=seed, bots=True, difficulty="easy")
            game.bot_rng = random.Random(seed)
            ctx = MockContext(game, emoji=EMOJI, script=[])
            outcome = await game.play(ctx)
            assert outcome.summary["winning_faction"] in {"town", "mafia"}
            clone = _game(n, settings, seed=seed, bots=True, difficulty="easy")
            await run_replay(clone, ctx.recorded, emoji=EMOJI, started_at=None)
