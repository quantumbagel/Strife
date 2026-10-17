from __future__ import annotations

import random

from strife.engine.players import Player

# Kept off random.Random(match_seed). That generator is the game's stream.
_SEAT_SALT = "strife-seat-order"


def seating_rng(match_seed: int) -> random.Random:
    """Seat-order RNG, derived from the match seed but not that stream.

    The game is ``random.Random(match_seed)``. Drawing seats from that same
    generator repeats its first shuffle, so hidden setup follows join order.
    Resume and replay load the stored seats and only rebuild the game.
    """
    return random.Random(f"{_SEAT_SALT}:{match_seed}")


def order_players(
    players: list[Player],
    order: str,
    rng: random.Random,
    creator_id: int | None = None,
) -> list[Player]:
    ordered = list(players)
    if order == "random":
        rng.shuffle(ordered)
    elif order == "reversed":
        ordered.reverse()
    elif order == "creator_first":
        ordered.sort(key=lambda p: 0 if p.user_id == creator_id else 1)
    for idx, player in enumerate(ordered):
        player.seat = idx
    return ordered
