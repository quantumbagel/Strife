"""In-process Coup driver. Runs real ``play()`` through MockContext."""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from strife.config.emoji import load_emoji_config
from strife.engine.log import LogEntryKind
from strife.engine.players import Player
from strife.engine.seat_events import apply_seat_event, is_seat_event
from strife.engine.testing import MockContext, ScriptExhausted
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

ROOT = Path(__file__).resolve().parents[2]
EMOJI = EmojiResolver(load_emoji_config(ROOT / "config" / "emoji.yaml")).bind_game(
    "coup"
)
FULL_DECK = Counter(["duke", "assassin", "captain", "ambassador", "contessa"] * 3)


def players(n: int, *, bots: bool = False, difficulty: str = "hard") -> list[Player]:
    return [
        Player(
            seat=i,
            user_id=None if bots else 1000 + i,
            display_name=f"P{i}",
            is_bot=bots,
            bot_difficulty=difficulty if bots else None,
        )
        for i in range(n)
    ]


def make_game(
    n: int = 2,
    *,
    seed: int = 1,
    bots: bool = False,
    difficulty: str = "hard",
) -> Coup:
    return Coup(
        players(n, bots=bots, difficulty=difficulty),
        settings={},
        rng=random.Random(seed),
    )


def rig(
    game: Coup,
    hands: Mapping[int, list[str]],
    coins: Mapping[int, int],
    current: int,
    *,
    revealed: Mapping[int, list[str]] | None = None,
    deck: list[str] | None = None,
) -> None:
    revealed = revealed or {}
    game.hands = {i: list(hands[i]) for i in range(len(game.players))}
    game.revealed = {i: list(revealed.get(i, [])) for i in range(len(game.players))}
    game.coins = {i: int(coins[i]) for i in range(len(game.players))}
    game.alive = {i for i, hand in game.hands.items() if hand}
    game.current = current
    pool = Counter(FULL_DECK)
    for i in range(len(game.players)):
        pool -= Counter(game.hands[i])
        pool -= Counter(game.revealed[i])
    if deck is None:
        built = list(pool.elements())
        game.rng.shuffle(built)
        game.deck = built
    else:
        if Counter(deck) != pool:
            raise AssertionError(f"deck {Counter(deck)} != remaining {pool}")
        game.deck = list(deck)


def card_counter(game: Coup) -> Counter:
    found: Counter = Counter()
    for hand in game.hands.values():
        found.update(hand)
    for shown in game.revealed.values():
        found.update(shown)
    found.update(game.deck)
    if game.state_phase == "exchange":
        for seat, options in game.exchange_options.items():
            found.update((Counter(options) - Counter(game.hands.get(seat, []))).elements())
    return found


def assert_cards(game: Coup) -> None:
    """Every role copy is in a hand, the revealed pile, the deck, or a live exchange draw.

    A finished exchange leaves ``exchange_options`` populated. Those entries are
    echoes of cards already put back, so they are not a second copy.
    """
    placed: Counter = Counter()
    for hand in game.hands.values():
        placed.update(hand)
    for shown in game.revealed.values():
        placed.update(shown)
    placed.update(game.deck)
    if placed == FULL_DECK:
        return
    limbo: Counter = Counter()
    if game.state_phase == "exchange":
        for seat, options in game.exchange_options.items():
            limbo.update((Counter(options) - Counter(game.hands.get(seat, []))).elements())
    if placed + limbo == FULL_DECK:
        return
    raise AssertionError(
        f"card multiset placed={placed} limbo={limbo} != {FULL_DECK}"
    )


def assert_table(game: Coup) -> None:
    assert_cards(game)
    for seat in range(len(game.players)):
        hand = game.hands[seat]
        if seat in game.alive:
            if not hand:
                raise AssertionError(f"seat {seat} is alive with an empty hand")
            if game.coins[seat] < 0:
                raise AssertionError(f"seat {seat} has {game.coins[seat]} coins")
        else:
            if hand:
                raise AssertionError(f"eliminated seat {seat} still holds {hand}")
            if game.coins[seat] != 0:
                raise AssertionError(
                    f"eliminated seat {seat} still has {game.coins[seat]} coins"
                )


def flatten(view: LayoutView) -> str:
    parts: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, TextDisplay):
            parts.append(node.markdown_content)
        elif isinstance(node, Section):
            for child in node.children:
                walk(child)
        elif isinstance(node, Container):
            for child in node.children:
                walk(child)
        elif isinstance(node, LayoutView):
            for child in node.children:
                walk(child)
        elif isinstance(node, ActionRow):
            for item in node.items:
                walk(item)
        elif isinstance(node, Button):
            parts.append(node.label)
        elif isinstance(node, Select):
            if node.placeholder:
                parts.append(node.placeholder)
            for choice in node.choices:
                parts.append(choice.label)
                if choice.description:
                    parts.append(choice.description)

    walk(view)
    return "\n".join(parts)


def control_problems(view: LayoutView) -> list[str]:
    problems: list[str] = []
    text_chars = 0

    def walk(node: object) -> None:
        nonlocal text_chars
        if isinstance(node, TextDisplay):
            text_chars += len(node.markdown_content)
            if len(node.markdown_content) > 4000:
                problems.append("text display over 4000")
        elif isinstance(node, (Section, Container, LayoutView)):
            for child in node.children:
                walk(child)
        elif isinstance(node, ActionRow):
            buttons = [item for item in node.items if isinstance(item, Button)]
            selects = [item for item in node.items if isinstance(item, Select)]
            if len(buttons) > 5:
                problems.append(f"{len(buttons)} buttons in one row")
            if buttons and selects:
                problems.append("row mixes buttons and selects")
            if len(selects) > 1:
                problems.append("row has more than one select")
            for button in buttons:
                if len(button.label) > 80:
                    problems.append(f"button label {len(button.label)} chars: {button.label!r}")
            for select in selects:
                if len(select.choices) > 25:
                    problems.append(f"select has {len(select.choices)} options")
                for choice in select.choices:
                    if len(choice.label) > 100:
                        problems.append(f"option label {len(choice.label)} chars")
                    if len(choice.value) > 100:
                        problems.append(f"option value {len(choice.value)} chars")
                    if choice.description and len(choice.description) > 100:
                        problems.append("option description over 100")
        elif isinstance(node, Button) and len(node.label) > 80:
            problems.append(f"button label {len(node.label)} chars")

    walk(view)
    if text_chars > 4000:
        problems.append(f"layout text {text_chars} chars")
    return problems


class RecordingContext(MockContext):
    """MockContext that skips form checks and records every prompt."""

    def __init__(self, game: Coup, script: list | None = None) -> None:
        super().__init__(game, emoji=EMOJI, script=script)
        self.prompts: list[dict] = []

    def _check_form(self, view: LayoutView, move) -> None:
        return

    async def _act(self, view, seat, *, allowed, description):
        game: Coup = self._game
        self.prompts.append(
            {
                "seat": seat,
                "phase": game.state_phase,
                "allowed": set(allowed or []),
                "coins": dict(game.coins),
                "hands": {s: list(cards) for s, cards in game.hands.items()},
                "revealed": {s: list(cards) for s, cards in game.revealed.items()},
                "alive": set(game.alive),
                "history": list(game.history),
                "deck_size": len(game.deck),
                "view": flatten(view),
                "problems": control_problems(view),
            }
        )
        return await super()._act(view, seat, allowed=allowed, description=description)


async def play(game: Coup, script: list) -> RecordingContext:
    """Run ``script`` and stop when the game next asks for input.

    The last recorded prompt is that request, so it shows the state after the
    scripted action. A forfeit still in the script is a real removal, not an
    end-of-test marker: ``record_event`` would apply it early.
    """
    ctx = RecordingContext(game, script)
    try:
        await game.play(ctx)
    except ScriptExhausted:
        if ctx._script_index < len(script):
            raise
    return ctx
