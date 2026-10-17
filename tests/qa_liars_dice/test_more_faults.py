"""More Liar's Dice faults: bidder-left, dropped dice, replay frame, crashes."""

from __future__ import annotations

import random

from strife.engine.log import LogEntryKind
from strife.engine.players import Move, Result
from strife.engine.replay import run_replay
from strife.engine.seat_events import apply_seat_event
from strife.games.liars_dice.bot import choose_move
from strife.presentation.components import Button, LayoutView, Select

from tests.qa_liars_dice.test_logic import (
    FACES,
    Drive,
    bid,
    blobs,
    challenge,
    events,
    make_game,
    rows,
)


def _forfeit(seat: int) -> Move:
    return Move(
        actor_seat=seat,
        source="forfeit",
        args={"reason": "forfeit", "removed": True},
        kind=LogEntryKind.SYSTEM,
    )


def _engine_remove(game, seat: int) -> None:
    """Match the host: ``apply_seat_event`` drops the seat before the next move."""
    apply_seat_event(game, _forfeit(seat))


def _challenge_button(view: LayoutView) -> Button | None:
    for row in rows(view):
        for item in row.items:
            if isinstance(item, Button) and item.source == "challenge":
                return item
    return None


async def test_two_players_call_liar_when_the_bidder_has_left_awards_the_match() -> None:
    """Opponent quit after bidding. Call Liar must end the match for the player who stayed."""
    game = make_game(2, dice=2, wild=False, start=0, rolls=[3, 3, 4, 4])
    prompts: list[int] = []

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        prompts.append(actor)
        if drive.game.current_bid is None:
            return bid(actor, 1, 3)
        if drive.game.last_bidder in drive.game.alive:
            _engine_remove(drive.game, drive.game.last_bidder)
        button = _challenge_button(view)
        if len(prompts) > 4:
            raise AssertionError(
                "Call Liar did not end the 2-player match after the bidder left "
                f"(prompts={prompts}, bid={drive.game.current_bid}, "
                f"alive={sorted(drive.game.alive)}, "
                f"challenge_disabled={button.disabled if button else None}, "
                f"lead={blobs(view)[:1]})"
            )
        return challenge(actor)

    drive = Drive(game, policy)
    drive.max_steps = 8
    outcome = await game.play(drive)
    assert outcome.results[0] == Result.LOSS
    assert outcome.results[1] == Result.WIN
    assert not events(drive, "challenge_resolve")


async def test_medium_bot_challenges_forever_after_the_bidder_leaves() -> None:
    game = make_game(3, dice=1, wild=True, start=0, rolls=[6, 6, 6], bots="medium")
    seen: list[tuple[int, str]] = []

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if drive.game.current_bid is None:
            return bid(actor, drive.game._total_alive_dice(), 6)
        if drive.game.last_bidder in drive.game.alive:
            _engine_remove(drive.game, int(drive.game.last_bidder))
        move = choose_move(drive.game, "medium", actor)
        seen.append((actor, move.source))
        if len(seen) > 6:
            raise AssertionError(
                "medium bot never stops calling liar after the bidder left "
                f"(moves={seen}, bid={drive.game.current_bid}, "
                f"alive={sorted(drive.game.alive)}, "
                f"logged_challenges="
                f"{sum(1 for row in drive.log.entries if row.source == 'challenge')})"
            )
        return move

    drive = Drive(game, policy)
    drive.max_steps = 12
    await game.play(drive)
    assert events(drive, "challenge_resolve") or len(drive.game.alive) == 1


async def test_replacement_bid_after_the_bidder_leaves_rerolls_the_round() -> None:
    """Timeout already voids this round. A new bid must not keep the quitter's dice out."""
    game = make_game(3, dice=1, wild=False, start=0, rolls=[6, 5, 4, 1, 1, 1])
    removed = {"done": False}

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if drive.game.current_bid is None and not removed["done"]:
            return bid(actor, 1, 6)
        if not removed["done"]:
            bidder = int(drive.game.last_bidder)
            _engine_remove(drive.game, bidder)
            removed["done"] = True
            # 2×2 raises 1×6 and still fits the dice left at the table.
            return bid(actor, 2, 2)
        if drive.game.current_bid is None:
            return bid(actor, 1, 1)
        return challenge(actor)

    drive = Drive(game, policy)
    drive.max_steps = 20
    await game.play(drive)
    sources = [row.source for row in drive.log.entries if row.actor_seat is None]
    assert sources[:3] == ["round_start", "bid", "round_start"], sources[:6]
    assert not any(
        row.source == "bid" and row.args.get("quantity") == 2 and row.args.get("value") == 2
        for row in drive.log.entries
        if row.actor_seat is None
    )


async def test_forfeit_of_the_player_to_act_keeps_their_dice_in_the_bid() -> None:
    """Seat 1 quits on their turn. Seat 2's Call Liar still counts the die seat 1 rolled."""
    game = make_game(3, dice=1, wild=False, start=0, rolls=[6, 6, 6])
    phase = {"step": "open"}

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if phase["step"] == "open":
            phase["step"] = "forfeit"
            assert drive.game.hands == {0: [6], 1: [6], 2: [6]}
            return bid(actor, 3, 6)
        if phase["step"] == "forfeit":
            phase["step"] = "call"
            move = _forfeit(actor)
            apply_seat_event(drive.game, move)
            return move
        return challenge(actor)

    drive = Drive(game, policy)
    outcome = await game.play(drive)
    resolved = events(drive, "challenge_resolve")[0]
    assert resolved["actual_count"] == 3, resolved
    assert resolved["is_liar"] is False, resolved
    assert resolved["loser"] == 2, resolved
    assert 1 in {int(seat) for seat in resolved["hands"]}, resolved
    assert outcome.results[0] == Result.WIN


async def test_wild_die_of_a_player_who_left_still_counts() -> None:
    # Seat 2's 1 is a wild 6. Bid is one 6, which is true only because of that wild.
    game = make_game(3, dice=1, wild=True, start=0, rolls=[2, 3, 1])

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if drive.game.current_bid is None:
            assert drive.game.hands[2] == [1]
            return bid(actor, 1, 6)
        _engine_remove(drive.game, 2)
        return challenge(actor)

    drive = Drive(game, policy)
    outcome = await game.play(drive)
    resolved = events(drive, "challenge_resolve")[0]
    assert resolved["actual_count"] == 1, resolved
    assert resolved["is_liar"] is False, resolved
    assert resolved["loser"] == 1, resolved
    assert outcome.results[0] == Result.WIN
    assert outcome.results[1] == Result.LOSS


async def test_current_player_forfeit_in_a_two_player_match_gives_the_win_to_the_other() -> None:
    game = make_game(2, dice=1, wild=False, start=0, rolls=[2, 5])

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if drive.game.current_bid is None:
            return bid(actor, 1, 2)
        move = _forfeit(actor)
        apply_seat_event(drive.game, move)
        return move

    drive = Drive(game, policy)
    outcome = await game.play(drive)
    assert outcome.results == {0: Result.WIN, 1: Result.LOSS}
    assert not events(drive, "challenge_resolve")


async def test_final_replay_frame_says_who_won() -> None:
    game = make_game(2, dice=1, wild=False, start=0, rolls=[1, 6])

    def policy(drive: Drive, actor: int, view: LayoutView) -> Move:
        if drive.game.current_bid is None:
            return bid(actor, 1, 1)
        return challenge(actor)

    drive = Drive(game, policy)
    outcome = await game.play(drive)
    assert outcome.results[0] == Result.WIN
    frames = await run_replay(
        make_game(2, dice=1, wild=False, start=0, rolls=[1, 6]),
        drive.log.entries,
        emoji=drive.emoji,
        started_at=None,
    )
    final = "\n".join(blobs(frames[-1].view))
    assert "win" in final.lower(), final
    assert "to bid" not in final, final


async def test_random_midround_leaves_do_not_crash() -> None:
    crashes: list[str] = []
    for seed in range(25):
        rng = random.Random(seed)
        n = rng.choice((2, 3, 4))
        dice = rng.choice((1, 2, 6))
        game = make_game(n, dice=dice, wild=rng.choice((True, False)), seed=seed + 3)

        def policy(drive: Drive, actor: int, view: LayoutView, rng: random.Random = rng) -> Move:
            state = drive.game
            if rng.random() < 0.2 and len(state.alive) > 1:
                others = [seat for seat in state.alive if seat != actor]
                if others:
                    _engine_remove(state, rng.choice(others))
            if state.current_bid is None:
                total = state._total_alive_dice()
                if total < 1:
                    return challenge(actor)
                return bid(actor, 1, state._legal_face_values()[0])
            if rng.random() < 0.45 and actor in state.alive and len(state.alive) > 1:
                move = _forfeit(actor)
                apply_seat_event(state, move)
                return move
            if state._is_max_bid() or rng.random() < 0.55:
                return challenge(actor)
            qty, face = state.current_bid
            if face < 6:
                return bid(actor, qty, face + 1)
            total = state._total_alive_dice()
            if qty < total:
                return bid(actor, qty + 1, state._legal_face_values()[0])
            return challenge(actor)

        drive = Drive(game, policy)
        drive.max_steps = 40
        try:
            outcome = await game.play(drive)
        except AssertionError as exc:
            text = str(exc)
            if "still prompting" in text or "script ended" in text:
                continue
            crashes.append(f"seed {seed}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001
            crashes.append(f"seed {seed}: {type(exc).__name__}: {exc}")
            continue
        wins = [seat for seat, result in outcome.results.items() if result == Result.WIN]
        if len(wins) != 1:
            crashes.append(f"seed {seed}: winners {wins}")
        for blob in blobs(drive.public[-1]) if drive.public else []:
            if not blob.strip():
                crashes.append(f"seed {seed}: empty public text")
        for blob in blobs(drive.public[-1]) if drive.public else []:
            if blob.startswith("**Players**"):
                leaked = [ch for ch in FACES if ch in blob]
                if leaked and drive.game.current_bid is not None:
                    crashes.append(f"seed {seed}: live faces {leaked}")
        for row in rows(drive.public[-1]) if drive.public else []:
            buttons = [item for item in row.items if isinstance(item, Button)]
            selects = [item for item in row.items if isinstance(item, Select)]
            if len(buttons) > 5 or len(selects) > 1:
                crashes.append(f"seed {seed}: row overflow")
            for select in selects:
                if len(select.choices) > 25:
                    crashes.append(f"seed {seed}: {len(select.choices)} options")
    assert not crashes, "\n".join(crashes[:12])
