"""Offline coverage of the public board, private prompts and read-only reveals."""

import random
from pathlib import Path

import pytest

from strife.config.emoji import EmojiEntry, load_emoji_config
from strife.engine.players import Player
from strife.engine.replay import run_replay
from strife.engine.testing import MockContext, ScriptExhausted
from strife.games.mafia import Mafia
from strife.games.spyfall import Spyfall
from strife.presentation.components import (
    LayoutView,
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


def _panel(view: LayoutView) -> tuple[str, str]:
    (container,) = view.containers
    title, *body = [c for c in container.children if isinstance(c, TextDisplay)]
    assert title.size_style == TextSize.HEADER
    assert title.markdown_content.startswith("### ")
    assert "\n" not in title.markdown_content
    assert all(c.size_style == TextSize.BODY for c in body)
    return title.markdown_content, "\n".join(c.markdown_content for c in body)


async def test_spyfall_discussion_and_private_cards(emoji):
    game = Spyfall(_players(5), {}, random.Random(42))
    ctx = MockContext(game, emoji=emoji.bind_game("spyfall"), script=[])
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)
    (board,) = ctx.updates
    title, body = _panel(board)
    assert "Round 1 of 5" in title and "Discussion" in title
    assert "Secret location" not in body and "Revealed" not in body
    assert all(name in body for name in game.LOCATIONS)
    assert len(body.splitlines()) < 12
    assert all(label in body for label in ("Accuse", "Guess Location", "Pass"))
    assert move_sources(board) == {"accuse", "guess_location", "pass"}
    assert query_sources(board) == {"peek"}
    fields = form_fields(board)
    assert fields["location"].choices == tuple(game.LOCATIONS)
    assert fields["target"].choices == tuple(str(i) for i in range(5))

    assert len(ctx.private) == 5
    for seat, dm in ctx.private:
        assert await game.handle_query(seat, "peek", ctx)
        assert ctx.queries[-1] == dm
        title, body = _panel(dm)
        if seat == game.spy:
            assert "You are the spy" in title and game.location not in title + body
        else:
            assert f"Secret location: **{game.location}**" in body


async def test_spyfall_accusation_and_replay_results(emoji):
    def new_game():
        players = _players(5)
        players[2] = Player(2, None, "Robin", True, "easy")
        return Spyfall(players, {}, random.Random(42))

    game = new_game()
    script = [(1, "accuse", {"target": "2"})]
    script.extend((seat, "vote_guilty", {}) for seat in (0, 1, 3, 4))
    ctx = MockContext(game, emoji=emoji.bind_game("spyfall"), script=script)
    outcome = await game.play(ctx)
    vote = ctx.updates[-1]
    title, body = _panel(vote)
    assert "Round 1" in title and "Accusation" in title
    assert "Is **Robin** (easy) the spy?" in body
    assert "unanimous" in body and "accuser" in body
    voters = body.split("**Voters**")[1]
    assert "Robin" not in voters
    assert all(game.players[i].mention in voters for i in (0, 1, 3, 4))
    assert move_sources(vote) == {"vote_guilty", "vote_innocent"}
    assert query_sources(vote) == {"peek"}
    final = await game.final_view(ctx, outcome)
    title, body = _panel(final)
    assert "The spy won" in title and game.location not in title
    assert game.location in body and body.count(game.players[game.spy].mention) == 1
    assert game.history == outcome.summary["history"]
    assert not walk_interactive(final)

    frames = await run_replay(
        new_game(), ctx.recorded, emoji=ctx.emoji, started_at=None
    )
    assert [f.turn_label for f in frames] == ["Round 1", "Accusation vote", "Final"]
    assert all(not walk_interactive(f.view) for f in frames)
    assert "Revealed" in _panel(frames[0].view)[1]
    assert _panel(frames[-1].view)[0] == title
    assert _panel(frames[-1].view)[1].count("**Guilty**") == 4


def test_mafia_specialist_icons_prefer_plugin_art_over_setting_icons(emoji):
    game = Mafia(_players(6), {}, random.Random(42))
    ctx = MockContext(game, emoji=emoji.bind_game("mafia"))
    entries = emoji.config.entries
    for role in ("doctor", "detective"):
        entries[f"mafia_{role}"] = EmojiEntry(fallback="wrong icon")
        entries[f"enable_{role}"] = EmojiEntry(id=111)
        assert game._role_emoji(ctx, role) == f"<:enable_{role}:111>"
        entries[f"mafia_{role}"].id = 222
        assert game._role_emoji(ctx, role) == f"<:mafia_{role}:222>"


async def test_mafia_role_cards_and_night_actions_are_seat_private(emoji):
    game = Mafia(_players(6), {}, random.Random(42))
    ctx = MockContext(game, emoji=emoji.bind_game("mafia"), script=[])
    with pytest.raises(ScriptExhausted):
        await game.play(ctx)
    opening, night = ctx.updates
    assert query_sources(opening) == {"peek"}
    assert query_sources(night) == {"peek", "night_act"}
    for board in ctx.updates:
        title, body = _panel(board)
        assert "Night 1" in title and "Dealt setup:" in body
        assert not move_sources(board)
        assert "Your role:" not in body and "Mafia teammates" not in body
        assert all(body.count(player.mention) == 1 for player in game.players)
        assert all(f"**{role.title()}**" not in body for role in game.role.values())

    for seat, role in game.role.items():
        card, *actions = [dm for owner, dm in ctx.private if owner == seat]
        title, body = _panel(card)
        assert f"Your role: {role.title()}" in title
        assert (
            next(r.instructions for r in game.metadata.roles if r.key == role) in body
        )
        assert ("Mafia teammates" in body) == (role == "mafia")
        assert await game.handle_query(seat, "peek", ctx)
        assert ctx.queries[-1] == card
        assert await game.handle_query(seat, "night_act", ctx)
        action = ctx.queries[-1]
        if role == "villager":
            assert not actions and not walk_interactive(action)
            assert "No Night Action" in _panel(action)[0]
            continue
        assert actions == [action]
        heading, prompt = _panel(action)
        assert "Night 1" in heading and role.title() in prompt
        assert heading.split(" Night")[0] == title.split(" Your role:")[0]
        source = {"mafia": "kill", "doctor": "protect", "detective": "investigate"}[
            role
        ]
        assert move_sources(action) == {source}
        assert select_offers(action)[source].choices == tuple(
            str(s) for s, r in game.role.items() if role != "mafia" or r != "mafia"
        )


async def test_mafia_day_vote_findings_and_replay(emoji):
    def new_game():
        return Mafia(_players(6), {}, random.Random(42))

    game = new_game()
    # Detective 0 investigates Mafia 1. Villager 3 dies at night; 5 loses the vote.
    script = [
        (0, "investigate", {"value": "1"}),
        (1, "kill", {"value": "3"}),
        (2, "protect", {"value": "2"}),
        (4, "kill", {"value": "3"}),
    ]
    script.extend((s, "vote", {"value": "5"}) for s in (0, 1, 2, 4, 5))
    ctx = MockContext(game, emoji=emoji.bind_game("mafia"), script=script)
    outcome = await game.play(ctx)
    day = ctx.updates[-1]
    title, body = _panel(day)
    assert "Day 1" in title and "Vote" in title
    assert "Night 1:" in body and "Remaining Players (5)" in body
    assert "Skip" in body and "tie means no lynch" in body
    assert select_offers(day)["vote"].choices == ("0", "1", "2", "4", "5", "skip")
    assert query_sources(day) == {"peek"}
    assert "is **MAFIA**" not in body and "Roles Revealed" not in body
    seat, result = ctx.private[-1]
    assert seat == 0
    heading, finding = _panel(result)
    assert "Night 1" in heading and "is **MAFIA**" in finding
    for seat in game.role:
        await game.handle_query(seat, "peek", ctx)
        assert (finding in _panel(ctx.queries[-1])[1]) == (seat == 0)

    final = await game.final_view(ctx, outcome)
    title, body = _panel(final)
    assert "Mafia wins" in title and "Roles Revealed" in body
    assert all(f"**{role.title()}**" in body for role in game.role.values())
    frames = await run_replay(
        new_game(), ctx.recorded, emoji=ctx.emoji, started_at=None
    )
    assert [f.turn_label for f in frames] == ["Night 1", "Day 1", "Final"]
    assert all(not walk_interactive(f.view) for f in frames)
    assert "Roles Revealed" in _panel(frames[0].view)[1]
    assert frames[-1].view == final
