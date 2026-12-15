"""Offline owner command replies and reactions; no Discord or database access."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from strife.commands.admin import AdminCommands


async def _reply(command, *, reaction="✅", guild=None, **services):
    bot = SimpleNamespace(user=object(), **services)
    admin = AdminCommands(bot, SimpleNamespace(owner_ids={1}))
    message = SimpleNamespace(
        author=SimpleNamespace(id=1, bot=False),
        content=f"strife/{command}",
        guild=guild,
        reply=AsyncMock(),
        add_reaction=AsyncMock(),
        remove_reaction=AsyncMock(),
    )
    await admin.on_message(message)
    expected = [call("⏳")]
    if reaction:
        expected.append(call(reaction))
    assert message.add_reaction.await_args_list == expected
    message.remove_reaction.assert_awaited_once_with("⏳", bot.user)
    message.reply.assert_awaited_once()
    (text,) = message.reply.await_args.args
    assert len(text) <= 1900
    return text


@pytest.mark.parametrize("suffix", ["", " confirm extra"])
async def test_confirmation_prompts_are_neutral_and_do_not_start_work(suffix):
    wait = AsyncMock()
    reset = await _reply(
        "dbreset" + suffix, reaction=None, wait_until_live_resumed=wait
    )
    assert "all games across all servers" in reset
    assert "matches, replays, stats" in reset and "rematch offers" in reset
    assert "`strife/dbreset confirm`" in reset

    uninstall = await _reply(
        "uninstall chess" + suffix, reaction=None, wait_until_live_resumed=wait
    )
    assert "`chess` across all servers" in uninstall
    assert "live games" in uninstall and "lobbies" in uninstall
    assert "deletes all matches, replays, and stats for `chess`" in uninstall
    assert "`strife/uninstall chess confirm`" in uninstall
    wait.assert_not_awaited()


async def test_refusal_and_unexpected_error_keep_error_feedback():
    refused = await _reply(
        "dbreset confirm",
        reaction="❌",
        wait_until_live_resumed=AsyncMock(),
        sessions=SimpleNamespace(active_games={1: object()}, lobbies={}),
    )
    assert "Not resetting: 1 live game" in refused
    assert "then retry" in refused
    tree = SimpleNamespace(
        fetch_commands=AsyncMock(side_effect=RuntimeError("private"))
    )
    failed = await _reply("treediff", reaction="❌", tree=tree)
    assert (
        failed == "`strife/treediff` failed: RuntimeError. See the bot log for details."
    )


async def test_global_clear_is_a_successful_early_return():
    tree = SimpleNamespace(clear_commands=Mock(), sync=AsyncMock())
    text = await _reply("clear", tree=tree)
    assert "Cleared global commands" in text and "Guild copies are unchanged" in text
    assert "restart" in text and "`strife/sync`" in text
    tree.clear_commands.assert_called_once_with(guild=None)
    tree.sync.assert_awaited_once_with()


async def test_plugins_keep_complete_status_lines_and_count_omissions():
    status = Mock(return_value=[])
    services = {
        "plugin_manager": SimpleNamespace(status_lines=status),
        "config": SimpleNamespace(games=Mock()),
    }
    assert await _reply("plugins", **services) == "Plugins: none."
    rows = [f"game{i}: builtin (active, loaded)" for i in range(100)]
    status.return_value = rows
    text = await _reply("plugins", **services)
    header, *shown, more = text.splitlines()
    assert header == "Plugins: 100"
    assert shown and shown == rows[: len(shown)]
    assert more == f"… {len(rows) - len(shown)} more"


async def test_treediff_reports_matching_names_and_scope():
    commands = [SimpleNamespace(name="play")]
    tree = SimpleNamespace(
        get_commands=Mock(return_value=commands),
        fetch_commands=AsyncMock(return_value=commands),
    )
    text = await _reply("treediff", tree=tree)
    assert "global" in text and "Top-level command names match" in text
    assert "Remote: 1 command\nLocal top-level: 1 command\n" in text
    tree.fetch_commands.assert_awaited_once_with(guild=None)


async def test_long_treediff_keeps_both_sides_and_whole_sorted_names():
    guild = object()
    local = [f"local_command_{i:02d}" for i in range(100)]
    remote = [f"remote_command_{i:02d}" for i in range(100)]
    tree = SimpleNamespace(
        get_commands=Mock(
            return_value=[SimpleNamespace(name=n) for n in reversed(local)]
        ),
        fetch_commands=AsyncMock(
            return_value=[SimpleNamespace(name=n) for n in remote]
        ),
    )
    text = await _reply("treediff", tree=tree, guild=guild)
    tree.fetch_commands.assert_awaited_once_with(guild=guild)
    assert (
        "this guild" in text
        and "Remote: 100" in text
        and "Local top-level: 100" in text
    )
    for label, names in (("Local only", local), ("Remote only", remote)):
        line = text.split(f"{label}: ")[1].splitlines()[0]
        *shown, more = line.split(", ")
        assert shown and shown == names[: len(shown)]
        assert more == f"… {len(names) - len(shown)} more"


async def test_partial_emoji_upload_keeps_reasons_and_retry_without_success():
    failures = [("pawn", "invalid image"), ("rook", "x" * 2000)]
    emoji = SimpleNamespace(
        get=lambda key: "❓",
        reupload=AsyncMock(return_value=SimpleNamespace(uploaded=1, failed=failures)),
        sync=AsyncMock(),
    )
    text = await _reply("emoji", reaction=None, emoji=emoji, plugin_manager=None)
    assert "2 failed" in text and "- pawn: invalid image\n… 1 more" in text
    assert "`strife/emoji` to retry" in text
