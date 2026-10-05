"""Prove harness capabilities: config merge, Discord-side events, drivers."""

from __future__ import annotations

import random
from pathlib import Path

import pytest
import yaml

from tests.harness.bot import (
    DEFAULT_PLAY_HANG_SECONDS,
    DEFAULT_TURN_TIMEOUT_SECONDS,
    DEFAULT_TURN_WARNING_SECONDS,
    BotHarness,
    configure_games,
)
from tests.harness.driver import is_finished_status, play_until_finished, start_match
from tests.harness.render import buttons, describe, text

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]

_REPO_GAMES = Path(__file__).resolve().parents[2] / "config" / "games.yaml"

_ENABLED_PLAY = (
    ("tictactoe", 1, 0),
    ("connect_four", 1, 0),
    ("coup", 1, 0),
    ("liars_dice", 1, 0),
    ("mafia", 1, 2),
    ("spyfall", 1, 1),
    ("chess", 1, 0),
)

_PROBE_TOML = """\
key = "probe"
version = "1.0.0"
platform_version = "3.0.0"
dependencies = []
"""

_PROBE_INIT = "from .game import Probe\nGAME = Probe\n"

_PROBE_GAME = """\
from strife.engine import (
    BotRequest,
    BotSpec,
    GameContext,
    GameOutcome,
    Move,
    PlayerCount,
    PlayerOrder,
    Result,
    TurnBasedGame,
    game_metadata_from,
)
from strife.presentation.components import ActionRow, Button, ButtonStyle, LayoutView
from strife.presentation.game_ui import action_status, add_controls, game_container


@game_metadata_from(
    key="probe",
    name="Probe",
    summary="Harness probe plugin",
    description="Tiny installed plugin used to exercise harness boot/restart.",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.RANDOM,
    bots=(BotSpec("easy", "Passes"),),
)
class Probe(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None:
        if move.source == "pass" and move.actor_seat is not None:
            self.current = 1 - move.actor_seat

    async def play(self, ctx: GameContext) -> GameOutcome:
        seat = self.current
        await self.take_turn(
            ctx,
            {"pass"},
            lead=action_status(ctx, self.players[seat]),
        )
        opponent = 1 - seat
        return GameOutcome(
            results={seat: Result.WIN, opponent: Result.LOSS},
            summary={"winner": seat},
            description="probe finished",
            player_descriptions={seat: "Won", opponent: "Lost"},
        )

    def render(self, ctx: GameContext, *, lead=None, prefix_emoji=None) -> LayoutView:
        view = LayoutView()
        container = game_container(ctx, lead=lead, prefix_emoji=prefix_emoji)
        row = ActionRow()
        row.add_button(Button(source="pass", label="Pass", style=ButtonStyle.PRIMARY))
        add_controls(container, ctx, row)
        view.add_container(container)
        return view

    async def bot_move(self, request: BotRequest) -> Move:
        return Move(actor_seat=request.seat, source="pass", args={})
"""


def _write_probe(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.toml").write_text(_PROBE_TOML, encoding="utf-8")
    (dest / "__init__.py").write_text(_PROBE_INIT, encoding="utf-8")
    (dest / "game.py").write_text(_PROBE_GAME, encoding="utf-8")


def _games_yaml(harness: BotHarness) -> dict:
    data = yaml.safe_load(
        (harness.config_dir / "games.yaml").read_text(encoding="utf-8")
    )
    assert isinstance(data, dict)
    return data


async def _assert_replay(harness: BotHarness, code: str) -> None:
    result = await harness.alice.slash(
        "strife", subcommand="replay", match=code, channel=harness.games_channel_id
    )
    payloads = [
        p for p in (result.message, *result.followups, *harness.alice.ephemerals()) if p
    ]
    blob = "\n".join(text(p) for p in payloads)
    assert code in blob
    assert harness.shows(blob, "replay.action_label") or any(
        b.source in {"next", "last", "first"} for p in payloads for b in buttons(p)
    )


def test_configure_games_merges_without_dropping_catalog(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    src = yaml.safe_load(_REPO_GAMES.read_text(encoding="utf-8"))
    (config_dir / "games.yaml").write_text(
        yaml.safe_dump(src, sort_keys=False), encoding="utf-8"
    )
    configure_games(
        config_dir,
        defaults={
            "turn_timeout_seconds": 5,
            "turn_warning_seconds": 2,
            "play_hang_seconds": 8,
        },
        games={"tictactoe": {"settings_overrides": {"first_move": "creator"}}},
    )
    data = yaml.safe_load((config_dir / "games.yaml").read_text(encoding="utf-8"))
    assert data["games"]["connect_four"]["enabled"] is True
    assert data["games"]["test"]["enabled"] is False
    assert data["games"]["coup"]["enabled"] is True
    assert data["defaults"]["turn_timeout_seconds"] == 5
    assert data["games"]["tictactoe"]["settings_overrides"]["first_move"] == "creator"
    assert data["games"]["tictactoe"]["enabled"] is True


async def test_default_harness_keeps_repo_games_and_short_timers(
    harness: BotHarness,
) -> None:
    data = _games_yaml(harness)
    repo = yaml.safe_load(_REPO_GAMES.read_text(encoding="utf-8"))
    assert set(data["games"]) == set(repo["games"])
    assert data["games"]["test"]["enabled"] is False
    assert data["games"]["connect_four"]["enabled"] is True
    assert data["defaults"]["turn_timeout_seconds"] == DEFAULT_TURN_TIMEOUT_SECONDS
    assert data["defaults"]["turn_warning_seconds"] == DEFAULT_TURN_WARNING_SECONDS
    assert data["defaults"]["play_hang_seconds"] == DEFAULT_PLAY_HANG_SECONDS
    assert data["games"]["tictactoe"]["settings_overrides"]["first_move"] == "creator"
    choices = await harness.alice.autocomplete("play", focused="game")
    values = {str(c.get("value") or c.get("name") or "") for c in choices}
    assert "tictactoe" in values
    assert "connect_four" in values
    assert "test" not in values


async def test_boot_merges_custom_options_and_owner_extra_guilds(boot) -> None:
    harness = await boot(
        games={"test": {"enabled": True}},
        defaults={"turn_timeout_seconds": 4},
        extra_guilds=[{"name": "Second", "users": ["alice", "bob"]}],
    )
    data = _games_yaml(harness)
    assert data["games"]["test"]["enabled"] is True
    assert data["defaults"]["turn_timeout_seconds"] == 4
    assert data["games"]["tictactoe"]["enabled"] is True
    assert len(harness.discord.guilds) == 2
    second = next(g for g in harness.discord.guilds.values() if g.name == "Second")
    assert harness.alice.id in second.member_ids
    assert harness.bob.id in second.member_ids


async def test_boot_plugin_and_restart_changes_fingerprint(boot) -> None:
    harness = await boot(plugins={"probe": _write_probe})
    manager = harness.bot.plugin_manager
    assert manager is not None
    first = manager.build_for("probe")
    assert first

    async def _edit(_db_url, _config_dir, plugins_dir: Path) -> None:
        path = plugins_dir / "probe" / "game.py"
        path.write_text(
            path.read_text(encoding="utf-8") + "\n# fingerprint\n", encoding="utf-8"
        )

    await harness.restart(before_boot=_edit)
    manager = harness.bot.plugin_manager
    assert manager is not None
    second = manager.build_for("probe")
    assert second
    assert second != first


async def test_text_is_displays_only_describe_includes_components(
    harness: BotHarness,
) -> None:
    await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    lobby = next(
        m
        for m in reversed(harness.discord.messages_in(harness.games_channel_id))
        if any(b.source == "join" for b in buttons(m))
    )
    blob = text(lobby)
    dumped = describe(lobby)
    join_label = harness.t("lobby.join_button")
    assert join_label not in blob
    assert join_label in dumped
    assert "button" in dumped


async def test_match_helpers_and_visible_messages(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert row["status"] == "live"
    assert row["game_key"] == "tictactoe"
    public = harness.thread_messages(thread.id)
    assert public
    visible = harness.alice.visible_messages(thread.id)
    public_ids = {int(m["id"]) for m in public}
    assert public_ids <= {int(m["id"]) for m in visible}
    moves = await harness.moves(row["id"])
    assert not [m for m in moves if str(m["source"]).startswith("tile_")]


async def test_moderator_delete_archive_and_delete_channel(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    messages = harness.thread_messages(thread.id)
    assert len(messages) >= 2, "need multiple thread messages to exercise bulk delete"
    first_id = int(messages[0]["id"])
    harness.discord.user_delete_message(first_id)
    await harness.settle()
    assert harness.discord.get_message(first_id) is None

    remaining = [int(m["id"]) for m in harness.thread_messages(thread.id)]
    assert remaining, "thread emptied after deleting one message"
    harness.discord.user_bulk_delete(thread.id, remaining[:2])
    await harness.settle()
    for mid in remaining[:2]:
        assert harness.discord.get_message(mid) is None

    harness.discord.user_archive_thread(thread.id)
    await harness.settle()
    assert harness.discord.channels[thread.id].archived is True
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None and row["status"] == "live", "archiving ended the match"

    harness.discord.user_delete_channel(thread.id)
    await harness.wait_status(row, "abandoned", "completed", "cancelled", "errored")
    assert thread.id not in harness.discord.channels
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    assert is_finished_status(row["status"]), row["status"]


async def test_close_dms_and_fail_next(harness: BotHarness) -> None:
    harness.discord.fail_next(
        "POST", "/channels/{channel_id}/messages", status=403, code=50001
    )
    result = await harness.alice.slash(
        "play", game="tictactoe", channel=harness.games_channel_id
    )
    payloads = [
        p for p in (result.message, *result.followups, *harness.alice.ephemerals()) if p
    ]
    assert payloads, "the user got no reply when posting the lobby failed"
    assert not any(
        b.source == "join"
        for m in harness.discord.messages_in(harness.games_channel_id)
        for b in buttons(m)
    ), "a lobby was posted despite the injected 403"

    harness.discord.close_dms(harness.alice.id)
    thread = await start_match(
        harness, "spyfall", creator=harness.alice, joiners=[harness.bob], bots=1
    )
    await harness.settle()
    blob = "\n".join(text(m) for m in harness.thread_messages(thread.id))
    peek = any(
        b.source == "peek"
        for m in harness.thread_messages(thread.id)
        for b in buttons(m)
    )
    assert harness.shows(blob, "match.dm_failed") or peek, blob


async def test_add_guild_cross_guild_replay_privacy(harness: BotHarness) -> None:
    thread = await start_match(
        harness, "tictactoe", creator=harness.alice, joiners=[harness.bob]
    )
    match_id = await play_until_finished(
        harness,
        thread_id=thread.id,
        humans=[harness.alice, harness.bob],
        rng=random.Random(0),
        budget_seconds=25,
    )
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    other = await harness.add_guild("Other Server", users=[harness.alice, harness.bob])
    result = await harness.alice.slash(
        "strife",
        subcommand="replay",
        match=row["code"],
        channel=other.games_channel_id,
    )
    payloads = [
        p for p in (result.message, *result.followups, *harness.alice.ephemerals()) if p
    ]
    blob = "\n".join(text(p) for p in payloads)
    assert harness.shows(blob, "common.match_not_found")


@pytest.mark.slow
@pytest.mark.timeout(300)
@pytest.mark.parametrize(("game_key", "n_joiners", "n_bots"), _ENABLED_PLAY)
async def test_start_and_play_until_finished(
    harness: BotHarness, game_key: str, n_joiners: int, n_bots: int
) -> None:
    pool = [harness.bob, harness.carol, harness.dave]
    joiners = pool[:n_joiners]
    humans = [harness.alice, *joiners]
    thread = await start_match(
        harness, game_key, creator=harness.alice, joiners=joiners, bots=n_bots
    )
    # Wall-clock budgets only. Spyfall mixed tables sit in until=any windows
    # while input.py delays bots (~2s at the harness default turn timeout) and
    # the discussion timer can run that full default; do not cap with steps.
    if game_key == "chess":
        budget = 240.0
    elif game_key == "spyfall":
        budget = 150.0
    elif game_key == "coup":
        budget = 60.0
    else:
        budget = 40.0
    match_id = await play_until_finished(
        harness,
        thread_id=thread.id,
        humans=humans,
        rng=random.Random(game_key),
        budget_seconds=budget,
    )
    row = await harness.match_row(match_id=match_id)
    assert row is not None
    assert is_finished_status(row["status"]), (
        f"{game_key} match stayed {row['status']!r} after UI play"
    )
    await _assert_replay(harness, row["code"])
