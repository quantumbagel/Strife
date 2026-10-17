"""Coup flow, conservation, bots, and forfeit/timeout probes without Discord.

These tests drive ``Coup.play`` through ``MockContext``. They assert the real
rules. A failure here is a game-logic bug, not a harness mismatch.
"""

from __future__ import annotations

import random
import re
from collections import Counter
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.log import LogEntryKind
from strife.engine.players import Player, Result
from strife.engine.inputs import resolve_description, resolve_sources
from strife.engine.requests import BotRequest
from strife.engine.seat_events import apply_seat_event, is_seat_event
from strife.engine.testing import MockContext
from strife.games.coup.bot import choose_move
from strife.games.coup.game import Coup
from strife.presentation.components import (
    ActionRow,
    Button,
    Container,
    LayoutView,
    Section,
    Select,
    TextDisplay,
)
from strife.presentation.emoji import EmojiResolver

pytestmark = pytest.mark.timeout(90)

_REPO = Path(__file__).resolve().parents[2]
_EMOJI = EmojiResolver(load_emoji_config(_REPO / "config" / "emoji.yaml")).bind_game(
    "coup"
)
_ROLES = ("duke", "assassin", "captain", "ambassador", "contessa")
_TITLES = ("Duke", "Assassin", "Captain", "Ambassador", "Contessa")
_STRUCK = re.compile(r"~~[^~]+~~")


def _players(n: int, *, bots: set[int] | None = None, difficulty: str = "hard") -> list[Player]:
    bots = bots or set()
    return [
        Player(
            seat=i,
            user_id=None if i in bots else 1000 + i,
            display_name=f"P{i}",
            is_bot=i in bots,
            bot_difficulty=difficulty if i in bots else None,
        )
        for i in range(n)
    ]


def _game(n: int, seed: int, *, bots: set[int] | None = None, difficulty: str = "hard") -> Coup:
    game = Coup(_players(n, bots=bots, difficulty=difficulty), {}, random.Random(seed))
    game.bot_rng = random.Random(seed)
    return game


def _forfeit(seat: int) -> object:
    from strife.engine.players import Move

    return Move(
        actor_seat=seat,
        source="forfeit",
        args={"removed": True, "reason": "forfeit"},
        kind=LogEntryKind.SYSTEM,
    )


def _timeout(seat: int) -> object:
    from strife.engine.players import Move

    return Move(
        actor_seat=seat,
        source="timeout",
        args={},
        kind=LogEntryKind.SYSTEM,
    )


def _move(seat: int, source: str, args: dict | None = None) -> object:
    from strife.engine.players import Move

    return Move(actor_seat=seat, source=source, args=dict(args or {}))


def _view_text(view: LayoutView) -> str:
    parts: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, TextDisplay):
            parts.append(node.markdown_content)
        elif isinstance(node, LayoutView | Container | Section):
            for child in node.children:
                walk(child)
        elif isinstance(node, ActionRow):
            for child in node.items:
                walk(child)

    walk(view)
    return "\n".join(parts)


def _players_section(view: LayoutView) -> str:
    text = _view_text(view)
    marker = "**Players**"
    start = text.find(marker)
    if start < 0:
        return ""
    rest = text[start + len(marker) :]
    end = rest.find("Treasury")
    return rest if end < 0 else rest[:end]


def _leaked_roles(view: LayoutView) -> list[str]:
    """Role titles shown face-up in the roster, ignoring struck revealed cards."""
    cleaned = _STRUCK.sub("", _players_section(view))
    return [title for title in _TITLES if title in cleaned]


def _button_problems(view: LayoutView) -> list[str]:
    problems: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, ActionRow):
            buttons = [item for item in node.items if isinstance(item, Button)]
            selects = [item for item in node.items if isinstance(item, Select)]
            if len(buttons) > 5:
                problems.append(f"{len(buttons)} buttons in one row")
            if len(selects) > 1:
                problems.append("more than one select in a row")
            for button in buttons:
                label = button.label or ""
                if len(label) > 80:
                    problems.append(f"button label {len(label)} chars: {label!r}")
                if not label and not button.emoji and button.style.value != "link":
                    problems.append(f"empty button {button.source!r}")
            for select in selects:
                if len(select.choices) > 25:
                    problems.append(f"select {select.source} has {len(select.choices)} options")
                for choice in select.choices:
                    if len(choice.label) > 100:
                        problems.append(f"option label {len(choice.label)}: {choice.label!r}")
                    if len(choice.value) > 100:
                        problems.append(f"option value too long: {choice.value!r}")
                    if choice.description and len(choice.description) > 100:
                        problems.append(f"option description too long on {select.source}")
        elif isinstance(node, LayoutView | Container | Section):
            for child in node.children:
                walk(child)

    walk(view)
    text = _view_text(view)
    if not text.strip():
        problems.append("empty public view")
    if len(text) > 4000:
        problems.append(f"view text {len(text)} chars")
    return problems


def _card_counter(game: Coup) -> Counter[str]:
    counts: Counter[str] = Counter()
    for hand in game.hands.values():
        counts.update(hand)
    for revealed in game.revealed.values():
        counts.update(revealed)
    counts.update(game.deck)
    # While the exchange prompt is open, the two drawn cards sit only in
    # exchange_options. After it resolves they are back in the deck or hand
    # and exchange_options is left stale, so only add cards that are missing.
    if (
        game.state_phase == "exchange"
        and game.current_actor is not None
        and sum(counts.values()) < 15
    ):
        seat = game.current_actor
        drawn = Counter(game.exchange_options.get(seat, [])) - Counter(
            game.hands.get(seat, [])
        )
        if sum(counts.values()) + sum(drawn.values()) == 15:
            counts.update(drawn)
    return counts


def _invariant_errors(game: Coup) -> list[str]:
    errors: list[str] = []
    counts = _card_counter(game)
    for role in _ROLES:
        if counts[role] != 3:
            errors.append(f"role {role} count {counts[role]} (cards={dict(counts)})")
    if sum(counts.values()) != 15:
        errors.append(f"total cards {sum(counts.values())}")
    for player in game.players:
        seat = player.seat
        hand = list(game.hands.get(seat, []))
        revealed = list(game.revealed.get(seat, []))
        if len(hand) + len(revealed) != 2:
            errors.append(f"seat {seat} hand+revealed={len(hand) + len(revealed)}")
        coins = game.coins.get(seat, 0)
        if coins < 0:
            errors.append(f"seat {seat} negative coins {coins}")
        alive = seat in game.alive
        if alive and not hand:
            errors.append(f"seat {seat} alive with empty hand")
        if not alive and hand:
            errors.append(f"seat {seat} dead but still holding {hand}")
        if not alive and coins != 0:
            errors.append(f"seat {seat} dead with {coins} coins")
    return errors


class Driver(MockContext):
    """Feeds policy moves and checks invariants at every prompt."""

    def __init__(self, game: Coup, policy, *, limit: int = 4000) -> None:
        super().__init__(game, emoji=_EMOJI)
        self.policy = policy
        self.limit = limit
        self.moves_done = 0
        self.problems: list[str] = []
        self.bot_failures: list[str] = []

    def _note_view(self, view: LayoutView) -> None:
        leaked = _leaked_roles(view)
        if leaked:
            self.problems.append(
                f"hidden roles in roster at phase={self._game.state_phase}: {leaked}"
            )
        self.problems.extend(
            f"render@{self._game.state_phase}: {item}" for item in _button_problems(view)
        )

    def _note_state(self) -> None:
        for error in _invariant_errors(self._game):
            self.problems.append(f"phase={self._game.state_phase}: {error}")

    async def _bot_move(self, view, seat, *, allowed, description):
        move = await super()._bot_move(
            view, seat, allowed=allowed, description=description
        )
        if move is None:
            self.bot_failures.append(
                f"seat {seat} phase={self._game.state_phase} allowed={allowed}"
            )
        return move

    async def _act(self, view, seat, *, allowed, description):
        self.moves_done += 1
        if self.moves_done > self.limit:
            raise RuntimeError(
                f"move cap hit phase={self._game.state_phase} seat={seat} allowed={allowed}"
            )
        self._note_state()
        self._note_view(view)
        if self.is_bot(seat):
            return await super()._act(
                view, seat, allowed=allowed, description=description
            )
        move = self.policy(self._game, seat, set(allowed or set()), view)
        if is_seat_event(move):
            apply_seat_event(self._game, move)
        return self.log.record(move)

    async def request_inputs(
        self,
        view,
        *,
        actors,
        sources=None,
        until="all",
        per_seat=None,
        description=None,
        timeout_seconds=None,
        timeout_consequence=None,
        conceal_actors=False,
    ):
        """Answer every seat from the policy. MockContext only does this for a script."""
        await self.update(view)
        results = {}
        for seat in sorted(actors):
            move = await self._act(
                view,
                seat,
                allowed=resolve_sources(view, sources, per_seat=per_seat, seat=seat),
                description=resolve_description(
                    description, per_seat=per_seat, seat=seat
                ),
            )
            results[seat] = move
            if until == "any":
                break
        return results


def _snap(game: Coup) -> dict:
    return {
        "coins": dict(game.coins),
        "hands": {seat: list(cards) for seat, cards in game.hands.items()},
        "revealed": {seat: list(cards) for seat, cards in game.revealed.items()},
        "alive": set(game.alive),
        "deck": list(game.deck),
        "history": list(game.history),
        "sum": sum(game.coins.values()),
    }


async def _play(game: Coup, policy, *, limit: int = 4000) -> tuple[object, Driver]:
    driver = Driver(game, policy, limit=limit)
    outcome = await game.play(driver)
    return outcome, driver


def _assert_finished(game: Coup, outcome, driver: Driver) -> None:
    assert not driver.problems, driver.problems
    assert not driver.bot_failures, driver.bot_failures
    assert game.alive, "no one left alive"
    assert len(game.alive) == 1, game.alive
    winner = next(iter(game.alive))
    wins = [seat for seat, result in outcome.results.items() if result == Result.WIN]
    assert wins == [winner], outcome.results
    assert all(
        result == Result.LOSS for seat, result in outcome.results.items() if seat != winner
    )
    assert not _invariant_errors(game), _invariant_errors(game)


def _stock(game: Coup, hands: dict[int, list[str]]) -> None:
    game.hands = {seat: list(cards) for seat, cards in hands.items()}
    game.revealed = {seat: [] for seat in hands}
    game.alive = set(hands)
    used: Counter[str] = Counter(card for cards in hands.values() for card in cards)
    deck: list[str] = []
    for role in _ROLES:
        deck.extend([role] * (3 - used[role]))
    game.deck = deck


def _end_after(policy_first, snapshot: dict):
    """After the scripted action, forfeit on the next turn so play() returns."""

    def policy(game, seat, allowed, view):
        if "submit_action" in allowed and snapshot.get("seen"):
            snapshot["state"] = _snap(game)
            return _forfeit(seat)
        if "submit_action" in allowed:
            snapshot["seen"] = True
        return policy_first(game, seat, allowed, view)

    return policy


# ---------------------------------------------------------------------------
# Targeted rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exchange_keep_indices_swap_in_drawn_cards() -> None:
    """Passing keep indices must replace the hand. The resolver itself works."""
    game = _game(2, 1)
    game.current = 0
    game.coins = {0: 2, 1: 2}
    game.hands = {0: ["duke", "assassin"], 1: ["ambassador", "contessa"]}
    game.revealed = {0: [], 1: []}
    game.deck = [
        "duke",
        "duke",
        "assassin",
        "assassin",
        "captain",
        "captain",
        "ambassador",
        "ambassador",
        "contessa",
        "contessa",
        "captain",
    ]
    snap: dict = {}

    def first(game, seat, allowed, view):
        if "submit_action" in allowed:
            return _move(seat, "submit_action", {"action": "exchange"})
        if "challenge" in allowed:
            return _move(seat, "pass")
        if "exchange_select" in allowed:
            return _move(seat, "exchange_select", {"keep": ["2", "3"]})
        return _move(seat, "pass")

    outcome, driver = await _play(game, _end_after(first, snap))
    _assert_finished(game, outcome, driver)
    assert snap["state"]["hands"][0] == ["captain", "contessa"], snap["state"]


@pytest.mark.asyncio
async def test_steal_from_forfeited_target_does_not_pay() -> None:
    """Quitting returns coins to the treasury. A steal must not pay from the snapshot."""
    game = _game(2, 2)
    game.current = 0
    game.coins = {0: 2, 1: 5}
    before = 2

    def policy(game, seat, allowed, view):
        if "submit_action" in allowed:
            return _move(seat, "submit_action", {"action": "steal", "target": "1"})
        if "challenge" in allowed or "pass" in allowed:
            return _forfeit(seat)
        return _move(seat, "pass")

    outcome, driver = await _play(game, policy)
    _assert_finished(game, outcome, driver)
    assert game.coins[0] == before, (
        f"actor gained {game.coins[0] - before} after the target forfeited; "
        f"history={game.history}"
    )
    assert game.coins[1] == 0


@pytest.mark.asyncio
async def test_truthful_block_still_stands_if_blocker_forfeits_before_challenge() -> None:
    """A forfeited blocker's revealed Duke is proof. The challenger must lose influence."""
    game = _game(3, 3)
    game.current = 0
    game.coins = {0: 2, 1: 2, 2: 2}
    _stock(
        game,
        {
            0: ["captain", "contessa"],
            1: ["duke", "assassin"],
            2: ["ambassador", "captain"],
        },
    )
    snap: dict = {}

    class _Hook(Driver):
        def __init__(self) -> None:
            super().__init__(game, policy)

        async def request_inputs(self, view, *, actors, sources=None, until="all", per_seat=None, description=None, timeout_seconds=None, timeout_consequence=None, conceal_actors=False):
            if self._game.state_phase == "block_challenge_window" and 1 in self._game.alive:
                move = _forfeit(1)
                apply_seat_event(self._game, move)
                self.log.record(move)
            return await super().request_inputs(
                view,
                actors=actors,
                sources=sources,
                until=until,
                per_seat=per_seat,
                description=description,
                timeout_seconds=timeout_seconds,
                timeout_consequence=timeout_consequence,
                conceal_actors=conceal_actors,
            )

    def policy(game, seat, allowed, view):
        if "submit_action" in allowed and snap.get("seen"):
            snap["state"] = _snap(game)
            return _forfeit(seat)
        if "submit_action" in allowed:
            snap["seen"] = True
            return _move(seat, "submit_action", {"action": "foreign_aid"})
        if "block_duke" in allowed:
            if seat == 1:
                return _move(seat, "block_duke")
            return _move(seat, "pass")
        if "challenge" in allowed:
            if seat == 2:
                return _move(seat, "challenge")
            return _move(seat, "pass")
        return _move(seat, "pass")

    driver = _Hook()
    outcome = await game.play(driver)
    _assert_finished(game, outcome, driver)
    state = snap["state"]
    assert "duke" in state["revealed"][1], state
    assert any(entry.source == "block_challenge" for entry in driver.recorded), [
        entry.source for entry in driver.recorded
    ]
    assert state["coins"][0] == 2, state
    assert len(state["hands"][2]) == 1, state


@pytest.mark.asyncio
async def test_truthful_tax_forfeit_does_not_let_challenger_off() -> None:
    """Actor proves Duke by forfeit-reveal. Challenging that claim still costs influence."""
    game = _game(3, 4)
    game.current = 0
    game.coins = {0: 2, 1: 2, 2: 2}
    _stock(
        game,
        {
            0: ["duke", "captain"],
            1: ["assassin", "contessa"],
            2: ["ambassador", "assassin"],
        },
    )
    snap: dict = {}

    class _Hook(Driver):
        def __init__(self) -> None:
            super().__init__(game, policy)

        async def request_inputs(self, view, *, actors, sources=None, until="all", per_seat=None, description=None, timeout_seconds=None, timeout_consequence=None, conceal_actors=False):
            if (
                self._game.state_phase == "challenge_window"
                and self._game.current_action == "tax"
                and 0 in self._game.alive
            ):
                move = _forfeit(0)
                apply_seat_event(self._game, move)
                self.log.record(move)
            return await super().request_inputs(
                view,
                actors=actors,
                sources=sources,
                until=until,
                per_seat=per_seat,
                description=description,
                timeout_seconds=timeout_seconds,
                timeout_consequence=timeout_consequence,
                conceal_actors=conceal_actors,
            )

    def policy(game, seat, allowed, view):
        if "submit_action" in allowed and snap.get("seen"):
            snap["state"] = _snap(game)
            return _forfeit(seat)
        if "submit_action" in allowed:
            snap["seen"] = True
            return _move(seat, "submit_action", {"action": "tax"})
        if "challenge" in allowed:
            if seat == 1:
                return _move(seat, "challenge")
            return _move(seat, "pass")
        return _move(seat, "pass")

    driver = _Hook()
    outcome = await game.play(driver)
    _assert_finished(game, outcome, driver)
    state = snap["state"]
    assert "duke" in state["revealed"][0], state
    assert len(state["hands"][1]) == 1, state
    assert state["coins"][0] == 0


@pytest.mark.asyncio
async def test_exchange_timeout_does_not_claim_an_exchange() -> None:
    game = _game(2, 5)
    game.current = 0
    game.coins = {0: 2, 1: 2}
    original = list(game.hands[0])
    deck_before = len(game.deck)
    snap: dict = {}

    def first(game, seat, allowed, view):
        if "submit_action" in allowed:
            return _move(seat, "submit_action", {"action": "exchange"})
        if "challenge" in allowed:
            return _move(seat, "pass")
        if "exchange_select" in allowed:
            return _timeout(seat)
        return _move(seat, "pass")

    outcome, driver = await _play(game, _end_after(first, snap))
    _assert_finished(game, outcome, driver)
    history = "\n".join(snap["state"]["history"])
    assert snap["state"]["hands"][0] == original
    assert len(game.deck) == deck_before or len(snap["state"]["deck"]) == deck_before
    assert "original cards kept" in history.lower()
    assert "exchanged cards" not in history.lower(), history


@pytest.mark.asyncio
async def test_lose_influence_timeout_reveals_one_card_once() -> None:
    game = _game(2, 6)
    game.current = 0
    game.coins = {0: 7, 1: 2}
    snap: dict = {}

    def first(game, seat, allowed, view):
        if "submit_action" in allowed:
            return _move(seat, "submit_action", {"action": "coup", "target": "1"})
        if "lose_influence_select" in allowed:
            return _timeout(seat)
        return _move(seat, "pass")

    outcome, driver = await _play(game, _end_after(first, snap))
    _assert_finished(game, outcome, driver)
    state = snap["state"]
    assert len(state["revealed"][1]) == 1, state
    assert len(state["hands"][1]) == 1, state
    history = "\n".join(state["history"])
    assert "auto-revealed" in history.lower()
    # The timeout line already says the card was revealed. A second line double-counts it.
    assert history.lower().count("revealed") == 1, history


@pytest.mark.asyncio
async def test_treasury_is_not_minted_past_fifty_coins() -> None:
    """Six players taxing unopposed must stop when the 50-coin treasury is empty."""
    game = _game(6, 7)
    for seat in range(6):
        game.coins[seat] = 2
    snap: dict = {"max": 0, "taxes": 0, "treasury_zero_paid": False}

    def policy(game, seat, allowed, view):
        total = sum(game.coins.values())
        snap["max"] = max(snap["max"], total)
        if total > 50 and "Treasury:** 0" in _view_text(view) and "submit_action" in allowed:
            snap["treasury_zero_paid"] = True
        if "submit_action" in allowed:
            if snap["taxes"] >= 18:
                return _forfeit(seat)
            snap["taxes"] += 1
            return _move(seat, "submit_action", {"action": "tax"})
        if "challenge" in allowed or "pass" in allowed:
            return _move(seat, "pass")
        if "lose_influence_select" in allowed:
            return _move(seat, "lose_influence_select", {"value": "0"})
        return _move(seat, "pass")

    outcome, driver = await _play(game, policy, limit=800)
    _assert_finished(game, outcome, driver)
    assert snap["max"] <= 50, snap
    assert not snap["treasury_zero_paid"]


@pytest.mark.asyncio
async def test_failed_block_still_lets_steal_pay() -> None:
    """Intended: a lied block that knocks the target out still pays the steal."""
    game = _game(2, 8)
    game.current = 0
    game.coins = {0: 2, 1: 4}
    _stock(game, {0: ["captain", "duke"], 1: ["assassin"]})
    game.deck.remove("contessa")
    game.revealed[1] = ["contessa"]
    assert "captain" not in game.hands[1] and "ambassador" not in game.hands[1]

    def policy(game, seat, allowed, view):
        if "submit_action" in allowed:
            return _move(seat, "submit_action", {"action": "steal", "target": "1"})
        if "challenge" in allowed:
            if game.state_phase == "challenge_window":
                return _move(seat, "pass")
            return _move(seat, "challenge")
        if "block_captain" in allowed or "block_ambassador" in allowed:
            return _move(seat, "block_captain")
        return _move(seat, "pass")

    outcome, driver = await _play(game, policy)
    _assert_finished(game, outcome, driver)
    assert game.coins[0] == 4, game.history
    assert 1 not in game.alive


@pytest.mark.asyncio
async def test_lied_assassination_refunds_and_ten_coins_forces_coup() -> None:
    """A failed Assassin claim returns the 3 coins. Starting a turn on 10 coins coups anyway."""
    game = _game(2, 9)
    game.current = 0
    game.coins = {0: 4, 1: 2}
    _stock(game, {0: ["duke", "captain"], 1: ["contessa", "assassin"]})
    phase = {"step": 0}

    def policy(game, seat, allowed, view):
        if "submit_action" in allowed and phase["step"] == 0:
            phase["step"] = 1
            return _move(seat, "submit_action", {"action": "assassinate", "target": "1"})
        if "challenge" in allowed and phase["step"] == 1:
            phase["step"] = 2
            return _move(seat, "challenge")
        if "lose_influence_select" in allowed:
            return _move(seat, "lose_influence_select", {"value": "0"})
        if "submit_action" in allowed and phase["step"] == 2:
            phase["coins_after_refund"] = game.coins[0]
            return _forfeit(seat)
        return _move(seat, "pass")

    outcome, driver = await _play(game, policy)
    _assert_finished(game, outcome, driver)
    assert phase["coins_after_refund"] == 4, phase

    forced = _game(2, 10)
    forced.current = 0
    forced.coins = {0: 10, 1: 2}
    forced_snap: dict = {}

    def forced_policy(game, seat, allowed, view):
        if "submit_action" in allowed and not forced_snap.get("seen"):
            forced_snap["seen"] = True
            return _move(seat, "submit_action", {"action": "income", "target": "1"})
        if "lose_influence_select" in allowed:
            return _move(seat, "lose_influence_select", {"value": "0"})
        if "submit_action" in allowed:
            forced_snap["state"] = _snap(game)
            return _forfeit(seat)
        return _move(seat, "pass")

    outcome, driver = await _play(forced, forced_policy)
    _assert_finished(forced, outcome, driver)
    assert forced_snap["state"]["coins"][0] == 3, forced_snap["state"]
    assert any("coup" in line.lower() for line in forced_snap["state"]["history"])


@pytest.mark.asyncio
async def test_turn_and_reaction_timeouts_follow_skip_rules() -> None:
    """AFK on your turn drops a coin. AFK in a reaction window lets the action through."""
    skipped = _game(2, 31)
    skipped.current = 0
    skipped.coins = {0: 2, 1: 2}
    snap: dict = {}

    def skip_policy(game, seat, allowed, view):
        if "submit_action" in allowed and not snap.get("seen"):
            snap["seen"] = True
            return _timeout(seat)
        if "submit_action" in allowed:
            snap["state"] = _snap(game)
            return _forfeit(seat)
        return _move(seat, "pass")

    outcome, driver = await _play(skipped, skip_policy)
    _assert_finished(skipped, outcome, driver)
    assert snap["state"]["coins"][0] == 1, snap["state"]
    assert any("skipped" in line.lower() for line in snap["state"]["history"])

    aided = _game(3, 32)
    aided.current = 0
    aided.coins = {0: 2, 1: 2, 2: 2}

    def aid_policy(game, seat, allowed, view):
        if "submit_action" in allowed and not snap.get("aid"):
            snap["aid"] = True
            return _move(seat, "submit_action", {"action": "foreign_aid"})
        if "block_duke" in allowed or (
            "pass" in allowed and "submit_action" not in allowed
        ):
            return _timeout(seat)
        if "submit_action" in allowed and snap.get("aid_state"):
            return _forfeit(seat)
        if "submit_action" in allowed:
            snap["aid_state"] = _snap(game)
            return _forfeit(seat)
        return _move(seat, "pass")

    outcome, driver = await _play(aided, aid_policy)
    _assert_finished(aided, outcome, driver)
    assert snap["aid_state"]["coins"][0] == 4, snap["aid_state"]

    taxed = _game(3, 33)
    taxed.current = 0
    taxed.coins = {0: 2, 1: 2, 2: 2}

    def tax_policy(game, seat, allowed, view):
        if "submit_action" in allowed and not snap.get("tax"):
            snap["tax"] = True
            return _move(seat, "submit_action", {"action": "tax"})
        if "challenge" in allowed:
            return _timeout(seat)
        if "submit_action" in allowed and snap.get("tax_state"):
            return _forfeit(seat)
        if "submit_action" in allowed:
            snap["tax_state"] = _snap(game)
            return _forfeit(seat)
        return _move(seat, "pass")

    outcome, driver = await _play(taxed, tax_policy)
    _assert_finished(taxed, outcome, driver)
    assert snap["tax_state"]["coins"][0] == 5, snap["tax_state"]


@pytest.mark.asyncio
async def test_opening_deal_two_and_six_players() -> None:
    two = _game(2, 11)
    assert sum(1 for _ in _ROLES) == 5
    counts = Counter(card for hand in two.hands.values() for card in hand)
    counts.update(two.deck)
    assert all(counts[role] == 3 for role in _ROLES)
    assert len(two.deck) == 11
    assert sorted(two.coins.values()) == [1, 2]
    assert two.coins[two.current] == 1
    six = _game(6, 12)
    assert len(six.deck) == 3
    assert all(six.coins[seat] == 2 for seat in range(6))
    assert all(len(six.hands[seat]) == 2 for seat in range(6))
    full = Counter(card for hand in six.hands.values() for card in hand)
    full.update(six.deck)
    assert all(full[role] == 3 for role in _ROLES)


@pytest.mark.asyncio
async def test_last_influence_coup_wins_and_skips_dead_seat() -> None:
    game = _game(3, 13)
    game.current = 0
    game.coins = {0: 7, 1: 2, 2: 2}
    _stock(
        game,
        {0: ["duke", "captain"], 1: ["assassin", "contessa"], 2: ["ambassador", "duke"]},
    )
    game.remove_player(1)
    seen: list[int] = []

    def policy(game, seat, allowed, view):
        if "lose_influence_select" in allowed:
            return _move(seat, "lose_influence_select", {"value": "0"})
        if "submit_action" in allowed:
            seen.append(seat)
            if len(seen) == 1:
                assert seat == 0
                return _move(seat, "submit_action", {"action": "coup", "target": "2"})
            return _forfeit(seat)
        return _move(seat, "pass")

    outcome, driver = await _play(game, policy)
    assert seen[0] == 0
    assert 1 not in seen
    _assert_finished(game, outcome, driver)
    assert next(iter(game.alive)) == 0


@pytest.mark.asyncio
async def test_replacement_card_stays_out_of_public_roster_and_history() -> None:
    game = _game(2, 14)
    game.current = 0
    game.coins = {0: 2, 1: 2}
    game.hands = {0: ["duke", "captain"], 1: ["assassin", "contessa"]}
    game.revealed = {0: [], 1: []}
    game.deck = [
        "duke",
        "duke",
        "assassin",
        "assassin",
        "captain",
        "captain",
        "ambassador",
        "ambassador",
        "ambassador",
        "contessa",
        "contessa",
    ]
    snap: dict = {"views": []}

    class _Watch(Driver):
        async def update(self, view):
            if self._game.state_phase == "challenge_window":
                snap["during"] = _players_section(view)
            await super().update(view)

    def first(game, seat, allowed, view):
        if "submit_action" in allowed:
            return _move(seat, "submit_action", {"action": "tax"})
        if "challenge" in allowed:
            return _move(seat, "challenge")
        if "lose_influence_select" in allowed:
            return _move(seat, "lose_influence_select", {"value": "0"})
        return _move(seat, "pass")

    driver = _Watch(game, _end_after(first, snap))
    outcome = await game.play(driver)
    _assert_finished(game, outcome, driver)
    history = "\n".join(snap["state"]["history"])
    assert "proved" in history.lower()
    resolved = next(entry for entry in driver.recorded if entry.source == "challenge_resolve")
    replacement = str(resolved.args["replacement"])
    assert resolved.args["shown"] == "duke"
    if replacement != "duke":
        assert replacement.title() not in history, history
    roster = _STRUCK.sub("", snap.get("during", ""))
    assert "Duke" not in roster


# ---------------------------------------------------------------------------
# Fuzz
# ---------------------------------------------------------------------------


def _legal(game: Coup, seat: int, allowed: set[str], rng: random.Random):
    others = [s for s in game.alive if s != seat]
    if "submit_action" in allowed:
        coins = game.coins[seat]
        if coins >= 10 and others:
            action, target = "coup", rng.choice(others)
        else:
            roll = rng.random()
            if roll < 0.25 and coins >= 7 and others:
                action, target = "coup", rng.choice(others)
            elif roll < 0.45 and coins >= 3 and others:
                action, target = "assassinate", rng.choice(others)
            elif roll < 0.65 and others:
                action, target = "steal", rng.choice(others)
            elif roll < 0.78:
                action, target = "tax", None
            elif roll < 0.88:
                action, target = "exchange", None
            elif roll < 0.94:
                action, target = "foreign_aid", None
            else:
                action, target = "income", None
        args = {"action": action}
        if target is not None:
            args["target"] = str(target)
        return _move(seat, "submit_action", args)
    if "exchange_select" in allowed:
        options = game.exchange_options.get(seat, [])
        need = len(game.hands.get(seat, []))
        if len(options) >= need and need:
            idxs = rng.sample(range(len(options)), need)
            return _move(seat, "exchange_select", {"keep": [str(i) for i in idxs]})
        return _move(seat, "exchange_select", {"keep": []})
    if "lose_influence_select" in allowed:
        cards = game.hands.get(seat, [])
        idx = rng.randrange(len(cards)) if cards else 0
        return _move(seat, "lose_influence_select", {"value": str(idx)})
    blocks = [source for source in allowed if source.startswith("block_")]
    if blocks:
        if rng.random() < 0.45:
            return _move(seat, rng.choice(blocks))
        return _move(seat, "pass")
    if "challenge" in allowed:
        if rng.random() < 0.3:
            return _move(seat, "challenge")
        return _move(seat, "pass")
    if "pass" in allowed:
        return _move(seat, "pass")
    return _move(seat, "pass")


def _maybe_disrupt(game: Coup, seat: int, allowed: set[str], rng: random.Random, move):
    roll = rng.random()
    if roll < 0.03 and len(game.alive) > 1:
        return _forfeit(seat)
    if roll < 0.06:
        return _timeout(seat)
    if roll < 0.1 and "submit_action" in allowed:
        kind = rng.choice(["bogus", "self", "dead", "broke", "empty"])
        others = [s for s in range(len(game.players)) if s != seat]
        if kind == "bogus":
            return _move(seat, "submit_action", {"action": "frob", "target": "0"})
        if kind == "self":
            return _move(seat, "submit_action", {"action": "coup", "target": str(seat)})
        if kind == "dead":
            dead = [s for s in others if s not in game.alive]
            target = str(dead[0] if dead else 99)
            return _move(seat, "submit_action", {"action": "steal", "target": target})
        if kind == "broke":
            return _move(seat, "submit_action", {"action": "coup", "target": str(others[0])})
        return _move(seat, "submit_action", {})
    if roll < 0.12 and "exchange_select" in allowed:
        return _move(seat, "exchange_select", {"keep": ["0", "0", "nope"]})
    if roll < 0.14 and "lose_influence_select" in allowed:
        return _move(seat, "lose_influence_select", {"value": "nope"})
    return move


@pytest.mark.asyncio
async def test_fuzz_random_games_conserve_cards_and_hide_hands() -> None:
    failures: list[str] = []
    for seed in range(250):
        n = 2 + (seed % 5)
        game = _game(n, seed)
        rng = random.Random(seed)

        def policy(game, seat, allowed, view, rng=rng):
            move = _legal(game, seat, allowed, rng)
            return _maybe_disrupt(game, seat, allowed, rng, move)

        driver = Driver(game, policy, limit=2500)
        try:
            outcome = await game.play(driver)
        except Exception as exc:  # noqa: BLE001
            failures.append(
                f"seed={seed} n={n} phase={game.state_phase} moves={driver.moves_done}: "
                f"{type(exc).__name__}: {exc}"
            )
            continue
        try:
            _assert_finished(game, outcome, driver)
        except AssertionError as exc:
            failures.append(f"seed={seed} n={n}: {exc}")
    assert not failures, "\n".join(failures[:12])


@pytest.mark.asyncio
async def test_fuzz_bots_finish_legally() -> None:
    failures: list[str] = []
    for difficulty in ("easy", "medium", "hard"):
        for n in (2, 6):
            for seed in range(8):
                game = _game(
                    n,
                    1000 + seed + n * 10 + len(difficulty),
                    bots=set(range(n)),
                    difficulty=difficulty,
                )

                def policy(game, seat, allowed, view):
                    raise AssertionError(f"human policy used for bot seat {seat}")

                driver = Driver(game, policy, limit=3000)
                try:
                    outcome = await game.play(driver)
                    _assert_finished(game, outcome, driver)
                except Exception as exc:  # noqa: BLE001
                    failures.append(
                        f"{difficulty} n={n} seed={seed} phase={game.state_phase} "
                        f"moves={driver.moves_done}: {type(exc).__name__}: {exc}"
                    )
    assert not failures, "\n".join(failures[:12])


@pytest.mark.asyncio
async def test_bot_choose_move_matches_request_in_each_phase() -> None:
    from strife.engine.inputs import apply_bot_form, make_bot_request, validate_bot_move

    class _Ctx:
        emoji = _EMOJI

    failures: list[str] = []
    ctx = _Ctx()
    for seed in range(80):
        rng = random.Random(seed)
        for difficulty in ("easy", "medium", "hard"):
            for n in (2, 4, 6):
                game = _game(n, seed, bots=set(range(n)), difficulty=difficulty)
                for seat in range(n):
                    game.coins[seat] = rng.choice([0, 1, 2, 3, 7, 9, 10, 12])
                actor = rng.randrange(n)
                game.current = actor
                game.current_actor = actor
                others = [s for s in game.alive if s != actor]
                phase = rng.choice(
                    [
                        "turn",
                        "challenge_window",
                        "block_window",
                        "block_challenge_window",
                        "lose_influence",
                        "exchange",
                    ]
                )
                game.state_phase = phase
                action = rng.choice(["foreign_aid", "tax", "steal", "assassinate", "exchange"])
                game.current_action = action
                game.current_target = rng.choice(others) if others else None
                if phase == "block_window" and action == "tax":
                    action = "foreign_aid"
                    game.current_action = action
                if phase == "block_window" and action in ("steal", "assassinate"):
                    seat = game.current_target if game.current_target is not None else others[0]
                elif phase == "block_challenge_window":
                    game.current_blocker = others[0]
                    game.current_block_claim = "duke"
                    seat = actor
                elif phase == "lose_influence":
                    seat = others[0]
                    game.current_loser = seat
                    if len(game.hands[seat]) < 2:
                        continue
                elif phase == "exchange":
                    seat = actor
                    game.exchange_options[seat] = list(game.hands[seat]) + ["duke", "captain"]
                else:
                    seat = others[0] if phase != "turn" else actor
                if phase == "challenge_window":
                    sources = {"challenge", "pass"}
                elif phase == "block_challenge_window":
                    sources = {"challenge", "pass"}
                elif phase == "block_window":
                    sources = set(game._valid_block_sources(game.current_action)) | {"pass"}
                    if not game._valid_block_sources(game.current_action):
                        continue
                elif phase == "lose_influence":
                    sources = {"lose_influence_select"}
                elif phase == "exchange":
                    sources = {"exchange_select"}
                else:
                    sources = {"submit_action"}
                view = game._public_board_view(ctx)
                request: BotRequest = make_bot_request(
                    game.players, view, seat, sources=sources, description=phase
                )
                try:
                    move = await game.bot_move(request)
                    move = apply_bot_form(request, move)
                    validate_bot_move(request, move)
                except Exception as exc:  # noqa: BLE001
                    failures.append(
                        f"{difficulty} n={n} seed={seed} phase={phase} seat={seat} "
                        f"action={game.current_action}: {type(exc).__name__}: {exc}"
                    )
                    continue
                # choose_move itself must not throw on this state either
                try:
                    choose_move(game, difficulty, seat)
                except Exception as exc:  # noqa: BLE001
                    failures.append(
                        f"choose_move {difficulty} phase={phase}: {type(exc).__name__}: {exc}"
                    )
    assert not failures, "\n".join(failures[:15])
