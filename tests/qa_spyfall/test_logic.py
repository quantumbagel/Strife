"""Spyfall rules without Discord. Failing tests are confirmed-bug repros."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.presentation.emoji import EmojiResolver
from strife.engine.inputs import make_bot_request, validate_bot_move
from strife.engine.players import Player, Result, set_mention_formatter
from strife.presentation.mentions import format_discord_mention
from strife.engine.replay import ReplayDivergence, run_replay
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.spyfall.bot import choose_move
from strife.games.spyfall.game import Spyfall

LOCATIONS = Spyfall.LOCATIONS
from strife.presentation.compiler import Compiler
from strife.presentation.components import (
    ActionRow,
    Button,
    LayoutView,
    Select,
    TextDisplay,
)
from strife.routing.cache import InMemoryPayloadCache
from strife.routing.custom_id import CustomIdEncoder

_ROOT = Path(__file__).resolve().parents[2]
_EMOJI = EmojiResolver(load_emoji_config(_ROOT / "config" / "emoji.yaml")).bind_game(
    "spyfall"
)


def _players(n: int, *, bots: set[int] | None = None) -> list[Player]:
    bots = bots or set()
    return [
        Player(
            seat=i,
            user_id=1000 + i,
            display_name=f"P{i}",
            is_bot=i in bots,
            bot_difficulty="medium" if i in bots else None,
        )
        for i in range(n)
    ]


def _game(n: int = 3, *, seed: int = 1, bots: set[int] | None = None) -> Spyfall:
    return Spyfall(_players(n, bots=bots), {}, random.Random(seed))


def _ctx(game: Spyfall, script: list) -> MockContext:
    return MockContext(game, emoji=_EMOJI, script=script)


async def _play(game: Spyfall, script: list):
    ctx = _ctx(game, script)
    try:
        outcome = await game.play(ctx)
    except ScriptExhausted as exc:
        return None, ctx, exc
    return outcome, ctx, None


def _view_text(view: LayoutView | None) -> str:
    if view is None:
        return ""
    parts: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, TextDisplay):
            parts.append(node.markdown_content)
        if isinstance(node, Button):
            parts.append(node.label)
        if isinstance(node, Select):
            if node.placeholder:
                parts.append(node.placeholder)
            for choice in node.choices:
                parts.append(choice.label)
                parts.append(choice.value)
        for child in getattr(node, "children", None) or []:
            walk(child)
        for item in getattr(node, "items", None) or []:
            walk(item)

    walk(view)
    return "\n".join(parts)


def _history(game: Spyfall) -> str:
    return " | ".join(game.history)


def _villagers(game: Spyfall) -> list[int]:
    return [seat for seat in range(len(game.players)) if seat != game.spy]


async def test_unanimous_guilty_survives_voter_leaving_after_voting() -> None:
    """Every guilty ballot was guilty, including the player who then left."""
    game = _game(3, seed=1)
    spy = game.spy
    accuser, quitter = _villagers(game)
    outcome, _ctx_obj, exhausted = await _play(
        game,
        [
            (accuser, "accuse", {"target": str(spy)}),
            (quitter, "vote_guilty", {}),
            (quitter, "forfeit", {"reason": "forfeit", "removed": True}),
            (accuser, "vote_guilty", {}),
        ],
    )
    history = _history(game)
    assert exhausted is None, history
    assert outcome is not None, history
    assert outcome.summary["winner_faction"] == "villagers", history
    assert any("was the Spy" in line for line in game.history), history
    assert outcome.results[spy] == Result.LOSS
    assert outcome.results[accuser] == Result.WIN
    assert outcome.results[quitter] == Result.LOSS


async def test_false_unanimous_accusation_survives_voter_leaving() -> None:
    """Same tally hole: an innocent who was unanimously accused should lose to the spy."""
    game = _game(4, seed=2)
    spy = game.spy
    accused, accuser, quitter = _villagers(game)
    outcome, _ctx_obj, exhausted = await _play(
        game,
        [
            (accuser, "accuse", {"target": str(accused)}),
            (spy, "vote_guilty", {}),
            (quitter, "vote_guilty", {}),
            (quitter, "forfeit", {"reason": "forfeit", "removed": True}),
            (accuser, "vote_guilty", {}),
        ],
    )
    history = _history(game)
    assert exhausted is None, history
    assert outcome is not None and outcome.summary["winner_faction"] == "spy", history


async def test_forfeit_instead_of_voting_still_convicts_the_spy() -> None:
    """Control: leaving *instead of* voting drops that seat, and the rest can convict."""
    game = _game(3, seed=3)
    spy = game.spy
    accuser, quitter = _villagers(game)
    outcome, _ctx_obj, exhausted = await _play(
        game,
        [
            (accuser, "accuse", {"target": str(spy)}),
            (quitter, "forfeit", {"reason": "forfeit", "removed": True}),
            (accuser, "vote_guilty", {}),
        ],
    )
    history = _history(game)
    assert exhausted is None, history
    assert outcome is not None
    assert outcome.summary["winner_faction"] == "villagers", history
    assert outcome.results[quitter] == Result.LOSS
    assert outcome.results[spy] == Result.LOSS
    assert outcome.results[accuser] == Result.WIN


async def test_vote_timeout_is_not_an_innocent_ballot() -> None:
    """SKIP/STRIKE deliver a system timeout. That is not a vote for innocent."""
    game = _game(3, seed=4)
    spy = game.spy
    accuser, voter = _villagers(game)
    _outcome, ctx, _exhausted = await _play(
        game,
        [
            (accuser, "accuse", {"target": str(spy)}),
            (voter, "vote_guilty", {}),
            (accuser, "timeout", {}),
        ],
    )
    history = _history(game)
    assert game.votes.get(accuser) != "innocent", history
    resolve = [m for m in ctx.recorded if m.source == "accusation_resolve"]
    assert resolve, history
    recorded = resolve[-1].args.get("votes", {})
    assert recorded.get(accuser) != "innocent", recorded


@pytest.mark.parametrize("reason", ["forfeit", "timeout"])
async def test_last_human_villager_leaving_does_not_award_both_factions(
    reason: str,
) -> None:
    """A villager leaving while a spy and another villager remain must not crown both sides."""
    for seed in range(30):
        game = _game(3, seed=seed, bots={1, 2})
        if game.spy == 0:
            continue
        outcome = game.forfeit_end_outcome(0, reason)
        view = await game.final_view(_ctx(game, []), outcome)
        blob = _view_text(view)
        results = {seat: outcome.results[seat] for seat in range(3)}
        spy = game.spy
        other = next(seat for seat in (1, 2) if seat != spy)
        detail = (
            f"reason={reason} results={results} summary={outcome.summary} "
            f"descriptions={outcome.player_descriptions}\n{blob}"
        )
        assert not (results[spy] == Result.WIN and results[other] == Result.WIN), detail
        assert game._name(spy) in blob, detail
        assert f"The spy was **{game._name(0)}**" not in blob, detail
        return
    pytest.fail("no seed placed the spy off seat 0")


async def test_spy_forfeit_still_awards_villagers() -> None:
    """Control: the spy forfeiting ends the game for the villagers."""
    for seed in range(20):
        game = _game(3, seed=seed, bots={1, 2})
        if game.spy != 0:
            continue
        outcome = game.forfeit_end_outcome(0, "forfeit")
        assert outcome.summary["winner_faction"] == "villagers"
        assert outcome.results[0] == Result.LOSS
        assert outcome.results[1] == Result.WIN
        assert outcome.results[2] == Result.WIN
        view = await game.final_view(_ctx(game, []), outcome)
        blob = _view_text(view)
        assert game._name(0) in blob
        assert "villagers won" in blob
        return
    pytest.fail("spy was never seat 0")


async def test_spy_leaving_before_the_first_prompt_ends_the_game() -> None:
    """A removal applied as a standalone row, not as an answer, still counts."""
    game = _game(4, seed=4)
    spy = game.spy
    script = [(spy, "forfeit", {"reason": "forfeit", "removed": True})]
    script += [(seat, "pass", {}) for _ in range(5) for seat in _villagers(game)]
    outcome, ctx, exhausted = await _play(game, script)
    history = _history(game)
    assert exhausted is None, history
    assert outcome is not None
    assert outcome.summary["winner_faction"] == "villagers", history
    assert outcome.results[spy] == Result.LOSS
    assert all(outcome.results[seat] == Result.WIN for seat in _villagers(game))
    assert [move.source for move in ctx.recorded] == ["forfeit", "setup"]


async def test_spy_leaving_right_after_a_failed_vote_ends_the_game() -> None:
    """The spy's removal lands after the last ballot and before the next prompt."""
    game = _game(4, seed=1)
    spy = game.spy
    accuser, accused, other = _villagers(game)
    outcome, _ctx_obj, exhausted = await _play(
        game,
        [
            (accuser, "accuse", {"target": str(accused)}),
            (spy, "vote_innocent", {}),
            (accuser, "vote_guilty", {}),
            (other, "vote_guilty", {}),
            (spy, "forfeit", {"reason": "forfeit", "removed": True}),
        ],
    )
    history = _history(game)
    assert exhausted is None, history
    assert outcome is not None
    assert outcome.summary["winner_faction"] == "villagers", history
    assert outcome.results[spy] == Result.LOSS


async def test_every_villager_leaving_before_a_prompt_awards_the_spy() -> None:
    game = _game(3, seed=2)
    spy = game.spy
    script = [
        (seat, "forfeit", {"reason": "forfeit", "removed": True})
        for seat in _villagers(game)
    ]
    outcome, _ctx_obj, exhausted = await _play(game, script)
    history = _history(game)
    assert exhausted is None, history
    assert outcome is not None
    assert outcome.summary["winner_faction"] == "spy", history
    assert outcome.results[spy] == Result.WIN


def test_vote_board_omits_players_who_already_left() -> None:
    game = _game(3, seed=5)
    game._drop_seat(1)
    game.accused_player = game.spy if game.spy != 1 else 0
    game.accuser = next(seat for seat in game.alive if seat != game.accused_player)
    blob = _view_text(game._voting_view(_ctx(game, [])))
    assert game._name(1) not in blob, blob


async def test_five_silent_rounds_award_the_spy() -> None:
    game = _game(3, seed=6)
    script = [
        (None, "timeout", {"reason": "timeout", "until": "any", "seats": [0, 1, 2]})
        for _ in range(5)
    ]
    outcome, _ctx_obj, exhausted = await _play(game, script)
    assert exhausted is None
    assert outcome is not None and outcome.summary["winner_faction"] == "spy"
    assert game.turn == 6
    assert outcome.results[game.spy] == Result.WIN


async def test_three_passes_do_not_end_the_round_early() -> None:
    game = _game(3, seed=7)
    _outcome, _ctx_obj, exhausted = await _play(
        game,
        [(0, "pass", {}), (1, "pass", {}), (2, "pass", {})],
    )
    assert exhausted is not None
    assert game.turn == 2
    assert not game._passes


async def test_full_pass_rounds_award_the_spy() -> None:
    game = _game(3, seed=8)
    script = [(seat, "pass", {}) for _round in range(5) for seat in range(3)]
    outcome, _ctx_obj, exhausted = await _play(game, script)
    assert exhausted is None, _history(game)
    assert outcome is not None and outcome.summary["winner_faction"] == "spy"
    assert any("Timer/turn limit" in line for line in game.history)


async def test_self_accuse_and_empty_guess_do_not_consume_the_action() -> None:
    game = _game(3, seed=9)
    spy = game.spy
    villager = _villagers(game)[0]
    _outcome, _ctx_obj, exhausted = await _play(
        game,
        [
            (villager, "accuse", {"target": str(villager)}),
            (spy, "guess_location", {}),
            (villager, "pass", {}),
        ],
    )
    assert exhausted is not None
    assert villager not in game._accused_seats
    assert game.turn == 1
    assert villager in game._passes
    public = "\n".join(_view_text(view) for view in _ctx_obj.updates)
    assert "cannot accuse yourself" in public
    assert "Choose a location first" in public


async def test_non_spy_guess_does_not_reveal_the_location() -> None:
    game = _game(3, seed=10)
    spy = game.spy
    villager = _villagers(game)[0]
    _outcome, ctx, exhausted = await _play(
        game,
        [
            (villager, "guess_location", {"location": game.location}),
            (villager, "pass", {}),
        ],
    )
    assert exhausted is not None
    public = "\n".join(_view_text(view) for view in ctx.updates)
    assert "Only the spy can guess" in public
    assert "Secret location" not in public
    assert "You are the spy" not in public
    assert f"**Location:** {game.location}" not in public
    spy_dm = "\n".join(_view_text(view) for seat, view in ctx.private if seat == spy)
    assert game.location not in spy_dm
    assert "You are the spy" in spy_dm


async def test_correct_and_wrong_guess_and_failed_vote() -> None:
    game = _game(3, seed=12)
    spy = game.spy
    outcome, ctx, exhausted = await _play(
        game, [(spy, "guess_location", {"location": game.location})]
    )
    assert exhausted is None and outcome is not None
    assert outcome.summary["winner_faction"] == "spy"
    assert outcome.results[spy] == Result.WIN
    clone = _game(3, seed=12)
    await run_replay(clone, ctx.recorded, emoji=_EMOJI, started_at=None)

    game = _game(3, seed=12)
    spy = game.spy
    wrong = next(loc for loc in LOCATIONS if loc != game.location)
    outcome, _ctx_obj, exhausted = await _play(
        game, [(spy, "guess_location", {"location": wrong})]
    )
    assert exhausted is None and outcome is not None
    assert outcome.summary["winner_faction"] == "villagers"
    assert game.location in _history(game)

    game = _game(3, seed=12)
    spy = game.spy
    accused, accuser = _villagers(game)
    _outcome, _ctx_obj, exhausted = await _play(
        game,
        [
            (accuser, "accuse", {"target": str(accused)}),
            (spy, "vote_guilty", {}),
            (accuser, "vote_innocent", {}),
            (accused, "pass", {}),
        ],
    )
    assert exhausted is not None
    assert accuser in game._accused_seats
    assert any("failed (1/2 guilty votes)" in line for line in game.history)
    assert game.accused_player is None
    assert game.turn == 1


async def test_spy_seat_is_spread_across_seeds() -> None:
    counts = [0, 0, 0, 0]
    for seed in range(400):
        counts[_game(4, seed=seed).spy] += 1
    assert min(counts) > 50, counts


async def test_bot_moves_are_legal_and_spies_do_not_guess() -> None:
    for seed in range(20):
        players = _players(5, bots=set(range(5)))
        game = Spyfall(players, {}, random.Random(seed))
        game.bot_rng = random.Random(seed)
        ctx = _ctx(game, [])
        view = game._discussion_view(ctx)
        for seat in range(5):
            player = players[seat]
            for difficulty in ("easy", "medium", "hard"):
                player.bot_difficulty = difficulty
                request = make_bot_request(
                    players,
                    view,
                    seat,
                    sources={"accuse", "guess_location", "pass"},
                )
                move = choose_move(game, request)
                validate_bot_move(request, move)
                if seat == game.spy:
                    assert move.source != "guess_location"
        game.accused_player = (game.spy + 1) % 5
        vote_view = game._voting_view(ctx)
        for seat in range(5):
            if seat == game.accused_player:
                continue
            request = make_bot_request(
                players,
                vote_view,
                seat,
                sources={"vote_guilty", "vote_innocent"},
            )
            move = choose_move(game, request)
            validate_bot_move(request, move)
            if seat == game.spy:
                assert move.source == "vote_guilty"


def _wrong(game: Spyfall) -> str:
    return next(loc for loc in LOCATIONS if loc != game.location)


def _random_script(game: Spyfall, rng: random.Random) -> list[tuple]:
    """Legal and illegal inputs that always reach a terminal position.

    Leftover rows after the game ends are fine. The script must not run out
    while ``play()`` is still waiting.
    """
    seats = list(range(len(game.players)))
    spy = game.spy
    villagers = [seat for seat in seats if seat != spy]
    script: list[tuple] = []
    for _ in range(rng.randint(0, 3)):
        actor = rng.choice(seats)
        kind = rng.randrange(3)
        if kind == 0:
            script.append((actor, "accuse", {"target": str(actor)}))
        elif kind == 1:
            script.append((actor, "guess_location", {}))
        elif actor == spy:
            script.append((actor, "pass", {}))
        else:
            script.append((actor, "guess_location", {"location": rng.choice(LOCATIONS)}))
    mode = rng.randrange(5)
    if mode == 0:
        script.append((spy, "guess_location", {"location": game.location}))
    elif mode == 1:
        script.append((spy, "guess_location", {"location": _wrong(game)}))
    elif mode == 2:
        accuser = rng.choice(villagers)
        accused = rng.choice([seat for seat in seats if seat != accuser])
        script.append((accuser, "accuse", {"target": str(accused)}))
        voters = [seat for seat in seats if seat != accused]
        for index, voter in enumerate(voters):
            source = "vote_innocent" if index == 0 else "vote_guilty"
            script.append((voter, source, {}))
        script.append((spy, "guess_location", {"location": _wrong(game)}))
    elif mode == 3:
        seat = rng.choice(seats)
        script.append((seat, "forfeit", {"reason": "forfeit", "removed": True}))
        if seat != spy:
            script.append((spy, "guess_location", {"location": _wrong(game)}))
    else:
        for _round in range(5):
            for seat in seats:
                script.append((seat, "pass", {}))
    return script


async def test_randomized_games_keep_secrets_and_scores() -> None:
    problems: list[str] = []
    for seed in range(30):
        rng = random.Random(seed)
        n = rng.randint(3, 8)
        bots = {seat for seat in range(n) if rng.random() < 0.35}
        if len(bots) == n:
            bots.discard(0)
        game = _game(n, seed=seed, bots=bots)
        game.bot_rng = random.Random(seed)
        script = _random_script(game, rng)
        ctx = _ctx(game, script)
        try:
            outcome = await game.play(ctx)
        except ScriptExhausted:
            problems.append(f"seed {seed} stalled: {_history(game)} script={len(script)}")
            continue
        except Exception as exc:  # noqa: BLE001
            problems.append(f"seed {seed} crashed: {exc!r}")
            continue
        location = outcome.summary["location"]
        spy = outcome.summary["spy"]
        for seat, view in ctx.private:
            body = _view_text(view)
            if seat == spy:
                if location in body or "Secret location" in body:
                    problems.append(f"seed {seed} spy DM leaked {location}")
                if "You are the spy" not in body:
                    problems.append(f"seed {seed} spy DM missing role")
            elif "Secret location" not in body or location not in body:
                problems.append(f"seed {seed} villager {seat} secret mismatch")
            elif "You are the spy" in body:
                problems.append(f"seed {seed} villager {seat} told they are the spy")
        villager_secrets = {
            _view_text(view)
            for seat, view in ctx.private
            if seat != spy
        }
        if len(villager_secrets) != 1:
            problems.append(f"seed {seed} villagers saw different secrets")
        public = "\n".join(_view_text(view) for view in ctx.updates)
        if "Secret location" in public or "You are the spy" in public:
            problems.append(f"seed {seed} public leak")
        if f"**Location:** {location}" in public:
            problems.append(f"seed {seed} replay-style location leaked on the live board")
        for seat, result in outcome.results.items():
            if seat in game.forfeited and result != Result.LOSS:
                problems.append(f"seed {seed} forfeiter {seat} is {result}")
        if spy in game.forfeited and outcome.summary["winner_faction"] == "spy":
            problems.append(f"seed {seed} forfeited spy won the faction")
        if seed % 5 == 0:
            clone = _game(n, seed=seed, bots=bots)
            try:
                await run_replay(clone, ctx.recorded, emoji=_EMOJI, started_at=None)
            except ReplayDivergence as exc:
                problems.append(f"seed {seed} replay diverged: {exc}")
    assert problems == []


async def test_eight_player_board_and_location_menu_fit_discord() -> None:
    assert len(LOCATIONS) == 25
    assert len(set(LOCATIONS)) == 25
    players = [
        Player(
            seat=i,
            user_id=1000 + i,
            display_name=f"Player{i:02d}{'W' * 24}",
            is_bot=False,
        )
        for i in range(8)
    ]
    game = Spyfall(players, {}, random.Random(11))
    ctx = _ctx(game, [])
    discussion = game._discussion_view(ctx)
    guess = game._guess_view(ctx) if hasattr(game, "_guess_view") else discussion
    game.accused_player = 0
    game.accuser = 1
    voting = game._voting_view(ctx)
    compiler = Compiler(
        _EMOJI,
        CustomIdEncoder(InMemoryPayloadCache(), signing_key=b"k" * 32),
    )
    for view in (discussion, guess, voting):
        compiler.compile(view, resource_id=1, prefix="g:")
        _limits(view)
    locations = _select_values(discussion, "location")
    targets = _select_values(discussion, "target")
    assert locations == list(LOCATIONS)
    assert len(targets) == 8


def _select_values(view: LayoutView, source: str) -> list[str]:
    found: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, Select) and node.source == source:
            found.extend(choice.value for choice in node.choices)
        for child in getattr(node, "children", None) or []:
            walk(child)
        for item in getattr(node, "items", None) or []:
            walk(item)

    walk(view)
    return found


async def test_bot_spy_name_is_not_double_bolded_on_the_final_board() -> None:
    game = _game(3, seed=1, bots={0, 1, 2})
    outcome = game._faction_outcome("villagers")
    set_mention_formatter(format_discord_mention)
    try:
        view = await game.final_view(_ctx(game, []), outcome)
    finally:
        set_mention_formatter(None)
    blob = _view_text(view)
    assert "****" not in blob, blob


def _limits(view: LayoutView) -> None:
    text_chars = 0

    def walk(node: object) -> None:
        nonlocal text_chars
        if isinstance(node, TextDisplay):
            text_chars += len(node.markdown_content)
        if isinstance(node, Button):
            assert len(node.label) <= 80, node.label
        if isinstance(node, ActionRow):
            buttons = [item for item in node.items if isinstance(item, Button)]
            selects = [item for item in node.items if isinstance(item, Select)]
            assert len(buttons) <= 5
            assert len(selects) <= 1
        if isinstance(node, Select):
            assert len(node.choices) <= 25
            for choice in node.choices:
                assert len(choice.label) <= 100
                assert len(choice.value) <= 100
        for child in getattr(node, "children", None) or []:
            walk(child)
        for item in getattr(node, "items", None) or []:
            walk(item)

    walk(view)
    assert text_chars <= 4000, text_chars
