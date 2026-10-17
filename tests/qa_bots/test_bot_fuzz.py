"""All-bot and mixed-seat fuzz: legal moves, invariants, secrets, replay."""

from __future__ import annotations

import asyncio
import copy
import logging
import random
import re
from dataclasses import dataclass, field

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.inputs import apply_bot_form, validate_bot_move
from strife.engine.log import LogEntryKind
from strife.engine.players import Player, Result
from strife.engine.replay import ReplayDivergence, run_replay
from strife.engine.testing import MockContext
from strife.games.chess.game import VARIANT_CHOICES, Chess
from strife.games.connectfour.game import ConnectFour
from strife.games.coup.game import Coup
from strife.games.liars_dice.game import LiarsDice
from strife.games.mafia.game import Mafia
from strife.games.spyfall.game import Spyfall
from strife.games.test.game import TestGame as APITestGame
from strife.games.tictactoe.game import TicTacToe
from strife.presentation.components import (
    ActionRow,
    Button,
    Container,
    DescribedSelect,
    LayoutView,
    Section,
    Select,
    TextDisplay,
)
from strife.presentation.emoji import EmojiResolver

pytestmark = pytest.mark.timeout(240)

ROOT = EmojiResolver(load_emoji_config(__import__("pathlib").Path("config/emoji.yaml")))
_STRIKE = re.compile(r"~~.*?~~")
_ROLES = ("Duke", "Assassin", "Captain", "Ambassador", "Contessa")
_TTT_LINES = (
    (0, 1, 2),
    (3, 4, 5),
    (6, 7, 8),
    (0, 3, 6),
    (1, 4, 7),
    (2, 5, 8),
    (0, 4, 8),
    (2, 4, 6),
)


@dataclass
class Case:
    name: str
    cls: type
    key: str
    n: int
    diffs: tuple[str, ...]
    settings: dict
    seed: int
    human_seats: tuple[int, ...] = ()
    notes: list[str] = field(default_factory=list)


def _players(case: Case) -> list[Player]:
    humans = set(case.human_seats)
    return [
        Player(
            seat,
            5000 + seat if seat in humans else None,
            f"P{seat}",
            is_bot=seat not in humans,
            bot_difficulty=case.diffs[seat % len(case.diffs)],
        )
        for seat in range(case.n)
    ]


def _bind(key: str) -> EmojiResolver:
    return ROOT.bind_game(key)


def _walk(node, acc: dict) -> None:
    if isinstance(node, TextDisplay):
        acc["texts"].append(node.markdown_content or "")
    elif isinstance(node, Button):
        acc["buttons"].append(node)
    elif isinstance(node, Select):
        acc["selects"].append(node)
    elif isinstance(node, ActionRow):
        acc["rows"].append(node)
        for item in node.items:
            _walk(item, acc)
    elif isinstance(node, DescribedSelect):
        if node.label:
            acc["texts"].append(node.label)
        if node.description:
            acc["texts"].append(node.description)
        _walk(node.select, acc)
    elif isinstance(node, (LayoutView, Container, Section)):
        for child in getattr(node, "children", ()):
            _walk(child, acc)
        accessory = getattr(node, "accessory", None)
        if accessory is not None:
            _walk(accessory, acc)


def _scan(view: LayoutView) -> dict:
    acc: dict = {"texts": [], "buttons": [], "selects": [], "rows": []}
    _walk(view, acc)
    return acc


def _limit_problems(view: LayoutView) -> list[str]:
    acc = _scan(view)
    problems = []
    blob = "\n".join(acc["texts"])
    if len(blob) > 4000:
        problems.append(f"view text {len(blob)} > 4000")
    for text in acc["texts"]:
        if len(text) > 4000:
            problems.append("TextDisplay > 4000")
    if acc["texts"] and not blob.strip():
        problems.append("public view has only empty text")
    for button in acc["buttons"]:
        label = button.label or ""
        if len(label) > 80:
            problems.append(f"button label {len(label)} > 80: {label[:40]!r}")
    for row in acc["rows"]:
        buttons = [item for item in row.items if isinstance(item, Button)]
        selects = [item for item in row.items if isinstance(item, Select)]
        if len(buttons) > 5:
            problems.append(f"{len(buttons)} buttons in one row")
        if buttons and selects:
            problems.append("row mixes buttons and selects")
        if len(selects) > 1:
            problems.append("row has more than one select")
    for select in acc["selects"]:
        if len(select.choices) > 25:
            problems.append(f"select {select.source} has {len(select.choices)} options")
        values = []
        for choice in select.choices:
            values.append(choice.value)
            if len(choice.label) > 100:
                problems.append(f"choice label > 100 ({select.source})")
            if len(choice.value) > 100:
                problems.append(f"choice value > 100 ({select.source})")
        if len(values) != len(set(values)):
            problems.append(f"duplicate select values on {select.source}")
    return problems


def _view_text(view: LayoutView) -> str:
    return "\n".join(_scan(view)["texts"])


def _install_guard(game, problems: list[str]) -> None:
    original = game.bot_move

    def _snap() -> object:
        if isinstance(game, (TicTacToe, ConnectFour)):
            return tuple(game.board)
        if isinstance(game, Chess):
            return game.board.fen()
        if isinstance(game, Coup):
            return (
                tuple((seat, tuple(game.hands.get(seat, []))) for seat in range(len(game.players))),
                tuple(game.deck),
                tuple(sorted(game.coins.items())),
                tuple(sorted(game.alive)),
                len(game.history),
            )
        if isinstance(game, LiarsDice):
            return (
                tuple(sorted(game.dice_counts.items())),
                tuple(sorted((seat, tuple(hand)) for seat, hand in game.hands.items())),
                game.current_bid,
            )
        if isinstance(game, Spyfall):
            return (game.location, game.spy, tuple(sorted(game.alive)), game.turn)
        if isinstance(game, Mafia):
            return (tuple(sorted(game.alive)), game.day, dict(game.role))
        return None

    async def _guard(request):
        before = _snap()
        try:
            move = await original(request)
        except Exception as exc:
            problems.append(f"bot_move raised {exc!r} seat={request.seat}")
            raise
        after = _snap()
        if before != after:
            problems.append(
                f"bot_move mutated state seat={request.seat} phase={getattr(game, 'state_phase', getattr(game, '_phase', ''))}"
            )
        try:
            checked = apply_bot_form(request, move)
            validate_bot_move(request, checked)
        except Exception as exc:
            problems.append(
                f"illegal bot move seat={request.seat} {move.source} {move.args}: {exc}"
            )
            raise
        return move

    game.bot_move = _guard


def _ttt_line(board, seat: int) -> bool:
    return any(all(board[i] == seat for i in line) for line in _TTT_LINES)


def _c4_line(board, seat: int) -> bool:
    for r in range(6):
        for c in range(4):
            if all(board[r * 7 + c + i] == seat for i in range(4)):
                return True
    for c in range(7):
        for r in range(3):
            if all(board[(r + i) * 7 + c] == seat for i in range(4)):
                return True
    for r in range(3):
        for c in range(4):
            if all(board[(r + i) * 7 + (c + i)] == seat for i in range(4)):
                return True
    for r in range(3, 6):
        for c in range(4):
            if all(board[(r - i) * 7 + (c + i)] == seat for i in range(4)):
                return True
    return False


def _floating(board) -> bool:
    for col in range(7):
        seen_empty = False
        for row in range(5, -1, -1):
            if board[row * 7 + col] is None:
                seen_empty = True
            elif seen_empty:
                return True
    return False


def _check_outcome(case: Case, game, outcome, ctx: MockContext) -> list[str]:
    problems = []
    seats = set(range(case.n))
    if set(outcome.results) != seats:
        problems.append(f"results {set(outcome.results)} != {seats}")
    if not outcome.description:
        problems.append("empty description")
    if any(result not in {Result.WIN, Result.LOSS, Result.DRAW} for result in outcome.results.values()):
        problems.append(f"bad results {outcome.results}")
    wins = [seat for seat, result in outcome.results.items() if result == Result.WIN]
    if isinstance(game, (TicTacToe, ConnectFour, Chess, Coup, LiarsDice)) and len(wins) > 1:
        problems.append(f"multiple winners {wins}")
    system = [move for move in ctx.recorded if move.kind == LogEntryKind.SYSTEM]
    if system:
        problems.append(f"{len(system)} system rows, first={system[0].source}")

    if isinstance(game, TicTacToe):
        board = game.board
        if len(wins) == 1:
            if not _ttt_line(board, wins[0]):
                problems.append(f"ttt winner {wins[0]} has no line {board}")
            if _ttt_line(board, 1 - wins[0]):
                problems.append("both ttt players have a line")
        else:
            if not all(cell is not None for cell in board):
                problems.append(f"ttt draw on a non-full board {board}")
            if any(_ttt_line(board, seat) for seat in (0, 1)):
                problems.append(f"ttt draw but a line exists {board}")
        if case.diffs == ("hard", "hard") and set(outcome.results.values()) != {Result.DRAW}:
            problems.append(f"hard vs hard was not a draw {outcome.results}")
        for seat, diff in enumerate(case.diffs):
            if diff == "hard" and outcome.results[seat] == Result.LOSS:
                problems.append(f"hard ttt seat {seat} lost {outcome.results}")

    if isinstance(game, ConnectFour):
        if _floating(game.board):
            problems.append("connect four piece is floating")
        if len(wins) == 1 and not _c4_line(game.board, wins[0]):
            problems.append(f"c4 winner {wins[0]} has no 4")
        if not wins and (
            not all(cell is not None for cell in game.board)
            or any(_c4_line(game.board, seat) for seat in (0, 1))
        ):
            problems.append("c4 draw is not a full board without a line")

    if isinstance(game, Coup):
        cards = (
            len(game.deck)
            + sum(len(hand) for hand in game.hands.values())
            + sum(len(shown) for shown in game.revealed.values())
        )
        if cards != 15:
            problems.append(f"coup card count {cards}")
        if any(coins < 0 for coins in game.coins.values()):
            problems.append(f"negative coins {game.coins}")
        for seat in range(case.n):
            hand = game.hands.get(seat, [])
            if seat in game.alive and not 1 <= len(hand) <= 2:
                problems.append(f"alive seat {seat} has {len(hand)} cards")
            if seat not in game.alive and hand:
                problems.append(f"dead seat {seat} still holds {hand}")
        if len(game.alive) != 1:
            problems.append(f"coup ended with alive={game.alive}")
        else:
            winner = next(iter(game.alive))
            if outcome.results.get(winner) != Result.WIN:
                problems.append(f"last alive {winner} did not win {outcome.results}")

    if isinstance(game, LiarsDice):
        if any(count < 0 for count in game.dice_counts.values()):
            problems.append(f"negative dice {game.dice_counts}")
        for seat, count in game.dice_counts.items():
            alive = seat in game.alive
            if alive != (count > 0):
                problems.append(f"seat {seat} alive={alive} dice={count}")
        wilds = game.settings.get("wild_ones", True)
        for move in ctx.recorded:
            if move.source != "challenge_resolve":
                continue
            hands = move.args.get("hands") or {}
            bid = move.args.get("bid") or [0, 0]
            bid_q, bid_v = int(bid[0]), int(bid[1])
            actual = 0
            for hand in hands.values():
                faces = [int(face) for face in hand]
                actual += faces.count(bid_v)
                if wilds and bid_v != 1:
                    actual += faces.count(1)
            if actual != move.args.get("actual_count"):
                problems.append(
                    f"liar count {move.args.get('actual_count')} != {actual}"
                )

    if isinstance(game, Spyfall):
        if game.location not in Spyfall.LOCATIONS:
            problems.append(f"bad location {game.location}")
        if len(Spyfall.LOCATIONS) > 25:
            problems.append(f"{len(Spyfall.LOCATIONS)} locations")
        faction = (outcome.summary or {}).get("winner_faction")
        for seat in range(case.n):
            expect = Result.WIN if (faction == "spy") == (seat == game.spy) else Result.LOSS
            if seat in game.forfeited:
                expect = Result.LOSS
            if outcome.results.get(seat) != expect:
                problems.append(
                    f"spyfall seat {seat} result {outcome.results.get(seat)} != {expect}"
                )

    if isinstance(game, Mafia):
        mafia_alive = sum(1 for seat in game.alive if game.role[seat] == "mafia")
        town_alive = sum(1 for seat in game.alive if game.role[seat] != "mafia")
        if mafia_alive == 0:
            expect = "town"
        elif mafia_alive >= town_alive:
            expect = "mafia"
        else:
            expect = None
        got = (outcome.summary or {}).get("winning_faction")
        if expect is None or got != expect:
            problems.append(
                f"mafia ended alive={sorted(game.alive)} roles={game.role} winner={got}"
            )
        for seat in range(case.n):
            mafia = game.role[seat] == "mafia"
            want = Result.WIN if (got == "mafia") == mafia else Result.LOSS
            if outcome.results.get(seat) != want:
                problems.append(f"mafia seat {seat} result mismatch")

    if isinstance(game, Chess):
        import chess

        result = game.board.outcome(claim_draw=True)
        if result is None:
            problems.append(f"chess ended on a non-terminal fen {game.board.fen()}")
        elif result.winner is None:
            if set(outcome.results.values()) != {Result.DRAW}:
                problems.append(f"chess draw board but {outcome.results}")
        else:
            winner = game.white_seat if result.winner == chess.WHITE else 1 - game.white_seat
            if outcome.results.get(winner) != Result.WIN:
                problems.append(f"chess winner seat {winner} != {outcome.results}")

    return problems


def _secrets(case: Case, game, ctx: MockContext) -> list[str]:
    problems = []
    public = [_view_text(view) for view in ctx.updates]
    private = [(seat, _view_text(view)) for seat, view in ctx.private]
    if isinstance(game, Coup):
        # Action claims ("claims **Duke**") are public. A leak is a roster
        # line that shows a living hand as a role title instead of `[Card]`.
        for blob in public:
            for line in blob.splitlines():
                if " · " not in line:
                    continue
                if "coins" not in line and "Exiled" not in line:
                    continue
                visible = _STRIKE.sub("", line)
                for role in _ROLES:
                    if role in visible:
                        problems.append(f"coup public hand line leaks {role}: {line}")
                        return problems
    if isinstance(game, LiarsDice):
        for blob in public:
            if "Your rolled hand" in blob:
                problems.append("liars public view contains a private hand")
                break
    if isinstance(game, Spyfall):
        for blob in public:
            if "Secret location:" in blob or f"**Location:** {game.location}" in blob:
                problems.append("spyfall public view names the secret location")
                break
        for seat, blob in private:
            if seat == game.spy and game.location in blob:
                problems.append(f"spy DM contains the location {game.location}")
            if seat != game.spy and "Secret location:" in blob and game.location not in blob:
                problems.append(f"villager {seat} DM is missing the location")
    if isinstance(game, Mafia):
        banned = (
            "**Mafia**",
            "**Doctor**",
            "**Detective**",
            "**Villager**",
            "is **MAFIA**",
            "is **TOWN**",
            "Mafia teammates",
        )
        for blob in public:
            hit = next((token for token in banned if token in blob), None)
            if hit:
                problems.append(f"mafia public view contains {hit}")
                break
        for seat, blob in private:
            if "Mafia teammates" in blob and game.role.get(seat) != "mafia":
                problems.append(f"seat {seat} ({game.role.get(seat)}) saw mafia teammates")
            if ("is **MAFIA**" in blob or "is **TOWN**" in blob) and game.role.get(seat) != "detective":
                problems.append(f"seat {seat} received a detective reveal")
    if isinstance(game, APITestGame):
        for blob in public:
            for secret in game.secrets.values():
                if f"## {secret}" in blob:
                    problems.append(f"test-game public view shows secret {secret}")
                    return problems
    return problems


def _limits(ctx: MockContext) -> list[str]:
    problems = []
    for view in list(ctx.updates) + [view for _seat, view in ctx.private]:
        problems.extend(_limit_problems(view))
        if problems:
            return problems
    return problems


def _fingerprint(game) -> object:
    if isinstance(game, TicTacToe):
        return (tuple(game.board), game.current)
    if isinstance(game, ConnectFour):
        return (tuple(game.board), game.current)
    if isinstance(game, Chess):
        return (game.board.fen(), game.current, tuple(round(c, 6) for c in game.clocks))
    if isinstance(game, Coup):
        return (
            tuple((s, tuple(game.hands.get(s, [])), tuple(game.revealed.get(s, []))) for s in range(len(game.players))),
            tuple(game.deck),
            tuple(sorted(game.coins.items())),
            tuple(sorted(game.alive)),
        )
    if isinstance(game, LiarsDice):
        return (tuple(sorted(game.dice_counts.items())), tuple(sorted(game.alive)), game.current)
    if isinstance(game, Spyfall):
        return (game.location, game.spy, tuple(sorted(game.alive)), list(game.history), game.turn)
    if isinstance(game, Mafia):
        return (dict(game.role), tuple(sorted(game.alive)), game.day, dict(game.death_reason))
    if isinstance(game, APITestGame):
        return (game.phase, dict(game.secrets), dict(game.phase2_votes))
    return None


async def _replay(case: Case, players: list[Player], moves, live_fp, outcome) -> list[str]:
    replay_players = [
        Player(p.seat, p.user_id, p.display_name, p.is_bot, p.bot_difficulty) for p in players
    ]
    replay = case.cls(replay_players, copy.deepcopy(case.settings), random.Random(case.seed))
    box: dict = {}
    play = replay.play

    async def _capture(ctx):
        box["outcome"] = await play(ctx)
        return box["outcome"]

    replay.play = _capture
    try:
        await run_replay(replay, moves, emoji=_bind(case.key), started_at=None)
    except ReplayDivergence as exc:
        return [f"replay diverged: {exc}"]
    problems = []
    if _fingerprint(replay) != live_fp:
        problems.append(f"replay state { _fingerprint(replay) } != live {live_fp}")
    got = box.get("outcome")
    if got is None:
        problems.append("replay produced no outcome")
    else:
        live_results = {seat: str(result) for seat, result in outcome.results.items()}
        replay_results = {seat: str(result) for seat, result in got.results.items()}
        if replay_results != live_results or got.description != outcome.description:
            problems.append(
                f"replay outcome {replay_results} {got.description!r} != {live_results} {outcome.description!r}"
            )
    return problems


async def _play(case: Case) -> list[str]:
    players = _players(case)
    game = case.cls(players, copy.deepcopy(case.settings), random.Random(case.seed))
    game.bot_rng = random.Random(case.seed + 17)
    problems: list[str] = []
    _install_guard(game, problems)
    ctx = MockContext(game, emoji=_bind(case.key))
    ctx._rng = random.Random(case.seed + 29)
    if case.human_seats:
        ctx.is_bot = lambda _seat: True
    try:
        outcome = await asyncio.wait_for(game.play(ctx), 25)
    except TimeoutError:
        return [f"HANG seed={case.seed} {case.name}"]
    except Exception as exc:
        return [f"crashed {type(exc).__name__}: {exc}"]
    problems.extend(_check_outcome(case, game, outcome, ctx))
    problems.extend(_secrets(case, game, ctx))
    problems.extend(_limits(ctx))
    if not problems:
        problems.extend(await _replay(case, players, list(ctx.recorded), _fingerprint(game), outcome))
    return [f"{case.name} seed={case.seed}: {item}" for item in problems]


def _assert(problems: list[str]) -> None:
    assert not problems, "\n".join(problems[:12])


async def _run(cases: list[Case]) -> None:
    logging.getLogger("strife.engine.testing").setLevel(logging.CRITICAL)
    found: list[str] = []
    for case in cases:
        found.extend(await _play(case))
    _assert(found)


def _pairs(diffs: tuple[str, ...], seeds: range) -> list[tuple[tuple[str, ...], int]]:
    return [((left, right), seed) for left in diffs for right in diffs for seed in seeds]


async def test_fuzz_tictactoe() -> None:
    cases = []
    for diffs, seed in _pairs(("easy", "medium", "hard"), range(12)):
        for first in ("random", "creator"):
            cases.append(
                Case(
                    f"ttt {diffs} {first}",
                    TicTacToe,
                    "tictactoe",
                    2,
                    diffs,
                    {"first_move": first},
                    seed,
                )
            )
    await _run(cases)


@pytest.mark.timeout(300)
async def test_fuzz_connect_four() -> None:
    cases = []
    for diffs, seed in _pairs(("easy", "medium"), range(8)):
        cases.append(Case(f"c4 {diffs}", ConnectFour, "connect_four", 2, diffs, {}, seed))
    for diffs, seed in _pairs(("hard",), range(2)):
        cases.append(Case(f"c4 {diffs}", ConnectFour, "connect_four", 2, diffs, {}, seed))
    for other in ("easy", "medium"):
        for seed in range(2):
            cases.append(
                Case(f"c4 hard-{other}", ConnectFour, "connect_four", 2, ("hard", other), {}, seed)
            )
            cases.append(
                Case(f"c4 {other}-hard", ConnectFour, "connect_four", 2, (other, "hard"), {}, seed)
            )
    await _run(cases)


@pytest.mark.timeout(600)
async def test_fuzz_coup_liars_spyfall_mafia() -> None:
    cases: list[Case] = []
    diffs = ("easy", "medium", "hard")
    for seed in range(8):
        for n, name in ((2, "coup2"), (6, "coup6")):
            seated = tuple(diffs[i % 3] for i in range(n))
            cases.append(Case(name, Coup, "coup", n, seated, {}, seed))
        cases.append(
            Case("coup-mixed", Coup, "coup", 4, diffs + ("easy",), {}, seed, human_seats=(0,))
        )
    for seed in range(3):
        for n in (2, 6):
            for dice in (2, 6):
                for wild in (True, False):
                    seated = tuple(diffs[i % 3] for i in range(n))
                    cases.append(
                        Case(
                            f"liars n={n} d={dice} wild={wild}",
                            LiarsDice,
                            "liars_dice",
                            n,
                            seated,
                            {"dice_count": dice, "wild_ones": wild},
                            seed,
                        )
                    )
        cases.append(
            Case(
                "liars-mixed",
                LiarsDice,
                "liars_dice",
                4,
                diffs + ("medium",),
                {"dice_count": 2, "wild_ones": False},
                seed,
                human_seats=(1,),
            )
        )
    for seed in range(4):
        for n in (3, 8):
            seated = tuple(diffs[i % 3] for i in range(n))
            cases.append(Case(f"spy {n}", Spyfall, "spyfall", n, seated, {}, seed))
        cases.append(
            Case("spy-mixed", Spyfall, "spyfall", 5, diffs + ("easy", "hard"), {}, seed, human_seats=(2,))
        )
    for seed in range(3):
        for n, settings in (
            (4, {"mafia_count": 1, "enable_doctor": False, "enable_detective": False}),
            (4, {"mafia_count": 4}),
            (7, {"mafia_count": 2}),
            (12, {"mafia_count": 4}),
            (12, {"mafia_count": 1, "enable_doctor": True, "enable_detective": True}),
        ):
            seated = tuple(diffs[i % 3] for i in range(n))
            cases.append(Case(f"mafia {n} {settings}", Mafia, "mafia", n, seated, settings, seed))
        cases.append(
            Case(
                "mafia-mixed",
                Mafia,
                "mafia",
                6,
                diffs * 2,
                {"mafia_count": 1},
                seed,
                human_seats=(0,),
            )
        )
    await _run(cases)


@pytest.mark.timeout(600)
async def test_fuzz_chess_and_api_test() -> None:
    import strife.games.chess.game as cg

    sleep = cg.asyncio.sleep
    render = cg.Chess.render

    async def _nosleep(*_args, **_kwargs):
        return None

    def _cheap(self, ctx, **kwargs):
        view = LayoutView()
        box = Container()
        box.add_text(TextDisplay("board"))
        view.add_container(box)
        return view

    cg.asyncio.sleep = _nosleep
    cg.Chess.render = _cheap
    try:
        cases = []
        for variant in VARIANT_CHOICES:
            for difficulty in ("random", "capture-priority"):
                cases.append(
                    Case(
                        f"chess {variant} {difficulty}",
                        Chess,
                        "chess",
                        2,
                        (difficulty, difficulty),
                        {"variant": variant},
                        2,
                    )
                )
                cases.append(
                    Case(
                        f"chess-mixed {variant} {difficulty}",
                        Chess,
                        "chess",
                        2,
                        (difficulty, "random"),
                        {"variant": variant},
                        5,
                        human_seats=(1,),
                    )
                )
        for n in (1, 4):
            for seed in range(6):
                cases.append(
                    Case(
                        f"apitest {n}",
                        APITestGame,
                        "test",
                        n,
                        ("easy",) * n,
                        {},
                        seed,
                    )
                )
        await _run(cases)
    finally:
        cg.asyncio.sleep = sleep
        cg.Chess.render = render
