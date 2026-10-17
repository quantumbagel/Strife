"""All-bot games through MockContext. No Discord and no database."""

from __future__ import annotations

import asyncio
import random
from pathlib import Path

import pytest

from strife.engine import Result
from strife.engine.players import Player
from strife.engine.testing import MockContext
from strife.games.connectfour import GAME as ConnectFour
from strife.games.coup import GAME as Coup
from strife.games.liars_dice import GAME as LiarsDice
from strife.games.mafia import GAME as Mafia
from strife.games.spyfall import GAME as Spyfall
from strife.games.spyfall.game import Spyfall as SpyfallGame
from strife.games.tictactoe import GAME as TicTacToe
from strife.presentation.emoji import EmojiResolver

_REPO = Path(__file__).resolve().parents[2]


def _emoji() -> EmojiResolver:
    from strife.config.emoji import load_emoji_config

    return EmojiResolver(load_emoji_config(_REPO / "config" / "emoji.yaml"))


def _flatten(node: object) -> str:
    parts: list[str] = []
    seen: set[int] = set()

    def walk(obj: object) -> None:
        if obj is None or isinstance(obj, (str, int, float, bool)):
            return
        if id(obj) in seen:
            return
        seen.add(id(obj))
        content = getattr(obj, "markdown_content", None)
        if isinstance(content, str):
            parts.append(content)
        label = getattr(obj, "label", None)
        if isinstance(label, str):
            parts.append(label)
        if isinstance(obj, dict):
            for value in obj.values():
                walk(value)
            return
        if isinstance(obj, (list, tuple)):
            for value in obj:
                walk(value)
            return
        data = getattr(obj, "__dict__", None)
        if isinstance(data, dict):
            for value in data.values():
                walk(value)

    walk(node)
    return "\n".join(parts)


def _players(game: type, n: int, difficulty: str) -> list[Player]:
    return [
        Player(
            seat=i,
            user_id=10_000 + i,
            display_name=f"P{i}",
            is_bot=True,
            bot_difficulty=difficulty,
        )
        for i in range(n)
    ]


def _settings(game: type, overrides: dict | None = None) -> dict:
    settings = {opt.key: opt.default for opt in game.metadata.settings}
    settings.update(overrides or {})
    return settings


async def _play(game: type, n: int, seed: int, overrides: dict | None = None, timeout: float = 20):
    difficulty = game.metadata.bots[0].difficulty
    rng = random.Random(seed)
    players = _players(game, n, difficulty)
    match = game(players, _settings(game, overrides), rng)
    ctx = MockContext(match, emoji=_emoji().bind_game(game.metadata.key))
    outcome = await asyncio.wait_for(match.play(ctx), timeout=timeout)
    return match, ctx, outcome, players


def _check_common(game: type, players: list[Player], outcome) -> list[str]:
    problems: list[str] = []
    seats = {p.seat for p in players}
    got = set(outcome.results)
    if got != seats:
        problems.append(f"results seats {sorted(got)} != {sorted(seats)}")
    bad = [
        seat
        for seat, result in outcome.results.items()
        if result not in (Result.WIN, Result.LOSS, Result.DRAW)
    ]
    if bad:
        problems.append(f"non win/loss/draw results {bad}")
    wins = [seat for seat, result in outcome.results.items() if result == Result.WIN]
    key = game.metadata.key
    if key in {"tictactoe", "connect_four", "chess"} and len(wins) > 1:
        problems.append(f"more than one winner: {wins}")
    return problems


def _check_secrets(game: type, ctx: MockContext) -> list[str]:
    public = "\n".join(_flatten(view) for view in ctx.updates)
    problems: list[str] = []
    for phrase in ("Mafia teammates", "You are the spy", "Your role:"):
        if phrase in public:
            problems.append(f"public update contains {phrase!r}")
    if game.metadata.key == "spyfall" and "Secret location:" in public:
        problems.append("public update contains the spyfall secret-location DM")
    return problems


def _check_mafia(game, outcome) -> list[str]:
    faction = (outcome.summary or {}).get("winning_faction")
    if faction not in {"town", "mafia"}:
        return [f"mafia faction {faction!r}"]
    mafia_alive = sum(1 for seat in game.alive if game.role.get(seat) == "mafia")
    town_alive = sum(1 for seat in game.alive if game.role.get(seat) != "mafia")
    problems: list[str] = []
    if faction == "town" and mafia_alive != 0:
        problems.append(f"town win with {mafia_alive} mafia alive")
    if faction == "mafia" and mafia_alive < town_alive:
        problems.append(f"mafia win without parity ({mafia_alive} vs {town_alive})")
    for seat, role in game.role.items():
        result = outcome.results.get(seat)
        expect = Result.WIN if (role == "mafia") == (faction == "mafia") else Result.LOSS
        if result != expect:
            problems.append(f"seat {seat} {role} got {result} for {faction}")
    return problems


def _check_spyfall(game, outcome) -> list[str]:
    spy = game.spy
    spy_result = outcome.results.get(spy)
    others = [outcome.results[p.seat] for p in game.players if p.seat != spy]
    if not others or any(result != others[0] for result in others):
        return [f"spyfall others split: {outcome.results}"]
    if spy_result == others[0]:
        return [f"spy and town share result {spy_result}"]
    if spy_result not in (Result.WIN, Result.LOSS):
        return [f"spy result {spy_result}"]
    return []


@pytest.mark.timeout(180)
async def test_all_bot_games_finish_with_consistent_results() -> None:
    cases: list[tuple[type, int, int, dict | None, float]] = []
    for seed in range(4):
        cases.append((TicTacToe, 2, seed, None, 15))
        cases.append((ConnectFour, 2, seed, None, 20))
        cases.append((Mafia, 4, seed, {"mafia_count": 1}, 25))
        cases.append((Mafia, 6, seed, None, 25))
        cases.append((Spyfall, 3, seed, None, 20))
        cases.append((Spyfall, 8, seed, None, 25))
    for seed in range(3):
        cases.append((Coup, 2, seed, None, 25))
        cases.append((Coup, 6, seed, None, 30))
        cases.append((LiarsDice, 2, seed, {"dice_count": 2}, 20))
        cases.append((LiarsDice, 6, seed, None, 25))
    cases.append(
        (
            Mafia,
            12,
            1,
            {"mafia_count": 1, "enable_doctor": False, "enable_detective": False},
            40,
        )
    )

    problems: list[str] = []
    if len(SpyfallGame.LOCATIONS) > 25:
        problems.append(f"spyfall has {len(SpyfallGame.LOCATIONS)} locations")

    for game, n, seed, overrides, timeout in cases:
        label = f"{game.metadata.key} n={n} seed={seed} {overrides or {}}"
        try:
            match, ctx, outcome, players = await _play(
                game, n, seed, overrides, timeout=timeout
            )
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{label} crashed or hung: {type(exc).__name__}: {exc}")
            continue
        for problem in _check_common(game, players, outcome):
            problems.append(f"{label}: {problem}")
        for problem in _check_secrets(game, ctx):
            problems.append(f"{label}: {problem}")
        if game is Mafia:
            for problem in _check_mafia(match, outcome):
                problems.append(f"{label}: {problem}")
        if game is Spyfall:
            for problem in _check_spyfall(match, outcome):
                problems.append(f"{label}: {problem}")

    assert not problems, "\n".join(problems)
