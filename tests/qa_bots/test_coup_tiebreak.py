"""Simultaneous Coup reactions must break ties by seat, not by human vs bot."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.players import Player
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.coup.game import Coup
from strife.presentation.emoji import EmojiResolver

EMOJI = EmojiResolver(load_emoji_config(Path("config/emoji.yaml"))).bind_game("coup")


def _game(bots: tuple[bool, bool, bool]) -> Coup:
    players = [
        Player(
            seat,
            None if bots[seat] else 1000 + seat,
            f"P{seat}",
            is_bot=bots[seat],
            bot_difficulty="hard" if bots[seat] else None,
        )
        for seat in range(3)
    ]
    game = Coup(players, {}, random.Random(0))
    game.hands = {
        0: ["duke", "captain"],
        1: ["duke", "assassin"],
        2: ["ambassador", "captain"],
    }
    game.revealed = {0: [], 1: [], 2: []}
    game.deck = [
        "duke",
        "duke",
        "assassin",
        "assassin",
        "captain",
        "ambassador",
        "ambassador",
        "contessa",
        "contessa",
    ]
    game.coins = {0: 2, 1: 2, 2: 2}
    game.alive = {0, 1, 2}
    game.current = 1
    return game


async def _until_stuck(game: Coup, script: list) -> None:
    ctx = MockContext(game, emoji=EMOJI, script=script)
    # Player.is_bot still drives tie-breaks. Don't let MockContext keep playing
    # after the script, or a bot loser would finish the match.
    ctx.is_bot = lambda _seat: False
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)


@pytest.mark.parametrize(
    "bots",
    [
        (True, False, True),
        (False, False, False),
    ],
)
async def test_lowest_seat_is_challenger_when_flags_agree(bots: tuple[bool, bool, bool]) -> None:
    game = _game(bots)
    await _until_stuck(
        game,
        [
            (1, "submit_action", {"action": "tax"}),
            (0, "challenge", {}),
            (2, "challenge", {}),
        ],
    )
    assert game.current_loser == 0, game.history


async def test_human_challenge_beats_lower_seat_bot() -> None:
    """Seat 0 (bot) and seat 2 (human) both challenge a truthful Tax.

    The comment on _pick_challenge says the lowest seat wins. Seat 0 must be
    the one who loses influence.
    """
    game = _game((True, False, False))
    await _until_stuck(
        game,
        [
            (1, "submit_action", {"action": "tax"}),
            (0, "challenge", {}),
            (2, "challenge", {}),
        ],
    )
    assert game.current_loser == 0, (
        f"challenger was seat {game.current_loser}, history={game.history}"
    )


@pytest.mark.parametrize(
    "bots",
    [
        (True, False, True),
        (False, False, False),
    ],
)
async def test_lowest_seat_is_blocker_when_flags_agree(bots: tuple[bool, bool, bool]) -> None:
    game = _game(bots)
    await _until_stuck(
        game,
        [
            (1, "submit_action", {"action": "foreign_aid"}),
            (0, "block_duke", {}),
            (2, "block_duke", {}),
        ],
    )
    assert game.current_blocker == 0, game.history


async def test_human_block_beats_lower_seat_bot() -> None:
    """Seat 0 (bot) and seat 2 (human) both block Foreign Aid.

    Lowest seat must be the blocker. A higher-seat human must not jump the queue.
    """
    game = _game((True, False, False))
    await _until_stuck(
        game,
        [
            (1, "submit_action", {"action": "foreign_aid"}),
            (0, "block_duke", {}),
            (2, "block_duke", {}),
        ],
    )
    assert game.current_blocker == 0, (
        f"blocker was seat {game.current_blocker}, history={game.history}"
    )
