"""Offline history cards, signed navigation, and rematch refreshes."""

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from strife.config import load_app_config
from strife.engine.players import GameOutcome, Player, Result
from strife.lifecycle.rematch import RematchManager
from strife.lifecycle.results import build_results_view
from strife.persistence.repositories import (
    MatchDetail,
    MatchPlayer,
    UserMatchSummary,
    UserStats,
)
from strife.presentation.compiler import Compiler
from strife.presentation.emoji import EmojiResolver
from strife.replay.profile import ProfileService
from strife.replay.view import build_replay_view
from strife.routing import prefixes as P
from strife.routing.cache import InMemoryPayloadCache
from strife.routing.custom_id import CustomIdEncoder

NOW = datetime(2026, 1, 1, tzinfo=UTC)
USER = SimpleNamespace(id=123456789012345678, display_name="Morgan")


@pytest.fixture
def profile():
    config = load_app_config(Path(__file__).resolve().parents[1] / "config")
    encoder = CustomIdEncoder(InMemoryPayloadCache(), signing_key=b"offline-history")
    compiler = Compiler(EmojiResolver(config.emoji), encoder)
    registry = Mock()
    registry.metadata.return_value.name = "Tic Tac Toe"
    return ProfileService(AsyncMock(), AsyncMock(), compiler, config.text, registry)


def _card(profile, view):
    compiled = profile.compiler.compile(view, resource_id=USER.id, prefix=P.PROF_NAV)
    body = []
    controls = {}
    for item in compiled.walk_children():
        if isinstance(item, discord.ui.TextDisplay):
            body.append(item.content)
        elif getattr(item, "custom_id", None):
            route = profile.compiler.encoder.decode(item.custom_id)
            controls[route.source] = (route, item)
    return "\n".join(body), controls


def _match(code, result, **kwargs):
    return UserMatchSummary(
        id=42,
        code=code,
        game_key="tictactoe",
        status="completed",
        created_at=NOW,
        total_turns=1,
        result=result,
        outcome=kwargs,
        seat_index=0,
        player_count=2,
    )


def _profile(profile, matches, *, game=None, pages=1):
    return _card(
        profile,
        profile._build_view(
            USER,
            game=game,
            page=0,
            pages=pages,
            matches=matches,
            stats=UserStats(played=len(matches)),
            rate=0,
        ),
    )


async def test_empty_history_has_a_catalog_action_without_stats_or_pager(profile):
    body, controls = _profile(profile, [])
    assert USER.display_name in body
    assert profile.text.get("profile.no_matches") in body
    assert profile.text.get("profile.stats_title") not in body
    assert set(controls) == {"catalog"}
    route, button = controls["catalog"]
    assert route.prefix == P.CAT_NAV and route.payload == {"page": 0}
    assert button.label == profile.text.get("errors.browse_games")
    assert button.style == discord.ButtonStyle.primary

    filtered, controls = _profile(profile, [], game="tictactoe")
    assert "Tic Tac Toe" in filtered
    assert set(controls) == {"catalog", "clear_filter"}
    assert controls["clear_filter"][0].payload == {
        "user": USER.id,
        "game": None,
        "page": 0,
    }


async def test_history_names_games_and_uses_the_seat_result_even_with_custom_copy(
    profile,
):
    matches = [
        _match("ABC234", "loss", player_descriptions={"0": "Out of time"}),
        _match("DEF567", "draw", summary={"player_descriptions": {"0": "Stalemate"}}),
        _match("GHT789", "win"),
    ]
    body, controls = _profile(profile, matches)
    assert body.count("Tic Tac Toe") == len(matches)
    for icon, label in [
        ("error", "Out of time"),
        ("hmm", "Stalemate"),
        ("success", "Win"),
    ]:
        assert f"{profile.compiler.emoji.get(icon)} {label}" in body
    assert profile.text.get("profile.recent") in body
    assert set(controls) == {"open"}
    route, select = controls["open"]
    assert route.prefix == P.R_NAV
    assert [option.value for option in select.options] == [m.code for m in matches]
    assert all(m.code in body for m in matches)


async def test_profile_pages_jump_and_clear_keep_the_viewed_user(profile):
    match = _match("ABC234", "win")
    _, controls = _profile(profile, [match], game="tictactoe", pages=3)
    for source, page in [("prev", 0), ("jump", 0), ("next", 1)]:
        route, button = controls[source]
        assert route.prefix == P.PROF_NAV
        assert route.payload["user"] == USER.id
        assert route.payload["game"] == "tictactoe"
        assert route.payload["page"] == page
        assert button.disabled == (source == "prev")

    interaction = Mock(user=SimpleNamespace(id=77), guild_id=91)
    interaction.response.is_done.return_value = True
    interaction.response.send_modal = AsyncMock()
    interaction.client.get_user.return_value = None
    interaction.client.fetch_user = AsyncMock(return_value=USER)
    profile.show = AsyncMock()
    await profile.navigate(interaction, controls["next"][0])
    interaction.client.fetch_user.assert_awaited_once_with(USER.id)
    profile.show.assert_awaited_once_with(interaction, USER, "tictactoe", 1, edit=True)

    jump = controls["jump"][0]
    assert jump.payload["jump"] and jump.payload["pages"] == 3
    await profile.open_jump_modal(interaction, jump)
    modal = interaction.response.send_modal.await_args.args[0]
    modal.page_input._value = "3"
    await modal.on_submit(interaction)
    profile.show.assert_awaited_with(interaction, USER, "tictactoe", 2, edit=True)
    await profile.navigate(interaction, controls["clear_filter"][0])
    profile.show.assert_awaited_with(interaction, USER, None, 0, edit=True)


def _results(profile, **kwargs):
    return _card(
        profile,
        build_results_view(
            game_name="Chess",
            game_key="chess",
            thread_id=93,
            text=profile.text,
            emoji=profile.compiler.emoji,
            **kwargs,
        ),
    )


async def test_rematch_refresh_keeps_code_routes_and_deadline_out_of_label(profile):
    players = [Player(0, 11, "A"), Player(1, 22, "B")]
    outcome = GameOutcome(
        {0: Result.DRAW, 1: Result.DRAW}, {"winner": None}, "Stalemate", {}
    )
    session = SimpleNamespace(
        _match_code="ABC234",
        players=players,
        game_key="chess",
        guild_id=8,
        game=SimpleNamespace(metadata=SimpleNamespace(name="Chess"), players=players),
        surface=SimpleNamespace(compiler=profile.compiler),
        lobby_surface=AsyncMock(),
        lobby_channel_id=9,
        settings={},
    )
    registries = Mock()
    registries.get_game.return_value = session
    manager = RematchManager(registries, Mock(), profile.text)
    manager.start_offer(93, 42, outcome)
    initial, _ = _results(
        profile,
        players=players,
        outcome=outcome,
        match_code=session._match_code,
        match_id=42,
        rematch_expires_at=session.rematch_expires_at,
    )
    assert f"<t:{session.rematch_expires_at}:R>" in initial
    assert f"{profile.compiler.emoji.get('hmm')} **Stalemate**" in initial
    assert "#ABC234" in initial

    await manager.vote(93, 11)
    updated, controls = _card(profile, session.lobby_surface.update.await_args.args[0])
    assert updated == initial
    vote, button = controls["vote"]
    assert vote.prefix == P.REMATCH and vote.resource_id == 93
    assert button.label == profile.text.get("match.rematch_progress", count=1, total=2)
    assert "<t:" not in button.label
    replay = controls["open"][0]
    assert replay.prefix == P.R_NAV and replay.resource_id == 42
    assert replay.payload == {"frame": 0, "fresh": True}

    manager._offers[93].expires = 0
    await manager.expire_stale()
    expired, controls = _card(profile, session.lobby_surface.update.await_args.args[0])
    assert "#ABC234" in expired and "<t:" not in expired
    assert profile.text.get("match.rematch_expired") in expired
    assert controls["vote"][1].disabled and not controls["open"][1].disabled


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        (
            {"rematch_disabled": True, "replay_disabled": True, "match_id": 0},
            "rematch_unsaved",
        ),
        ({"rematch_restarting": True, "match_id": 42}, "rematch_restarting"),
        ({"rematch_starting": True, "match_id": 42}, "rematch_starting"),
        ({"removed_seats": {0}, "match_id": 42}, "rematch_no_players"),
    ],
)
async def test_disabled_rematch_explains_why_in_body(profile, flags, reason):
    body, controls = _results(
        profile,
        players=[Player(0, 11, "A")],
        outcome=GameOutcome({}, {}, "Ended", {}),
        **flags,
    )
    assert profile.text.get(f"match.{reason}") in body
    assert controls["vote"][1].disabled
    assert controls["vote"][1].label == profile.text.get("match.rematch_label")
    assert "#42" not in body


async def test_replay_has_one_caption_and_keeps_navigation_bound_to_the_opener(profile):
    match = MatchDetail(
        id=42,
        code="ABC234",
        game_key="chess",
        status="completed",
        created_at=NOW,
        outcome={"summary": {"winner": 0}},
        total_turns=4,
        log_format=1,
        players=[MatchPlayer(0, 11, False, None, "A", None, "win")],
    )
    view = build_replay_view(
        match,
        1,
        4,
        owner_id=77,
        turn_label="Step 1",
        timestamp=NOW,
        text=profile.text,
        game_name="Chess",
        emoji=profile.compiler.emoji,
    )
    body, controls = _card(profile, view)
    assert "#ABC234" in body and "<@11>" in body
    assert "Outcome:" not in body and "Step 1" not in body
    assert body.count("Action 2/4") == 1 and body.count("<t:") == 1
    assert all(route.payload["owner"] == 77 for route, _ in controls.values())
    assert controls["jump"][0].payload == {
        "owner": 77,
        "jump": True,
        "total": 4,
        "frame": 1,
    }
    assert controls["next"][0].payload["frame"] == 2


async def test_bot_winner_preserves_name_markup_without_nested_bold(profile):
    match = MatchDetail(
        id=42,
        code="ABC234",
        game_key="tictactoe",
        status="completed",
        created_at=NOW,
        outcome={"summary": {"winner": 0}},
        total_turns=5,
        log_format=1,
        players=[MatchPlayer(0, None, True, None, "Player 1", None, "win")],
    )
    replay = build_replay_view(
        match,
        0,
        6,
        owner_id=77,
        text=profile.text,
        game_name="Tic-Tac-Toe",
        emoji=profile.compiler.emoji,
    )
    body, _ = _card(profile, replay)
    verdict = next(line for line in body.splitlines() if "Winner:" in line)
    assert verdict.endswith("**Player 1**")
    assert verdict.count("**") == 2


async def test_single_frame_loss_is_not_labeled_as_a_draw(profile):
    match = MatchDetail(
        id=42,
        code="ABC234",
        game_key="chess",
        status="completed",
        created_at=NOW,
        outcome={},
        total_turns=0,
        log_format=1,
        players=[MatchPlayer(0, 11, False, None, "A", None, "loss")],
    )
    view = build_replay_view(
        match,
        0,
        1,
        owner_id=77,
        turn_label="Final",
        text=profile.text,
        game_name="Chess",
        emoji=profile.compiler.emoji,
    )
    body, controls = _card(profile, view)
    assert f"{profile.compiler.emoji.get('error')} **Loss**" in body
    assert body.count("Action 1/1") == 1 and "Final" in body
    assert not controls
