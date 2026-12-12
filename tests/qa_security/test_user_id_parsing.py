"""User ids typed into slash options or forged into selects: junk is an unknown user."""

from __future__ import annotations

import pytest

from strife.commands.autocomplete import parse_user_id
from tests.harness.bot import BotHarness
from tests.harness.driver import (
    create_lobby,
    join_lobby,
    open_settings,
    open_settings_tab,
)
from tests.harness.render import refresh_message, shows_user
from tests.qa_security.helpers import select_by_source

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]

# isdigit() is True for all of these, but int() rejects them (or they aren't snowflakes).
_JUNK_IDS = (
    "²",
    "<@²>",
    "<@!¹²³>",
    "١٢٣",  # Arabic-Indic digits: int() accepts them, Discord ids never use them.
    "0",
    "9" * 21,
    "1" * 5000,
)


@pytest.mark.parametrize("raw", _JUNK_IDS)
def test_parse_user_id_rejects_non_snowflakes(raw: str) -> None:
    assert parse_user_id(raw) is None


def test_parse_user_id_accepts_ids_and_mentions() -> None:
    assert parse_user_id(" 123 ") == 123
    assert parse_user_id("<@123>") == 123
    assert parse_user_id("<@!123>") == 123
    assert parse_user_id(str(2**64 - 1)) == 2**64 - 1


async def test_unicode_digit_user_options_report_unknown_user(
    harness: BotHarness,
) -> None:
    lobby = await create_lobby(harness, harness.alice)
    lobby = await join_lobby(harness, lobby, harness.bob)

    for raw in ("²", "<@²>", "1" * 5000):
        for subcommand, option in (
            ("lobby kick", "user"),
            ("lobby approve", "user"),
            ("lobby deny", "user"),
            ("lobby revoke-approval", "user"),
            ("lobby blacklist-remove", "user"),
        ):
            result = await harness.alice.slash(
                "strife", subcommand=subcommand, **{option: raw}
            )
            assert harness.shows(result.text(), "errors.unknown_user"), (
                subcommand,
                raw,
                result.text(),
            )
        joined = await harness.carol.slash(
            "strife", subcommand="lobby join", creator=raw
        )
        assert harness.shows(joined.text(), "errors.unknown_user"), joined.text()

    lobby = refresh_message(harness, lobby)
    assert shows_user(lobby, harness.bob)
    assert not shows_user(lobby, harness.carol)


async def _forge(harness: BotHarness, user, message, source: str, raw: str) -> str:
    sel = select_by_source(message, source)
    result = await user.click_custom_id(
        message, sel.custom_id, component_type=sel.component_type, values=[raw]
    )
    return result.text()


async def test_forged_select_user_values_report_unknown_user(
    harness: BotHarness,
) -> None:
    public = await create_lobby(harness, harness.alice)
    public = await join_lobby(harness, public, harness.bob)
    private = await create_lobby(harness, harness.dave, private=True)
    requested = await harness.carol.click(private, source="join")
    assert harness.shows(requested.text(), "lobby.request_sent"), requested.text()

    loc = harness.bot.sessions.location_of(harness.alice.id)
    alice_lobby = harness.bot.sessions.get_lobby(loc.thread_id)
    loc = harness.bot.sessions.location_of(harness.dave.id)
    dave_lobby = harness.bot.sessions.get_lobby(loc.thread_id)
    await harness.alice.select(
        await open_settings_tab(
            harness.alice, await open_settings(harness.alice, public), "access"
        ),
        [str(harness.eve.id)],
        source="add_blacklist",
    )
    assert alice_lobby.blacklist == {harness.eve.id}

    for raw in ("²", "-5", "1" * 5000):
        card = refresh_message(harness, private)
        for source in ("approve", "deny"):
            blob = await _forge(harness, harness.dave, card, source, raw)
            assert harness.shows(blob, "errors.unknown_user"), (source, raw, blob)

        dave_access = await open_settings_tab(
            harness.dave, await open_settings(harness.dave, private), "access"
        )
        blob = await _forge(harness, harness.dave, dave_access, "preapprove", raw)
        assert harness.shows(blob, "errors.unknown_user"), ("preapprove", raw, blob)

        alice_access = await open_settings_tab(
            harness.alice, await open_settings(harness.alice, public), "access"
        )
        for source in ("kick", "add_blacklist", "remove_blacklist"):
            blob = await _forge(harness, harness.alice, alice_access, source, raw)
            assert harness.shows(blob, "errors.unknown_user"), (source, raw, blob)

    assert {m.user_id for m in alice_lobby.members} == {
        harness.alice.id,
        harness.bob.id,
    }
    assert alice_lobby.blacklist == {harness.eve.id}
    assert set(dave_lobby.pending_requests) == {harness.carol.id}
    assert not dave_lobby.approved and not dave_lobby.denied
