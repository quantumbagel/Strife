"""Offline checks for live decisions, private choices and post-match reveals."""

import random
from pathlib import Path

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.players import Player
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.coup import Coup
from strife.games.liars_dice import LiarsDice
from strife.presentation.components import (
    ActionRow,
    TextDisplay,
    TextSize,
    form_fields,
    move_sources,
    query_sources,
    select_offers,
    walk_interactive,
)
from strife.presentation.emoji import EmojiResolver
from strife.presentation.mentions import install_discord_mentions


@pytest.fixture
def emoji():
    install_discord_mentions()
    path = Path(__file__).resolve().parents[1] / "config" / "emoji.yaml"
    return EmojiResolver(load_emoji_config(path))


def _players(count):
    return [Player(i, 1000 + i, f"Player {i + 1}") for i in range(count)]


def _panel(view):
    (container,) = view.containers
    title, *body = [c for c in container.children if isinstance(c, TextDisplay)]
    assert title.size_style == TextSize.HEADER
    assert (
        title.markdown_content.startswith("### ") and "\n" not in title.markdown_content
    )
    assert all(c.size_style == TextSize.BODY for c in body)
    text = "\n".join(c.markdown_content for c in body)
    assert "****" not in title.markdown_content + text
    assert len(title.markdown_content) + len(text) <= 4000
    return title.markdown_content, text


def _controls(view):
    children = view.containers[0].children
    roster = next(
        i
        for i, c in enumerate(children)
        if isinstance(c, TextDisplay) and c.markdown_content.startswith("**Players**")
    )
    assert not any(isinstance(c, ActionRow) for c in children[roster:])
    return {c.source: c for c in walk_interactive(view)}


async def test_dice_opening_and_private_rolls(emoji):
    game = LiarsDice(_players(4), {}, random.Random(42))
    ctx = MockContext(game, emoji=emoji.bind_game("liars_dice"), script=[])
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)
    (opening,) = ctx.updates
    title, body = _panel(opening)
    assert game.players[game.current].mention in title and "to bid first" in title
    assert "challenge" not in title.lower() and "liar" not in title.lower()
    assert "Current bid" not in body and "Selected bid:** 1 two (minimum)" in body
    assert "20 dice in play" in body and "1s are wild" in body
    controls = _controls(opening)
    assert controls["challenge"].disabled
    assert controls["bid"].payload == {"quantity": 1, "value": 2}
    assert query_sources(opening) == {"peek"}
    assert select_offers(opening)["value"].choices == ("2", "3", "4", "5", "6")
    # Discord rejects ordinary Unicode dice in a select's emoji.name field.
    assert all(choice.emoji is None for choice in controls["value"].choices)
    assert len(ctx.private) == 4
    for seat, dm in ctx.private:
        assert await game.handle_query(seat, "peek", ctx)
        assert dm == ctx.queries[-1]
        heading, hand = _panel(dm)
        roll = game._format_hand(ctx, game.hands[seat])
        assert "Your dice" in heading and roll in hand and roll not in body
        assert f"`{' '.join(map(str, sorted(game.hands[seat])))}`" in hand
        assert "1s are wild" in hand and not walk_interactive(dm)


async def test_dice_raise_selection_invalid_face_and_retry(emoji):
    game = LiarsDice(_players(4), {"wild_ones": False}, random.Random(42))
    ctx = MockContext(
        game,
        emoji=emoji.bind_game("liars_dice"),
        script=[
            (0, "bid", {"quantity": 3, "value": 4}),
            (1, "quantity", {"value": "4"}),
            (1, "value", {"value": "1"}),
            (1, "quantity", {"value": "3"}),
            (1, "value", {"value": "2"}),
            (1, "value", {"value": "6"}),
        ],
    )
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)
    _, minimum, _, selected, incomplete, retry, ready = ctx.updates
    title, body = _panel(minimum)
    assert "<@1001> to bid or call liar" in title
    assert "Current bid:** at least 3 fours by <@1000>" in body
    assert "Selected bid:** 3 fives (minimum)" in body and "No wilds" in body
    assert "Selected bid:** 4 ones · Minimum: 3 fives" in _panel(selected)[1]
    assert _controls(selected)["bid"].payload == {"quantity": 4, "value": 1}
    assert "Choose a higher face" in _panel(incomplete)[1]
    assert _controls(incomplete)["bid"].disabled
    assert _controls(incomplete)["bid"].payload is None
    assert _panel(retry)[0] == title and "not a legal raise" in _panel(retry)[1]
    assert _controls(ready)["bid"].payload == {"quantity": 3, "value": 6}
    assert not _controls(ready)["challenge"].disabled


async def test_dice_full_table_page_change_and_maximum(emoji):
    game = LiarsDice(_players(6), {"dice_count": 6}, random.Random(42))
    seat = game.current
    ctx = MockContext(
        game,
        emoji=emoji.bind_game("liars_dice"),
        script=[
            (seat, "quantity", {"value": "page:1"}),
            (seat, "quantity", {"value": "36"}),
            (seat, "value", {"value": "6"}),
            (seat, "bid", {"quantity": 36, "value": 6}),
        ],
    )
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)
    first, second, _, draft, maximum = ctx.updates
    assert "36 dice in play" in _panel(first)[1]
    assert "24–36" in _panel(second)[1]
    assert _controls(first)["bid"].payload == _controls(second)["bid"].payload
    assert select_offers(second)["quantity"].choices[0] == "page:0"
    assert "36 sixes" in _panel(draft)[1]
    assert _controls(draft)["bid"].payload == {"quantity": 36, "value": 6}
    title, body = _panel(maximum)
    assert "Call Liar!" in title and "Max bid" in body and "Selected" not in body
    assert not select_offers(maximum)
    assert (
        _controls(maximum)["bid"].disabled
        and not _controls(maximum)["challenge"].disabled
    )


async def test_dice_new_roll_is_private_and_latest_event_is_not_part_of_old_roll(emoji):
    players = _players(4)
    players[2] = Player(2, None, "Robin", True, "easy")
    game = LiarsDice(players, {}, random.Random(42))
    ctx = MockContext(
        game,
        emoji=emoji.bind_game("liars_dice"),
        script=[(0, "bid", {"quantity": 20, "value": 6}), (1, "challenge", {})],
    )
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)
    reveal, opening = ctx.updates[-2:]
    assert "Challenge succeeded" in _panel(reveal)[0]
    assert "<@1000> loses 1 die" in _panel(reveal)[1]
    assert "to bid first" in _panel(opening)[0]
    game.remove_player(2)
    _, body = _panel(game._round_view(ctx))
    current, previous = body.split("**Last round**")
    assert "19 dice in play" in current and "Left · 5 dice in play" in current
    assert "**Robin** (easy) left the game." in current and "left" not in previous
    assert "Bid too high" in previous and "All dice revealed" in previous
    for seat, hand in game.hands.items():
        assert game._format_hand(ctx, hand) not in current
        assert game._format_hand(ctx, game.last_reveal["hands"][seat]) in previous


async def test_dice_replay_separates_challenge_from_next_turn_and_final(emoji):
    def new_game():
        return LiarsDice(_players(2), {"dice_count": 1}, random.Random(42))

    game = new_game()
    ctx = MockContext(
        game,
        emoji=emoji.bind_game("liars_dice"),
        script=[(0, "bid", {"quantity": 2, "value": 6}), (1, "challenge", {})],
    )
    outcome = await game.play(ctx)
    reveal = ctx.updates[-1]
    title, body = _panel(reveal)
    assert "Challenge failed" in title and "<@1001> is eliminated" in body
    assert "Bid held" in body and "Actual: 2 matches (1 wild)" in body
    final = await game.final_view(ctx, outcome)
    assert "<@1000> wins" in _panel(final)[0] and "Last round" in _panel(final)[1]
    frames = await run_replay(
        new_game(), ctx.recorded, emoji=ctx.emoji, started_at=None
    )
    assert all(not walk_interactive(f.view) for f in frames)
    assert "Revealed hands" in _panel(frames[0].view)[1]
    assert frames[-2].view == reveal and frames[-1].view == final


async def test_coup_action_target_and_readable_hidden_roster(emoji):
    game = Coup(_players(4), {}, random.Random(42))
    ctx = MockContext(game, emoji=emoji.bind_game("coup"), script=[])
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)
    (opening,) = ctx.updates
    title, body = _panel(opening)
    assert game.players[game.current].mention in title and "to act" in title
    assert body.count("`[Card]`") == 8
    assert all(role.title() not in body for role in game.ROLES)
    assert all(
        not line.startswith("-#") for line in body.splitlines() if "[Card]" in line
    )
    assert "Steal" in _controls(opening)["target"].placeholder
    assert move_sources(opening) == {"submit_action"} and query_sources(opening) == {
        "peek"
    }
    assert form_fields(opening)["target"].choices == ("1", "2", "3")
    assert await game.handle_query(0, "peek", ctx)
    assert all(role.title() in _panel(ctx.queries[-1])[1] for role in game.hands[0])
    game.coins[0] = 10
    forced = game._public_board_view(ctx)
    assert "Coup required" in _panel(forced)[0]
    assert form_fields(forced)["action"].default == "coup"
    assert _controls(forced)["target"].placeholder == "Choose a target"


async def test_coup_claim_target_block_and_pass(emoji):
    game = Coup(_players(4), {}, random.Random(42))
    ctx = MockContext(
        game,
        emoji=emoji.bind_game("coup"),
        script=[
            (0, "submit_action", {"action": "steal", "target": "2"}),
            (1, "pass", {}),
            (2, "pass", {}),
            (3, "pass", {}),
            (2, "block_ambassador", {}),
        ],
    )
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)
    _, claim, block, challenge = ctx.updates
    assert "All but <@1000>: challenge or pass" in _panel(claim)[0]
    assert "claims **Captain** to steal from <@1002>" in _panel(claim)[1]
    assert "<@1002> to block or pass" in _panel(block)[0]
    assert move_sources(block) == {"block_captain", "block_ambassador", "pass"}
    assert "All but <@1002>: challenge the block or pass" in _panel(challenge)[0]
    assert "claims **Ambassador** to block" in _panel(challenge)[1]
    assert move_sources(claim) == move_sources(challenge) == {"challenge", "pass"}
    assert _controls(challenge)["challenge"].label == "Challenge Block"
    replay = game.render_replay(ctx, challenge)
    assert _panel(replay)[0] == _panel(challenge)[0] and not walk_interactive(replay)


@pytest.mark.parametrize("phase", ["exchange", "lose_influence"])
async def test_coup_only_the_acting_player_gets_private_options(emoji, phase):
    game = Coup(_players(4), {}, random.Random(42))
    ctx = MockContext(game, emoji=emoji.bind_game("coup"))
    game.state_phase = phase
    game.current_actor = 0
    game.current_loser = 1
    game.exchange_options[0] = game.hands[0] + ["captain", "captain"]
    seat = 0 if phase == "exchange" else 1
    source = f"{phase}_open"
    public = game._public_board_view(ctx)
    assert game.players[seat].mention in _panel(public)[0]
    assert query_sources(public) == {source, "peek"} and not move_sources(public)
    assert not any(role.title() in _panel(public)[1] for role in game.ROLES)
    assert await game.handle_query(2, source, ctx)
    assert not walk_interactive(ctx.queries[-1])
    assert await game.handle_query(seat, source, ctx)
    private = ctx.queries[-1]
    title, body = _panel(private)
    if phase == "exchange":
        assert "Keep 2 cards" in title
        keep = form_fields(private)["keep"]
        assert (
            keep.choices == ("0", "1", "2", "3")
            and keep.min_values == keep.max_values == 2
        )
        assert move_sources(private) == {"exchange_select"}
    else:
        assert "Lose influence" in title and "publicly" in body
        assert select_offers(private)["lose_influence_select"].choices == ("0", "1")


async def test_coup_final_and_replay_preserve_visibility_and_limit_history(emoji):
    def new_game():
        game = Coup(_players(2), {}, random.Random(42))
        game.current = 0
        game.coins[0] = 7
        game.revealed[1].append(game.hands[1].pop())
        game.history = [f"Event {i}" for i in range(200)] + ["x" * 3500, "Last event"]
        return game

    game = new_game()
    ctx = MockContext(
        game,
        emoji=emoji.bind_game("coup"),
        script=[(0, "submit_action", {"action": "coup", "target": "1"})],
    )
    outcome = await game.play(ctx)
    final = await game.final_view(ctx, outcome)
    for view in (ctx.updates[0], final):
        _, body = _panel(view)
        assert "Last event" in body and "Event 0" not in body and "xxx" not in body
    assert (
        "<@1000> wins" in _panel(final)[0] and _panel(final)[1].count("`[Card]`") == 2
    )
    assert not walk_interactive(final) and game.history == outcome.summary["history"]
    frames = await run_replay(
        new_game(), ctx.recorded, emoji=ctx.emoji, started_at=None
    )
    assert _panel(frames[-1].view)[0] == _panel(final)[0]
    for frame in frames:
        assert not walk_interactive(frame.view)
        assert "`[Card]`" not in _panel(frame.view)[1]
