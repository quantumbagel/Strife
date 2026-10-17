"""Lobby bool settings accept only the true/false values the menu renders."""

from __future__ import annotations

import pytest

from tests.harness.bot import BotHarness
from tests.harness.driver import create_lobby, open_settings, open_settings_tab
from tests.harness.render import refresh_message, selects, text

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(90)]


async def test_forged_bool_setting_other_than_true_or_false_is_rejected(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice, "liars_dice")
    view = await open_settings(harness.alice, lobby)
    view = await open_settings_tab(harness.alice, view, "rules")
    sel = next(
        item
        for item in selects(view)
        if {value for _label, value in item.options} == {"true", "false"}
    )
    assert sel.custom_id
    before = text(refresh_message(harness, lobby))

    for raw in ("yes", "on", "1"):
        forged = await harness.alice.click_custom_id(
            view, sel.custom_id, component_type=sel.component_type, values=[raw]
        )
        assert harness.shows(forged.text(), "common.error"), forged.text()
        assert text(refresh_message(harness, lobby)) == before

    await harness.alice.select(view, ["false"], custom_id=sel.custom_id)
    assert text(refresh_message(harness, lobby)) != before
    view = harness.discord.get_message(int(view["id"])) or view
    sel = next(
        item
        for item in selects(view)
        if {value for _label, value in item.options} == {"true", "false"}
    )
    assert sel.custom_id
    held = text(refresh_message(harness, lobby))
    forged = await harness.alice.click_custom_id(
        view, sel.custom_id, component_type=sel.component_type, values=["yes"]
    )
    assert harness.shows(forged.text(), "common.error"), forged.text()
    assert text(refresh_message(harness, lobby)) == held

    await harness.alice.select(view, ["true"], custom_id=sel.custom_id)
    assert text(refresh_message(harness, lobby)) == before
