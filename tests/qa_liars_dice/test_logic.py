"""Adversarial logic tests for Liar's Dice. No Discord."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.context import noop_turn_deadline
from strife.engine.inputs import apply_bot_form, make_bot_request, validate_bot_move
from strife.engine.log import LogEntryKind
from strife.engine.match_log import MatchLog
from strife.engine.players import Move, Player, Result
from strife.engine.replay import run_replay
from strife.games.liars_dice.bot import choose_move
from strife.games.liars_dice.game import LiarsDice
from strife.presentation.components import (
    ActionRow,
    Button,
    LayoutView,
    Select,
    TextDisplay,
)
from strife.presentation.emoji import EmojiResolver

ROOT = Path(__file__).resolve().parents[2]
FACES = "⚀⚁⚂⚃⚄⚅"
EMOJI = EmojiResolver(load_emoji_config(ROOT / "config" / "emoji.yaml")).bind_game(
    "liars_dice"
)


class SeqRng(random.Random):
    """First randint(0, n) picks the opening seat; later calls are dice in seat order."""

    def __init__(self, start_seat: int, rolls: list[int]) -> None:
        super().__init__(0)
        self.start_seat = start_seat
        self.rolls = list(rolls)
        self._opened = False

    def randint(self, a: int, b: int) -> int:  # noqa: N802
        if not self._opened and a == 0:
            self._opened = True
            return self.start_seat
        if self.rolls:
            return self.rolls.pop(0)
        return 1


def players(n: int, *, bots: str | None = None) -> list[Player]:
    out = []
    for seat in range(n):
        out.append(
            Player(
                seat=seat,
                user_id=1000 + seat,
                display_name=f"P{seat}",
                is_bot=bots is not None,
                bot_difficulty=bots,
            )
        )
    return out


def make_game(
    n: int,
    *,
    dice: int = 1,
    wild: bool = False,
    start: int = 0,
    rolls: list[int] | None = None,
    bots: str | None = None,
    seed: int = 0,
) -> LiarsDice:
    rng: random.Random
    if rolls is None:
        rng = random.Random(seed)
        # Consume the same opening-seat call the game will make, then rewind via a fresh rng.
        rng = random.Random(seed)
    else:
        rng = SeqRng(start, rolls)
    return LiarsDice(
        players(n, bots=bots),
        {"dice_count": dice, "wild_ones": wild},
        rng,
    )


def face_count(hands: dict, face: int, *, wild: bool) -> int:
    total = 0
    for dice in hands.values():
        total += list(dice).count(face)
        if wild and face != 1:
            total += list(dice).count(1)
    return total


def blobs(view: LayoutView) -> list[str]:
    found: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, TextDisplay):
            found.append(node.markdown_content)
            return
        for name in ("children", "items"):
            for child in getattr(node, name, []) or []:
                walk(child)

    walk(view)
    return found


def rows(view: LayoutView) -> list[ActionRow]:
    found: list[ActionRow] = []

    def walk(node: object) -> None:
        if isinstance(node, ActionRow):
            found.append(node)
            return
        for name in ("children", "items"):
            for child in getattr(node, name, []) or []:
                walk(child)

    walk(view)
    return found


def check_live_board(view: LayoutView) -> None:
    """Bidding boards may show the current bid face, not anyone's hidden hand."""
    for blob in blobs(view):
        if blob.startswith("**Players**") or "\n**Players**" in blob:
            leaked = [ch for ch in FACES if ch in blob]
            assert not leaked, f"live roster shows faces {leaked}: {blob}"
        assert blob.strip(), "empty text block on the live board"
    total = sum(len(blob) for blob in blobs(view))
    assert total <= 4000, f"live board text is {total} chars"
    for row in rows(view):
        buttons = [item for item in row.items if isinstance(item, Button)]
        selects = [item for item in row.items if isinstance(item, Select)]
        assert len(buttons) <= 5, row.items
        assert not (buttons and selects), "button and select share an action row"
        for button in buttons:
            assert len(button.label or "") <= 80, button.label
        for select in selects:
            assert len(select.choices) <= 25, len(select.choices)
            for choice in select.choices:
                assert len(choice.label) <= 100, choice.label
                assert len(choice.value) <= 100, choice.value
                assert choice.value, "empty select value"


class Drive:
    def __init__(self, game: LiarsDice, policy) -> None:
        self.game = game
        self.emoji = EMOJI
        self.policy = policy
        self.log = MatchLog()
        self.public: list[LayoutView] = []
        self.private: list[tuple[int, LayoutView]] = []
        self.queries: list[LayoutView] = []
        self.steps = 0
        self.max_steps = 800
        self.clocks = 0
        self.is_replay = False
        self.turn_timeout_seconds = None
        self.started_at = None

    def turn_deadline(self, seconds: float | None = None):
        self.clocks += 1
        return noop_turn_deadline(seconds)

    def is_bot(self, seat: int) -> bool:
        return self.game.players[seat].is_bot

    async def update(self, view: LayoutView) -> None:
        self.public.append(view)

    async def send_private(self, seat: int, view: LayoutView) -> None:
        self.private.append((seat, view))

    async def respond_query(self, view: LayoutView) -> None:
        self.queries.append(view)

    async def record_event(self, source: str, arguments: dict) -> None:
        self.log.event(source, arguments)

    async def request_input(self, view, *, actor, sources=None, **_kwargs) -> Move:
        self.steps += 1
        if self.steps > self.max_steps:
            raise AssertionError(
                f"game still prompting after {self.steps} inputs "
                f"(seat {actor}, bid {self.game.current_bid}, alive {sorted(self.game.alive)})"
            )
        self.public.append(view)
        check_live_board(view)
        move = self.policy(self, actor, view)
        if move.kind == LogEntryKind.SYSTEM or move.source in {"timeout", "forfeit"}:
            return self.log.system(
                move.source, dict(move.args), actor_seat=move.actor_seat
            )
        return self.log.record(move)

    async def request_inputs(self, *args, **kwargs):
        raise AssertionError("Liar's Dice should not ask for group input")


def bid(seat: int, quantity: int, value: int) -> Move:
    return Move(actor_seat=seat, source="bid", args={"quantity": quantity, "value": value})


def challenge(seat: int) -> Move:
    return Move(actor_seat=seat, source="challenge", args={})


def timeout(seat: int) -> Move:
    return Move(
        actor_seat=seat,
        source="timeout",
        args={},
        kind=LogEntryKind.SYSTEM,
    )


def events(drive: Drive, source: str) -> list[dict]:
    return [m.args for m in drive.log.entries if m.source == source and m.actor_seat is None]


def scripted(steps: list):
    queue = list(steps)

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if not queue:
            raise AssertionError(f"script ended while seat {actor} must act")
        step = queue.pop(0)
        return step(drive, actor, view)

    return policy


async def test_truthful_and_false_calls_match_wild_rules() -> None:
    # Wilds on: a 1 plus a 2 is two 2s. Exact bid is not a lie.
    game = make_game(2, wild=True, start=0, rolls=[1, 2])
    seen: list[int] = []

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        seen.append(actor)
        if len(seen) == 1:
            assert drive.game.hands == {0: [1], 1: [2]}
            return bid(actor, 2, 2)
        return challenge(actor)

    drive = Drive(game, policy)
    outcome = await game.play(drive)
    resolved = events(drive, "challenge_resolve")
    assert resolved[0]["actual_count"] == 2
    assert resolved[0]["is_liar"] is False
    assert resolved[0]["loser"] == 1
    assert outcome.results[0] == Result.WIN
    assert outcome.results[1] == Result.LOSS
    assert seen[0] == 0

    # Same hands, wilds off: only one real 2, so the bidder is the liar.
    game = make_game(2, wild=False, start=0, rolls=[1, 2])
    drive = Drive(game, policy)
    seen.clear()
    outcome = await game.play(drive)
    resolved = events(drive, "challenge_resolve")
    assert resolved[0]["actual_count"] == 1
    assert resolved[0]["is_liar"] is True
    assert resolved[0]["loser"] == 0
    assert outcome.results[1] == Result.WIN


async def test_ones_are_not_double_counted_and_cannot_be_bid_when_wild() -> None:
    game = make_game(2, dice=3, wild=True, start=0, rolls=[1, 1, 1, 2, 2, 2])
    phase = {"step": "illegal"}

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        text = "\n".join(blobs(view))
        if phase["step"] == "illegal":
            assert drive.game.hands == {0: [1, 1, 1], 1: [2, 2, 2]}
            values = next(
                item
                for row in rows(view)
                for item in row.items
                if isinstance(item, Select) and item.source == "value"
            )
            assert [c.value for c in values.choices] == ["2", "3", "4", "5", "6"]
            phase["step"] = "fix"
            return bid(actor, 1, 1)
        if phase["step"] == "fix":
            assert "must be one of" in text
            phase["step"] = "call"
            return bid(actor, 3, 2)
        if phase["step"] == "call":
            phase["step"] = "later"
            return challenge(actor)
        if drive.game.current_bid is None:
            return bid(actor, 1, 2)
        return challenge(actor)

    drive = Drive(game, policy)
    outcome = await game.play(drive)
    assert phase["step"] == "later"
    resolved = events(drive, "challenge_resolve")[0]
    # Three wilds plus three natural 2s. A 1 is not counted twice.
    assert resolved["actual_count"] == 6
    assert resolved["is_liar"] is False
    assert resolved["loser"] == 1
    assert outcome.results[0] == Result.WIN


async def test_raise_rules_and_illegal_clicks_keep_the_turn() -> None:
    game = make_game(2, dice=2, wild=False, start=0, rolls=[3, 3, 4, 4])
    phases: list[str] = []
    clocks: dict[str, int] = {}

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        text = "\n".join(blobs(view))
        if "call" in phases:
            if drive.game.current_bid is None:
                return bid(actor, 1, 6)
            return challenge(actor)
        if "between 1 and" in text:
            phases.append("call")
            clocks[phases[-1]] = drive.clocks
            return challenge(actor)
        if drive.game.current_bid is None:
            phases.append("open")
            clocks[phases[-1]] = drive.clocks
            return bid(actor, 1, 4)
        if drive.game.current_bid == (1, 4) and "higher" not in text:
            phases.append("bad-face")
            clocks[phases[-1]] = drive.clocks
            return bid(actor, 1, 3)
        if "higher" in text and drive.game.current_bid == (1, 4):
            phases.append("raise-face")
            clocks[phases[-1]] = drive.clocks
            return bid(actor, 1, 5)
        if drive.game.current_bid == (1, 5):
            phases.append("raise-qty")
            clocks[phases[-1]] = drive.clocks
            return bid(actor, 2, 2)
        if drive.game.current_bid == (2, 2):
            phases.append("too-many")
            clocks[phases[-1]] = drive.clocks
            return bid(actor, 9, 6)
        raise AssertionError(f"unexpected prompt {text!r} bid={drive.game.current_bid}")

    drive = Drive(game, policy)
    await game.play(drive)
    assert phases == ["open", "bad-face", "raise-face", "raise-qty", "too-many", "call"]
    bid_events = events(drive, "bid")
    assert [(e["quantity"], e["value"]) for e in bid_events[:3]] == [
        (1, 4),
        (1, 5),
        (2, 2),
    ]
    # Rejected clicks stay inside the same turn deadline.
    assert clocks["bad-face"] == clocks["raise-face"]
    assert clocks["too-many"] == clocks["call"]
    assert clocks["open"] < clocks["bad-face"] < clocks["raise-qty"]


async def test_malformed_bid_args_keep_the_same_player() -> None:
    game = make_game(2, dice=1, wild=False, start=0, rolls=[3, 4])
    actors: list[int] = []

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        actors.append(actor)
        text = "\n".join(blobs(view))
        if len(actors) == 1:
            return Move(actor_seat=actor, source="bid", args={})
        if len(actors) == 2:
            assert actor == actors[0]
            assert "Choose both" in text
            return Move(
                actor_seat=actor, source="bid", args={"quantity": "nope", "value": "3"}
            )
        if len(actors) == 3:
            assert actor == actors[0]
            assert "Choose both" in text
            return Move(
                actor_seat=actor, source="bid", args={"quantity": "1", "value": "3"}
            )
        return challenge(actor)

    drive = Drive(game, policy)
    await game.play(drive)
    assert actors[0] == actors[1] == actors[2] == 0
    assert events(drive, "bid")[0] == {"player": 0, "quantity": 1, "value": 3}


async def test_loser_of_the_die_starts_the_next_round() -> None:
    # Seat 0 bids three 1s but only two exist. Seat 0 loses a die and must open again.
    game = make_game(2, dice=2, wild=False, start=0, rolls=[1, 1, 2, 2, 6, 6, 5])
    actors: list[int] = []

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        actors.append(actor)
        if len(actors) == 1:
            return bid(actor, 3, 1)
        if len(actors) == 2:
            return challenge(actor)
        if len(actors) == 3:
            assert drive.game.current_bid is None
            assert drive.game.dice_counts[0] == 1
            assert drive.game.dice_counts[1] == 2
            return bid(actor, 1, 6)
        if drive.game.current_bid is None:
            return bid(actor, 1, 6)
        return challenge(actor)

    drive = Drive(game, policy)
    await game.play(drive)
    assert actors[0] == 0
    assert actors[1] == 1
    assert actors[2] == 0

    # Truthful bid: the challenger loses a die and opens the next round.
    game = make_game(2, dice=2, wild=False, start=0, rolls=[1, 1, 2, 2, 6, 5, 4])
    actors.clear()

    def policy2(drive: Drive, actor: int, view: LayoutView) -> Move:
        actors.append(actor)
        if len(actors) == 1:
            return bid(actor, 2, 1)
        if len(actors) == 2:
            return challenge(actor)
        if len(actors) == 3:
            assert drive.game.current_bid is None
            assert drive.game.dice_counts[1] == 1
            assert actor == 1
            return bid(actor, 1, 6)
        if drive.game.current_bid is None:
            return bid(actor, 1, 6)
        return challenge(actor)

    drive = Drive(game, policy2)
    await game.play(drive)
    assert actors[2] == 1


async def test_eliminated_challenger_passes_the_next_round_to_the_following_seat() -> None:
    game = make_game(3, dice=1, wild=False, start=0, rolls=[6, 6, 6, 1, 1])
    actors: list[int] = []

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        actors.append(actor)
        if drive.game.current_bid is None:
            return bid(actor, 1, 6)
        return challenge(actor)

    drive = Drive(game, policy)
    outcome = await game.play(drive)
    # Seat 1 calls a true one-six and is eliminated. Seat 2 opens.
    assert actors[:3] == [0, 1, 2]
    assert 1 not in drive.game.alive
    assert outcome.results[0] == Result.WIN or outcome.results[2] == Result.WIN
    assert outcome.results[1] == Result.LOSS


async def test_max_bid_disables_submit_and_quantity_menu_stays_within_25() -> None:
    game = make_game(2, dice=1, wild=False, start=0, rolls=[4, 5])

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if drive.game.current_bid is None:
            return bid(actor, 2, 6)
        buttons = [item for row in rows(view) for item in row.items if isinstance(item, Button)]
        by_source = {b.source: b for b in buttons}
        assert by_source["bid"].disabled
        assert not by_source["challenge"].disabled
        assert "Max bid" in "\n".join(blobs(view))
        return challenge(actor)

    drive = Drive(game, policy)
    await game.play(drive)

    wide = make_game(6, dice=6, wild=True, start=0, rolls=[2] * 36)
    captured: list[list[str]] = []

    def grab(drive: Drive, actor: int, view: LayoutView) -> Move:
        quantities = [
            item
            for row in rows(view)
            for item in row.items
            if isinstance(item, Select) and item.source == "quantity"
        ]
        assert len(quantities) == 1
        values = [c.value for c in quantities[0].choices]
        captured.append(values)
        assert len(values) <= 25
        assert values[0] == "1"
        return bid(actor, 1, 2)

    drive = Drive(wide, grab)
    # Stop after the opening bid is accepted by challenging immediately after.
    stage = {"n": 0}

    def two_step(drive: Drive, actor: int, view: LayoutView) -> Move:
        stage["n"] += 1
        if stage["n"] == 1:
            return grab(drive, actor, view)
        if drive.game.current_bid is None:
            return bid(actor, 1, 2)
        return challenge(actor)

    drive.policy = two_step
    await wide.play(drive)
    # 36 legal opening quantities: the first page is 1-23 plus a page turn to
    # the rest (tests/qa_liars_dice/test_regressions.py walks to 36).
    assert captured[0] == [str(n) for n in range(1, 24)] + ["page:1"]


async def test_hidden_hands_stay_off_the_live_board_and_peek_is_per_seat() -> None:
    game = make_game(3, dice=2, wild=False, start=0, rolls=[1, 1, 2, 2, 3, 3])

    async def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if drive.game.current_bid is None and not drive.private:
            raise AssertionError("opening bid was requested before private hands were sent")
        if drive.game.current_bid is None and len(drive.private) == len(drive.game.alive):
            for blob in blobs(view):
                assert not any(ch in blob for ch in FACES), blob
            owners = {seat for seat, _ in drive.private}
            assert owners == {0, 1, 2}
            for seat, priv in drive.private:
                text = "\n".join(blobs(priv))
                own = drive.game.hands[seat]
                for face, glyph in enumerate(FACES, start=1):
                    if face in own:
                        assert glyph in text
                    else:
                        assert glyph not in text, (seat, text)
            for seat in (0, 1, 2):
                drive.queries.clear()
                handled = await drive.game.handle_query(seat, "peek", drive)
                assert handled is True
                peeked = "\n".join(blobs(drive.queries[-1]))
                for face, glyph in enumerate(FACES, start=1):
                    if face in drive.game.hands[seat]:
                        assert glyph in peeked
                    else:
                        assert glyph not in peeked
            return bid(actor, 1, 6)
        if drive.game.current_bid is None:
            return bid(actor, 1, 6)
        return challenge(actor)

    # policy is async; Drive expects a sync return. Call the async body via a wrapper.
    holder: dict = {}

    def sync_policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        raise AssertionError("replaced")

    drive = Drive(game, sync_policy)

    async def request_input(view, *, actor, sources=None, **kwargs):
        drive.steps += 1
        drive.public.append(view)
        check_live_board(view)
        move = await policy(drive, actor, view)
        return drive.log.record(move)

    drive.request_input = request_input  # type: ignore[method-assign]
    await game.play(drive)
    assert events(drive, "challenge_resolve")


async def test_timeout_opens_or_calls_liar_and_voids_when_the_bidder_already_left() -> None:
    game = make_game(2, dice=1, wild=True, start=0, rolls=[4, 5, 6, 6])
    actors: list[int] = []

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        actors.append(actor)
        if len(actors) == 1:
            return timeout(actor)
        if drive.game.current_bid == (1, 2):
            return challenge(actor)
        return challenge(actor)

    drive = Drive(game, policy)
    await game.play(drive)
    assert events(drive, "bid")[0] == {"player": 0, "quantity": 1, "value": 2}

    # Bidder leaves, then the waiting player times out: the round is voided.
    game = make_game(3, dice=1, wild=False, start=0, rolls=[6, 6, 6, 1, 1, 1])
    dice_before: dict[int, int] = {}

    def policy2(drive: Drive, actor: int, view: LayoutView) -> Move:
        if drive.game.current_bid is None and not dice_before:
            return bid(actor, 2, 6)
        if (
            drive.game.current_bid is not None
            and drive.game.last_bidder in drive.game.alive
            and not dice_before
        ):
            drive.game.remove_player(drive.game.last_bidder)
            dice_before.update(drive.game.dice_counts)
            return timeout(actor)
        if drive.game.current_bid is None:
            return bid(actor, 1, 6)
        return challenge(actor)

    drive = Drive(game, policy2)
    await game.play(drive)
    event_rows = [row for row in drive.log.entries if row.actor_seat is None]
    assert [row.source for row in event_rows[:3]] == ["round_start", "bid", "round_start"]
    assert event_rows[1].args == {"player": 0, "quantity": 2, "value": 6}
    assert event_rows[2].args["dice_counts"] == {1: 1, 2: 1}


async def test_call_liar_after_the_bidder_leaves_does_not_spin() -> None:
    """The outer loop voids a round whose bidder has left. Call Liar must do the same."""
    game = make_game(3, dice=1, wild=False, start=0, rolls=[6, 6, 6])
    state = {"removed": False, "stuck": 0, "bidder": None}

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        game_ = drive.game
        if (
            state["removed"]
            and game_.current_bid is not None
            and game_.last_bidder not in game_.alive
        ):
            state["stuck"] += 1
            buttons = [
                item
                for row in rows(view)
                for item in row.items
                if isinstance(item, Button) and item.source == "challenge"
            ]
            quantities = [
                item
                for row in rows(view)
                for item in row.items
                if isinstance(item, Select) and item.source == "quantity"
            ]
            if state["stuck"] > 2:
                raise AssertionError(
                    "Call Liar after the bidder left is ignored and the seat is prompted again "
                    f"(prompts={state['stuck']}, bid={game_.current_bid}, "
                    f"alive={sorted(game_.alive)}, "
                    f"challenge_disabled={buttons[0].disabled if buttons else None}, "
                    f"quantity_menus={len(quantities)}, "
                    f"lead={blobs(view)[:1]})"
                )
            return challenge(actor)
        if game_.current_bid is None:
            state["bidder"] = actor
            return bid(actor, game_._total_alive_dice(), 6)
        if not state["removed"]:
            state["bidder"] = game_.last_bidder
            game_.remove_player(game_.last_bidder)
            state["removed"] = True
            return challenge(actor)
        return challenge(actor)

    drive = Drive(game, policy)
    await game.play(drive)
    assert state["stuck"] <= 1


async def test_leaving_player_does_not_turn_a_true_bid_into_a_lie() -> None:
    # Three 6s. Seat 0 bids three 6s. Seat 2 leaves. Seat 1 calls liar.
    # The rolled 6s still existed when the bid was made.
    game = make_game(3, dice=1, wild=False, start=0, rolls=[6, 6, 6])

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if drive.game.current_bid is None:
            assert drive.game.hands == {0: [6], 1: [6], 2: [6]}
            return bid(actor, 3, 6)
        drive.game.remove_player(2)
        return challenge(actor)

    drive = Drive(game, policy)
    outcome = await game.play(drive)
    resolved = events(drive, "challenge_resolve")[0]
    shown = sorted(int(seat) for seat in resolved["hands"])
    assert (
        resolved["actual_count"],
        resolved["is_liar"],
        resolved["loser"],
        shown,
        outcome.results[0],
        outcome.results[1],
    ) == (3, False, 1, [0, 1, 2], Result.WIN, Result.LOSS), resolved


async def test_replay_of_a_short_match_matches_the_log() -> None:
    rolls = [1, 2]
    game = make_game(2, wild=False, start=0, rolls=list(rolls))

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if drive.game.current_bid is None:
            return bid(actor, 1, 1)
        return challenge(actor)

    drive = Drive(game, policy)
    outcome = await game.play(drive)
    assert outcome.results[0] == Result.WIN
    replay_game = make_game(2, wild=False, start=0, rolls=list(rolls))
    frames = await run_replay(replay_game, drive.log.entries, emoji=EMOJI, started_at=None)
    assert frames
    # Post-game replay is allowed to show hands. The live boards must not.
    assert any(any(ch in "\n".join(blobs(frame.view)) for ch in FACES) for frame in frames)


def test_host_ended_forfeit_with_several_players_left_has_one_winner() -> None:
    """The most dice wins; a tie goes to the lowest seat. Everyone else loses."""
    game = make_game(4, dice=3)
    game.dice_counts = {0: 3, 1: 2, 2: 3, 3: 1}
    game.alive = {0, 1, 2}
    outcome = game.forfeit_end_outcome(1, "forfeit")
    assert outcome.results == {
        0: Result.WIN,
        1: Result.LOSS,
        2: Result.LOSS,
        3: Result.LOSS,
    }
    assert outcome.summary["winner"] == 0
    game.dice_counts[2] = 4
    assert game.forfeit_end_outcome(1, "forfeit").summary["winner"] == 2
    # Only one other player is left: the default outcome already names one winner.
    game.alive = {0, 1}
    duel = game.forfeit_end_outcome(1, "forfeit")
    assert duel.results[0] == Result.WIN
    assert [seat for seat, result in duel.results.items() if result == Result.WIN] == [0]


def test_bots_only_return_legal_moves_from_random_states() -> None:
    rng = random.Random(0)
    illegal: list[str] = []
    for _ in range(600):
        n = rng.randint(2, 6)
        dice = rng.randint(1, 6)
        wild = rng.choice((True, False))
        game = LiarsDice(
            players(n, bots="hard"),
            {"dice_count": dice, "wild_ones": wild},
            random.Random(rng.randrange(1_000_000)),
        )
        game.alive = set(range(n))
        game.hands = {
            seat: sorted(rng.randint(1, 6) for _ in range(dice)) for seat in game.alive
        }
        game.dice_counts = {seat: dice for seat in range(n)}
        if rng.random() < 0.8:
            total = n * dice
            quantity = rng.randint(1, total)
            faces = game._legal_face_values()
            game.current_bid = (quantity, rng.choice(faces))
            game.last_bidder = rng.randrange(n)
            options = [seat for seat in range(n) if seat != game.last_bidder]
            seat = rng.choice(options)
        else:
            game.current_bid = None
            game.last_bidder = None
            seat = rng.randrange(n)
        game.current = seat
        game.bot_rng.seed(rng.randrange(1_000_000))
        difficulty = rng.choice(("easy", "medium", "hard"))
        move = choose_move(game, difficulty, seat)
        view = game._round_view(Drive(game, lambda *a: challenge(0)), lead="x")
        request = make_bot_request(game.players, view, seat, sources={"bid", "challenge"})
        try:
            checked = apply_bot_form(request, move)
            validate_bot_move(request, checked)
        except Exception as exc:  # noqa: BLE001
            illegal.append(f"{difficulty} form {move} at bid={game.current_bid}: {exc}")
            continue
        if checked.source == "challenge":
            if game.current_bid is None or game.last_bidder not in game.alive:
                illegal.append(f"{difficulty} challenged with bid={game.current_bid}")
            continue
        quantity = int(checked.args["quantity"])
        value = int(checked.args["value"])
        ok, reason = game._validate_bid(quantity, value)
        if not ok:
            illegal.append(
                f"{difficulty} illegal bid {quantity}x{value} "
                f"over {game.current_bid} wild={wild}: {reason}"
            )
    assert not illegal, "\n".join(illegal[:12])


async def test_bot_games_finish_with_one_winner() -> None:
    for difficulty in ("easy", "medium", "hard"):
        for seed in range(4):
            for n, dice, wild in ((2, 2, True), (3, 2, False), (4, 1, True)):
                game = LiarsDice(
                    players(n, bots=difficulty),
                    {"dice_count": dice, "wild_ones": wild},
                    random.Random(seed + n * 17 + dice),
                )
                game.bot_rng.seed(seed * 100 + n * 10 + dice)

                def policy(
                    drive: Drive,
                    actor: int,
                    view: LayoutView,
                    difficulty: str = difficulty,
                ) -> Move:
                    move = choose_move(drive.game, difficulty, actor)
                    view_req = make_bot_request(
                        drive.game.players, view, actor, sources={"bid", "challenge"}
                    )
                    move = apply_bot_form(view_req, move)
                    validate_bot_move(view_req, move)
                    return move

                drive = Drive(game, policy)
                outcome = await game.play(drive)
                wins = [seat for seat, result in outcome.results.items() if result == Result.WIN]
                assert wins == [next(iter(game.alive))], (difficulty, seed, outcome.results)
                assert all(game.dice_counts[seat] >= 0 for seat in game.dice_counts)
                for row in drive.log.entries:
                    if row.source != "challenge_resolve":
                        continue
                    hands = {int(k): list(v) for k, v in row.args["hands"].items()}
                    face = int(row.args["bid"][1])
                    assert row.args["actual_count"] == face_count(hands, face, wild=wild)


async def test_random_games_keep_invariants() -> None:
    rng = random.Random(7)

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        game = drive.game
        roll = rng.random()
        if game.current_bid is None:
            if roll < 0.05:
                return bid(actor, 0, 1)
            total = game._total_alive_dice()
            return bid(actor, rng.randint(1, total), rng.choice(game._legal_face_values()))
        if roll < 0.15:
            return bid(actor, game.current_bid[0], game.current_bid[1])
        if roll < 0.22 and game.last_bidder is not None:
            victims = [
                seat
                for seat in game.alive
                if seat != actor and seat != game.last_bidder
            ]
            if victims:
                victim = rng.choice(victims)
                remaining = game._total_alive_dice() - game.dice_counts[victim]
                if game.current_bid[0] <= remaining:
                    game.remove_player(victim)
        if roll < 0.7 or game._is_max_bid():
            return challenge(actor)
        qty, face = game.current_bid
        if face < 6 and rng.random() < 0.5:
            return bid(actor, qty, face + 1)
        if qty < game._total_alive_dice():
            return bid(actor, qty + 1, rng.choice(game._legal_face_values()))
        return challenge(actor)

    for seed in range(12):
        rng.seed(seed)
        n = rng.choice((2, 3, 4))
        game = LiarsDice(
            players(n),
            {"dice_count": rng.choice((1, 2, 5)), "wild_ones": rng.choice((True, False))},
            random.Random(seed),
        )
        drive = Drive(game, policy)
        outcome = await game.play(drive)
        wins = [s for s, r in outcome.results.items() if r == Result.WIN]
        assert len(wins) == 1
        assert wins[0] in game.alive
        assert len(game.alive) == 1
        assert all(count >= 0 for count in game.dice_counts.values())
        previous = None
        for row in drive.log.entries:
            if row.source == "bid" and row.actor_seat is None:
                current = (row.args["quantity"], row.args["value"])
                if previous is not None:
                    assert current[0] > previous[0] or (
                        current[0] == previous[0] and current[1] > previous[1]
                    )
                previous = current
            elif row.source == "round_start":
                previous = None


async def test_full_table_text_stays_under_discords_component_limit() -> None:
    """6 players, 6 dice, custom die emoji the length Discord assigns after sync."""
    import strife.engine.players as players_mod

    from strife.engine.players import GameOutcome
    from strife.presentation.compiler import Compiler, LayoutError
    from strife.presentation.mentions import format_discord_mention
    from strife.routing.cache import InMemoryPayloadCache
    from strife.routing.custom_id import CustomIdEncoder

    previous = players_mod._mention_formatter
    players_mod._mention_formatter = format_discord_mention

    class SyncedDice:
        """Base chrome stays real; die/game art uses a 19-digit custom emoji id."""

        def get(self, name: str, *, base: bool = False) -> str:
            if name == "game" or name.startswith("die_"):
                stem = name if name.startswith("liars_dice_") else f"liars_dice_{name}"
                return f"<:{stem}:1234567890123456789>"
            return EMOJI.get(name, base=base)

    try:
        roster = [
            Player(
                seat=0,
                user_id=10**18 + 7,
                display_name="H" * 32,
                is_bot=False,
            )
        ]
        roster.extend(
            Player(
                seat=seat,
                user_id=None,
                display_name=f"Bot-medium-{seat}",
                is_bot=True,
                bot_difficulty="medium",
            )
            for seat in range(1, 6)
        )
        game = LiarsDice(roster, {"dice_count": 6, "wild_ones": True}, random.Random(0))
        game.alive = set(range(6))
        game.hands = {seat: [1, 2, 3, 4, 5, 6] for seat in range(6)}
        game.dice_counts = {seat: 6 for seat in range(6)}
        game.current = 0
        game.current_bid = (12, 6)
        game.last_bidder = 5
        game.last_reveal = {
            "hands": {seat: [1, 2, 3, 4, 5, 6] for seat in range(6)},
            "bid": (10, 6),
            "actual_count": 12,
        }
        game.history = [
            (
                f"{game.players[seat % 6].mention} called liar on "
                f"{game.players[(seat + 1) % 6].mention}'s bid of 36x6. Actual: 36."
            )
            for seat in range(10)
        ]
        ctx = Drive(game, lambda *a: challenge(0))
        ctx.emoji = SyncedDice()  # type: ignore[assignment]
        live = game._round_view(
            ctx, lead=game._action_status(ctx, 0), prefix_emoji="loading"
        )
        outcome = GameOutcome(
            results={seat: Result.LOSS for seat in range(6)},
            summary={"winner": 0},
            description="done",
            player_descriptions={seat: "Eliminated" for seat in range(6)},
        )

        final = await game.final_view(ctx, outcome)
        assert final is not None
        encoder = CustomIdEncoder(InMemoryPayloadCache(), signing_key=b"qa-liars-dice")
        compiler = Compiler(EMOJI, encoder)
        for label, view in (("bidding", live), ("final", final)):
            try:
                compiler.compile(view, resource_id=1, prefix="g_move:")
            except LayoutError as exc:
                total = sum(len(blob) for blob in blobs(view))
                raise AssertionError(f"{label} board failed to compile ({total} chars): {exc}") from exc
    finally:
        players_mod._mention_formatter = previous
