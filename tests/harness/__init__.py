"""End-to-end test harness: real Strife bot wiring, fake Discord transport."""

from tests.harness.bot import BotHarness, GuildRef, configure_games, write_fast_timeouts
from tests.harness.driver import play_until_finished, start_match
from tests.harness.fake_discord import FakeDiscord, InteractionResult
from tests.harness.postgres import PostgresProvider
from tests.harness.render import (
    ButtonInfo,
    SelectInfo,
    all_public_text,
    buttons,
    describe,
    find_message,
    latest,
    selects,
    text,
    tile_button,
)
from tests.harness.users import FakeUser

__all__ = [
    "BotHarness",
    "ButtonInfo",
    "FakeDiscord",
    "FakeUser",
    "GuildRef",
    "InteractionResult",
    "PostgresProvider",
    "SelectInfo",
    "all_public_text",
    "buttons",
    "configure_games",
    "describe",
    "find_message",
    "latest",
    "play_until_finished",
    "selects",
    "start_match",
    "text",
    "tile_button",
    "write_fast_timeouts",
]
