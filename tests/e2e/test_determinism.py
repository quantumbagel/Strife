"""Same seed, settings and inputs must give the same match in every process.

Resume and replay rebuild a match in a new process by re-running ``play()``
against the stored log, so nothing a game does may depend on
``PYTHONHASHSEED`` (``set``/``frozenset`` order of strings, ``hash()``),
``id()``, unseeded randomness or the wall clock.

Each child process plays the same seeded scenarios: bots on every seat (with
``bot_rng`` and the bot picker seeded), seats leaving mid-game as an answer and
as a standalone row, bot takeover, timeouts and game-ending forfeits. It then
replays every finished log through ``run_replay`` and prints a digest of the
move log, the outcome, the live and private views and the replay frames. The
parent runs the children under different hash seeds and compares.

Debug a mismatch with
``PYTHONHASHSEED=0 python tests/e2e/test_determinism.py --detail <scenario>``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(_ROOT))

from strife.config.emoji import load_emoji_config  # noqa: E402
from strife.engine import match_log  # noqa: E402
from strife.engine.log import LogEntryKind  # noqa: E402
from strife.engine.players import Move, Player, set_mention_formatter  # noqa: E402
from strife.engine.replay import run_replay  # noqa: E402
from strife.engine.testing import MockContext  # noqa: E402
from strife.presentation.emoji import EmojiResolver  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]

# Two hash seeds that order small string sets differently.
_HASH_SEEDS = ("0", "1")
_CHILD_TIMEOUT = 90.0


def _game_classes() -> dict:
    from strife.games import (
        chess,
        connectfour,
        coup,
        liars_dice,
        mafia,
        spyfall,
        tictactoe,
    )
    from strife.games import test as dev_test

    return {
        "tictactoe": tictactoe.GAME,
        "connect_four": connectfour.GAME,
        "chess": chess.GAME,
        "coup": coup.GAME,
        "mafia": mafia.GAME,
        "spyfall": spyfall.GAME,
        "liars_dice": liars_dice.GAME,
        "test": dev_test.GAME,
    }


@dataclass(frozen=True)
class _Event:
    """Something the host does once the log has ``at`` rows.

    ``leave``: removal forfeit, as the seat's answer if it is being asked,
    otherwise as a standalone row. ``leave_waiting`` / ``leave_idle`` force one
    of those paths. ``timeout``: the seat's turn times out (an ``until="any"``
    window closes instead). ``takeover``: the seat becomes a bot. ``end``: a
    forfeit that ends the match.
    """

    at: int
    kind: str
    seat: int
    difficulty: str | None = None


@dataclass(frozen=True)
class _Scenario:
    name: str
    game: str
    seats: tuple[str | None, ...]  # bot difficulty per seat; None is a human
    seed: int
    settings: tuple[tuple[str, object], ...] = ()
    events: tuple[_Event, ...] = ()
    cap: int = 400


def _scenarios() -> list[_Scenario]:
    E = _Event
    return [
        _Scenario("ttt_easy_hard", "tictactoe", ("easy", "hard"), 11),
        _Scenario("ttt_medium", "tictactoe", ("medium", "medium"), 12),
        _Scenario(
            "ttt_timeout_end",
            "tictactoe",
            ("easy", "easy"),
            13,
            events=(E(2, "timeout", 1), E(6, "end", 0)),
        ),
        _Scenario("c4_easy_medium", "connect_four", ("easy", "medium"), 21),
        _Scenario(
            "c4_hard_timeout",
            "connect_four",
            ("hard", "easy"),
            22,
            events=(E(3, "timeout", 1),),
            cap=24,
        ),
        _Scenario(
            "c4_end", "connect_four", ("medium", "easy"), 23, events=(E(5, "end", 1),)
        ),
        _Scenario(
            "chess_standard",
            "chess",
            ("random", "capture-priority"),
            31,
            cap=28,
        ),
        _Scenario(
            "chess_960_clock",
            "chess",
            ("capture-priority", "random"),
            32,
            settings=(("variant", "chess960"), ("clock_minutes", 1)),
            cap=24,
        ),
        _Scenario(
            "chess_crazyhouse_end",
            "chess",
            ("capture-priority", "capture-priority"),
            33,
            settings=(("variant", "crazyhouse"),),
            events=(E(5, "timeout", 0), E(16, "end", 1)),
        ),
        _Scenario("coup_4", "coup", ("easy", "medium", "hard", "medium"), 41),
        _Scenario(
            "coup_6_leave",
            "coup",
            ("hard", "hard", "medium", "easy", "medium", "hard"),
            42,
            events=(
                E(0, "takeover", 2, "hard"),
                E(8, "leave_waiting", 4),
                E(20, "leave_idle", 1),
                E(30, "timeout", 0),
            ),
            cap=300,
        ),
        _Scenario("mafia_6", "mafia", ("easy", "medium", "hard") * 2, 51),
        _Scenario(
            "mafia_8_leave",
            "mafia",
            ("easy", "medium", "hard", "easy", "medium", "hard", "easy", "medium"),
            52,
            settings=(("mafia_count", 2), ("enable_doctor", True)),
            events=(
                E(3, "leave_idle", 6),
                E(9, "leave_waiting", 5),
                E(17, "timeout", 7),
            ),
        ),
        _Scenario(
            "mafia_5_plain",
            "mafia",
            ("hard",) * 5,
            53,
            settings=(
                ("mafia_count", 1),
                ("enable_doctor", False),
                ("enable_detective", False),
            ),
        ),
        _Scenario(
            "spyfall_5", "spyfall", ("easy", "medium", "hard", "medium", "easy"), 61
        ),
        _Scenario(
            "spyfall_8_leave",
            "spyfall",
            ("hard",) * 8,
            62,
            events=(
                E(2, "leave_waiting", 5),
                E(6, "leave_idle", 3),
                E(9, "timeout", 1),
            ),
        ),
        _Scenario(
            "spyfall_spy_leaves_first",
            "spyfall",
            ("medium",) * 4,
            4,
            events=(E(0, "leave_idle", 2),),
        ),
        _Scenario(
            "spyfall_takeover",
            "spyfall",
            (None, "easy", "hard"),
            63,
            events=(E(0, "takeover", 0, "medium"),),
        ),
        _Scenario("dice_3", "liars_dice", ("easy", "medium", "hard"), 71),
        _Scenario(
            "dice_6_leave",
            "liars_dice",
            ("hard", "medium", "easy", "hard", "medium", "easy"),
            72,
            settings=(("dice_count", 3), ("wild_ones", False)),
            events=(
                E(4, "leave_waiting", 2),
                E(12, "leave_idle", 5),
                E(20, "timeout", 0),
            ),
            cap=250,
        ),
        _Scenario("test_4", "test", ("easy",) * 4, 81),
        _Scenario(
            "test_3_leave",
            "test",
            ("easy",) * 3,
            82,
            settings=(("test_mode", "interactive"),),
            events=(E(1, "leave_waiting", 1), E(4, "leave_idle", 2)),
        ),
        _Scenario(
            "test_static_takeover",
            "test",
            (None, "easy"),
            83,
            settings=(("test_mode", "static"), ("test_bool", False)),
            events=(E(0, "takeover", 0, "easy"),),
        ),
    ]


class _Cap(Exception):
    pass


class _Cancelled(Exception):
    def __init__(self, seat: int) -> None:
        super().__init__(seat)
        self.seat = seat


class _Driver(MockContext):
    """MockContext that injects host rows the way the live host would."""

    def __init__(self, game, *, emoji, seed: int, events, cap: int) -> None:
        super().__init__(game, emoji=emoji, script=[])
        # MockContext picks which bot answers an until="any" window at random.
        assert isinstance(getattr(self, "_rng", None), random.Random)
        self._rng = random.Random(seed)
        self._pending = list(events)
        self._removed: set[int] = set()
        self._cap = cap

    def _insert(self, row: tuple) -> None:
        self._script.insert(self._script_index, row)

    def _before(self, actors: set[int] | None, until: str = "all") -> None:
        asked = actors or set()
        if actors is not None and len(self.log.entries) >= self._cap:
            raise _Cap
        for event in list(self._pending):
            if len(self.log.entries) < event.at:
                continue
            if event.kind == "takeover":
                self._insert(
                    (
                        None,
                        "bot_takeover",
                        {
                            "seat": event.seat,
                            "reason": "timeout",
                            "bot_difficulty": event.difficulty,
                        },
                        LogEntryKind.SYSTEM,
                    )
                )
            elif event.kind == "end":
                if actors is None:
                    continue
                self._pending.remove(event)
                raise _Cancelled(event.seat)
            elif event.kind == "timeout":
                if event.seat not in asked:
                    continue
                if until == "any":
                    row = (
                        None,
                        "timeout",
                        {"reason": "timeout", "until": "any", "seats": sorted(asked)},
                        LogEntryKind.SYSTEM,
                    )
                else:
                    row = (event.seat, "timeout", {}, LogEntryKind.SYSTEM)
                self._insert(row)
            else:
                if event.seat in self._removed:
                    continue
                waiting = event.seat in asked
                if event.kind == "leave_waiting" and not waiting:
                    continue
                if event.kind == "leave_idle" and waiting:
                    continue
                self._removed.add(event.seat)
                self._insert(
                    (
                        event.seat,
                        "forfeit",
                        {"reason": "forfeit", "removed": True},
                        LogEntryKind.SYSTEM,
                    )
                )
            self._pending.remove(event)
            if actors is not None:
                # One host row per request, like real inputs arriving one by one.
                return

    async def request_input(self, view, *, actor, **kwargs):
        self._before({actor})
        return await super().request_input(view, actor=actor, **kwargs)

    async def request_inputs(self, view, *, actors, until="all", **kwargs):
        self._before(set(actors), until)
        return await super().request_inputs(view, actors=actors, until=until, **kwargs)

    async def record_event(self, source, arguments):
        self._before(None)
        await super().record_event(source, arguments)


class _Clock(datetime):
    """Log timestamps one second apart, so chess clocks and frame times repeat."""

    tick = 0

    @classmethod
    def now(cls, tz=None):
        cls.tick += 1
        return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=cls.tick)


def _digest(value: object) -> str:
    return hashlib.sha256(repr(value).encode()).hexdigest()[:16]


def _args(args: dict) -> str:
    try:
        return json.dumps(args, sort_keys=True)
    except TypeError:
        return repr(args)


def _stored(move: Move) -> Move:
    """The row as it comes back from the database (JSON arguments)."""
    return replace(move, args=json.loads(json.dumps(move.args)))


def _players(scenario: _Scenario) -> list[Player]:
    return [
        Player(
            seat=seat,
            user_id=None if difficulty else 9000 + seat,
            display_name=f"P{seat}",
            is_bot=difficulty is not None,
            bot_difficulty=difficulty,
        )
        for seat, difficulty in enumerate(scenario.seats)
    ]


async def _play(scenario: _Scenario, classes: dict, emoji_root: EmojiResolver) -> dict:
    game_cls = classes[scenario.game]
    emoji = emoji_root.bind_game(scenario.game)
    settings = dict(scenario.settings)
    _Clock.tick = 0

    def build():
        game = game_cls(
            _players(scenario), dict(settings), random.Random(scenario.seed)
        )
        game.bot_rng = random.Random(scenario.seed * 1000 + 7)
        return game

    game = build()
    ctx = _Driver(
        game, emoji=emoji, seed=scenario.seed, events=scenario.events, cap=scenario.cap
    )
    ending = "returned"
    outcome = None
    try:
        outcome = await game.play(ctx)
    except _Cap:
        ending = "capped"
        ctx.log.system("game_end", {"reason": "cancelled", "cancelled": True})
    except _Cancelled as cancel:
        ending = "forfeit"
        ctx.log.system("game_end", {"reason": "forfeit", "cancelled": True})
        outcome = game.forfeit_end_outcome(cancel.seat, "forfeit")

    rows = [
        (
            move.kind.value,
            move.actor_seat,
            move.source,
            _args(move.args),
            move.turn_index,
            move.created_at.isoformat() if move.created_at else None,
        )
        for move in ctx.recorded
    ]
    if outcome is None:
        result = None
    else:
        result = (
            sorted((seat, str(r)) for seat, r in outcome.results.items()),
            repr(outcome.summary),
            outcome.description,
            sorted(outcome.player_descriptions.items()),
        )
    try:
        frames = await run_replay(
            build(), [_stored(m) for m in ctx.recorded], emoji=emoji, started_at=None
        )
        replay = [
            (
                frame.index,
                frame.turn_label,
                frame.actor_seat,
                _digest(frame.view),
                repr(frame.takeover_info),
                frame.timestamp.isoformat() if frame.timestamp else None,
            )
            for frame in frames
        ]
        replay_error = None
    except Exception as exc:  # noqa: BLE001
        replay = []
        replay_error = f"{type(exc).__name__}: {exc}"
    return {
        "ending": ending,
        "rows": rows,
        "outcome": result,
        "live": [_digest(view) for view in ctx.updates],
        "private": [(seat, _digest(view)) for seat, view in ctx.private],
        "replay": replay,
        "replay_error": replay_error,
        "unfired": [repr(event) for event in ctx._pending],
    }


def _summarize(detail: dict) -> dict:
    return {
        "ending": detail["ending"],
        "moves": len(detail["rows"]),
        "frames": len(detail["replay"]),
        "replay_error": detail["replay_error"],
        "unfired": detail["unfired"],
        "log": _digest(detail["rows"]),
        "outcome": _digest(detail["outcome"]),
        "live": _digest(detail["live"]),
        "private": _digest(detail["private"]),
        "replay": _digest(detail["replay"]),
    }


async def _run(names: set[str] | None) -> dict[str, dict]:
    async def _no_sleep(_seconds: float) -> None:
        return None

    import strife.games.chess.game as chess_game

    # Only the chess bot's thinking pause; nothing else in the game sleeps.
    chess_game.asyncio = type("_NoSleep", (), {"sleep": staticmethod(_no_sleep)})
    match_log.datetime = _Clock
    set_mention_formatter(None)
    classes = _game_classes()
    emoji_root = EmojiResolver(load_emoji_config(_ROOT / "config" / "emoji.yaml"))
    results: dict[str, dict] = {}
    for scenario in _scenarios():
        if names is not None and scenario.name not in names:
            continue
        try:
            results[scenario.name] = await _play(scenario, classes, emoji_root)
        except Exception as exc:  # noqa: BLE001
            results[scenario.name] = {"crashed": f"{type(exc).__name__}: {exc}"}
    return results


def _main(argv: list[str]) -> None:
    detail = "--detail" in argv
    names = {arg for arg in argv if not arg.startswith("--")} or None
    results = asyncio.run(_run(names))
    if not detail:
        results = {
            name: value if "crashed" in value else _summarize(value)
            for name, value in results.items()
        }
    json.dump(results, sys.stdout, indent=1 if detail else None, sort_keys=True)


def _child(hash_seed: str) -> subprocess.Popen:
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve())],
        cwd=_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_games_are_identical_across_hash_seeds() -> None:
    children = {seed: _child(seed) for seed in _HASH_SEEDS}
    runs: dict[str, dict] = {}
    for seed, child in children.items():
        try:
            out, err = child.communicate(timeout=_CHILD_TIMEOUT)
        except subprocess.TimeoutExpired:
            for other in children.values():
                other.kill()
            pytest.fail(f"PYTHONHASHSEED={seed} child did not finish")
        assert child.returncode == 0, f"PYTHONHASHSEED={seed} child failed:\n{err}"
        runs[seed] = json.loads(out)

    first, *others = _HASH_SEEDS
    baseline = runs[first]
    assert set(baseline) == {s.name for s in _scenarios()}
    problems: list[str] = []
    for name, result in sorted(baseline.items()):
        if "crashed" in result:
            problems.append(f"{name}: crashed: {result['crashed']}")
            continue
        if result["replay_error"]:
            problems.append(f"{name}: replay failed: {result['replay_error']}")
        if result["unfired"]:
            problems.append(f"{name}: events never happened: {result['unfired']}")
        for seed in others:
            other = runs[seed][name]
            if other != result:
                differs = sorted(
                    key for key in result if other.get(key) != result.get(key)
                )
                problems.append(
                    f"{name}: PYTHONHASHSEED={first} and {seed} differ in {differs}"
                )
    assert problems == [], "\n".join(problems)


def test_every_builtin_game_has_scenarios() -> None:
    names = [s.name for s in _scenarios()]
    assert len(names) == len(set(names))
    assert {s.game for s in _scenarios()} == set(_game_classes())


if __name__ == "__main__":
    _main(sys.argv[1:])
