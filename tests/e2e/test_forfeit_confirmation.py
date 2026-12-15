"""Forfeit prompts are private, cancellable, and scoped to one player and match."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import assert_released, start_match
from tests.harness.render import buttons, custom_id_for

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("entry", ["slash", "recovery"])
async def test_forfeit_prompt_is_private_actor_bound_and_cancellable(
    harness: BotHarness, entry: str
) -> None:
    alice, bob = harness.alice, harness.bob
    thread = await start_match(harness, "tictactoe", creator=alice, joiners=[bob])
    row = await harness.match_row(thread_id=thread.id)
    assert row is not None
    if entry == "slash":
        prompt = await alice.slash("strife", subcommand="forfeit")
    else:
        busy = await alice.slash("play", game="connect_four")
        prompt = await alice.click(busy.view(), source="forfeit")
    panel = prompt.view()
    assert panel in alice.ephemerals() and panel not in bob.ephemerals()
    assert harness.shows(
        prompt.text(),
        "forfeit.title",
        game=harness.game_name("tictactoe"),
        code=row["code"],
    )
    assert harness.shows(prompt.text(), "forfeit.body")
    assert [(b.label, b.style) for b in buttons(panel) if not b.disabled] == [
        (harness.t("forfeit.cancel"), 2),
        (harness.t("forfeit.confirm"), 4),
    ]
    confirm_id = custom_id_for(panel, "confirm")
    for source in ("confirm", "cancel"):
        denied = await bob.click(panel, source=source)
        assert harness.shows(denied.text(), "common.forbidden")
    cancelled = await alice.click(panel, source="cancel")
    assert harness.shows(cancelled.text(), "forfeit.cancelled")
    assert not buttons(prompt.view())
    replayed = await alice.click_custom_id(panel, confirm_id)
    assert harness.shows(replayed.text(), "common.button_expired")
    live = await harness.match_row(thread_id=thread.id)
    assert live is not None and live["status"] == "live"
    assert not await harness.moves(row["id"])


@pytest.mark.parametrize(
    ("game", "refusal"),
    [("tictactoe", "errors.no_session"), ("liars_dice", "errors.not_in_game")],
)
async def test_stale_forfeit_never_targets_the_next_match(
    harness: BotHarness, game: str, refusal: str
) -> None:
    alice, bob = harness.alice, harness.bob
    joiners = [bob] if game == "tictactoe" else [bob, harness.carol]
    first = await start_match(harness, game, creator=alice, joiners=joiners)
    prompt = await alice.slash("strife", subcommand="forfeit")
    recovery = await alice.slash("play", game="connect_four")
    done = await alice.slash_and_confirm_forfeit(channel=first.id)
    assert harness.shows(done.text(), "match.forfeited")
    await assert_released(harness, alice)

    second = await start_match(
        harness, "tictactoe", creator=alice, joiners=[harness.dave]
    )
    assert first.id != second.id
    for panel, source in ((recovery.view(), "forfeit"), (prompt.view(), "confirm")):
        stale = await alice.click(panel, source=source)
        assert harness.shows(stale.text(), refusal), stale.text()
        assert not harness.shows(stale.text(), "forfeit.title")
    live = await harness.match_row(thread_id=second.id)
    assert live is not None and live["status"] == "live"
    assert not await harness.moves(live["id"])
