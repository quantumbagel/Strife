"""Run from the repo root: python -m scripts.bench_board_ai [--profile].

Time only choose_move on real games, not construction, move replay or profiling.
Cold batches clear any score cache before each position; warm batches reuse it.
"""

from __future__ import annotations

import argparse
import cProfile
import platform
import pstats
import random
from statistics import median
from time import perf_counter_ns

from strife.games.connectfour import bot as four
from strife.games.connectfour.game import ConnectFour
from strife.games.tictactoe import bot as three
from strife.games.tictactoe.game import TicTacToe

# Alternating drops (columns) or marks (row-major indices), before the bot acts.
# Include openings, quiet positions, wins, blocks, full columns and late games.
FOUR = (
    "",
    "3",
    "3224",
    "333333",
    "061625",
    "06162",
    "5024446046640",
    "25640501214450251541",
    "23554154630566301020424405056",
    "50244460466404562625005355620311131122",
)
THREE = ("", "4", "08", "041", "0314", "4018", "012435", "01243576")


def positions(cls, histories):
    games = []
    for seed, history in enumerate(histories):
        game = cls([], {}, random.Random(seed))
        game.bot_rng.seed(100 + seed)
        for index in map(int, history):
            if isinstance(game, ConnectFour):
                row = game.get_next_open_row(index)
                assert row is not None
                index += row * 7
            assert game.board[index] is None
            game.board[index] = game.current
            assert game._winning_line(game.current) is None, history
            game.current = 1 - game.current
        games.append(game)
    return games


def clear_scores(bot):
    # Also run unchanged against the original bots, which have no cache.
    for table in getattr(bot, "_SCORES", ()):
        table[:] = bytes(len(table))


def measure(bot, games, difficulty, repeat, cold=False):
    choose = bot.choose_move
    # Batch cheap calls to reduce clock noise. Report per sweep of all positions.
    loops = 1 if difficulty == "hard" else 100
    samples = []
    for trial in range(repeat + 1):
        elapsed = 0
        moves = []
        for game in games:
            if cold:
                clear_scores(bot)
            start = perf_counter_ns()
            for _ in range(loops):
                move = choose(game, difficulty, game.current)
            elapsed += perf_counter_ns() - start
            moves.append(move)
        if trial == 0:
            first = moves
        else:
            samples.append(elapsed / loops / 1e6)
    mode = "cold" if cold else "warm"
    print(f"  {difficulty:6} {mode}: {median(samples):9.4f} ms/sweep   {first}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--profile", action="store_true")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    print(platform.python_version(), platform.machine(), f"median of {args.repeat}")
    for cls, bot, histories in ((ConnectFour, four, FOUR), (TicTacToe, three, THREE)):
        print(cls.__name__, len(histories), "positions")
        for difficulty in ("easy", "medium", "hard"):
            measure(bot, positions(cls, histories), difficulty, args.repeat)
        if cls is TicTacToe:
            measure(bot, positions(cls, histories), "hard", args.repeat, cold=True)
        if args.profile:
            games = positions(cls, histories)
            clear_scores(bot)
            with cProfile.Profile() as profile:
                for game in games:
                    bot.choose_move(game, "hard", game.current)
            pstats.Stats(profile).strip_dirs().sort_stats("tottime").print_stats(10)


if __name__ == "__main__":
    main()
