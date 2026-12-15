from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from scripts import preview_discord as publisher
from scripts import preview_game as preview
from scripts.run_game import _load_emoji


@pytest.mark.parametrize(
    "key",
    ["tictactoe", "chess", "connect_four", "coup", "mafia", "liars_dice", "spyfall"],
)
async def test_seeded_frame_navigation(key):
    emoji = _load_emoji().bind_game(key)
    options = [key, "--bots", "--seed", "1"]
    frames = await preview.simulate(
        preview.parse_args([*options, "--count", "3"]), emoji
    )
    selected = await preview.simulate(
        preview.parse_args([*options, "--frame", "3"]), emoji
    )
    assert selected == [frames[2]]
    if key == "chess":
        assert frames[0].view.files[0].data.startswith(b"\x89PNG")
        assert frames[0].view.files[0].data != frames[2].view.files[0].data


async def test_scripted_final_board_and_no_implicit_publish(monkeypatch):
    publish = AsyncMock()
    monkeypatch.setattr(preview, "publish", publish)
    args = preview.parse_args(["tictactoe", "--move", "0:tile_00:{}"])
    await preview.run(args)
    publish.assert_not_called()
    emoji = _load_emoji().bind_game(args.game)
    (board,) = await preview.render(args, emoji)
    assert board.number == 2
    buttons = [
        item
        for item in board.view.walk_children()
        if isinstance(item, discord.ui.Button)
    ]
    assert buttons and all(
        button.custom_id.startswith("preview:") for button in buttons
    )
    args.move += ["1:tile_01:{}", "0:tile_10:{}", "1:tile_11:{}", "0:tile_20:{}"]
    (final,) = await preview.simulate(args, emoji)
    assert final.number == 6
    assert "won!" in repr(final.view)


async def test_private_views_are_explicit_and_seat_specific():
    emoji = _load_emoji().bind_game("coup")
    opts = ["coup", "--players", "4", "--seat", "0"]
    with pytest.raises(ValueError, match="No DM"):
        await preview.simulate(preview.parse_args(opts), emoji)
    (query,) = await preview.simulate(
        preview.parse_args([*opts, "--query", "peek"]), emoji
    )
    assert "Your cards" in repr(query.view)
    with pytest.raises(ValueError, match="not offered"):
        await preview.simulate(preview.parse_args([*opts, "--query", "unknown"]), emoji)
    with pytest.raises(SystemExit):
        preview.parse_args([*opts, "--query", "peek", "--publish"])
    with pytest.raises(SystemExit):
        preview.parse_args(["coup", "--capture"])
    mafia = emoji.bind_game("mafia")
    (dm,) = await preview.simulate(preview.parse_args(["mafia", "--seat", "0"]), mafia)
    (board,) = await preview.simulate(preview.parse_args(["mafia"]), mafia)
    assert dm.view != board.view


async def test_discord_publish_reuses_message_and_captures_each_edit(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(publisher, "DIRECTORY", tmp_path)
    channel = Mock(spec=discord.TextChannel, id=10, guild=SimpleNamespace(id=20))
    message = SimpleNamespace(
        id=30, author=SimpleNamespace(id=40), jump_url="test", edit=AsyncMock()
    )
    channel.send = AsyncMock(return_value=message)
    channel.fetch_message = AsyncMock(return_value=message)
    capture = AsyncMock()
    monkeypatch.setattr(publisher, "capture_frame", capture)
    screen = publisher.CaptureSettings(
        _env_file=None, window_id=2, title="Test", crop="100x100:0,0,20,20"
    )
    chess = await preview.render(
        preview.parse_args(["chess", "--bots", "--count", "2"]),
        _load_emoji().bind_game("chess"),
    )
    await publisher.show_frames(channel, 40, chess, screen, 0)
    sent = channel.send.await_args.kwargs
    assert sent["silent"] and sent["allowed_mentions"].to_dict()["parse"] == []
    assert sent["files"][0].filename == chess[0].files[0].filename
    assert (
        message.edit.await_args.kwargs["attachments"][0].filename
        == chess[1].files[0].filename
    )
    assert [call.args[1].name for call in capture.await_args_list] == [
        "frame-0001.png",
        "frame-0002.png",
    ]
    text = await preview.render(
        preview.parse_args(["tictactoe"]), _load_emoji().bind_game("tictactoe")
    )
    await publisher.show_frames(channel, 40, text, None, 0)
    channel.fetch_message.assert_awaited_once_with(30)
    channel.send.assert_awaited_once()
    assert message.edit.await_args.kwargs["attachments"] == []
    assert message.edit.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []
    message.author.id = 41
    with pytest.raises(ValueError, match="different author"):
        await publisher.show_frames(channel, 40, text, None, 0)
    assert message.edit.await_count == 2


def test_strife_token_is_opt_in_and_preview_token_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "ROOT", tmp_path)
    monkeypatch.delenv("STRIFE_PREVIEW_TOKEN", raising=False)
    monkeypatch.delenv("STRIFE_PREVIEW_USE_STRIFE_TOKEN", raising=False)
    opts = {"_env_file": None, "guild_id": 20, "channel_id": 10}
    config = publisher.PreviewSettings(**opts, use_strife_token=True)
    with pytest.raises(ValueError, match="STRIFE_DISCORD_TOKEN"):
        config.login_token()
    (tmp_path / ".env").write_text("STRIFE_DISCORD_TOKEN=test-strife\n")
    with pytest.raises(ValueError, match="STRIFE_PREVIEW_TOKEN"):
        publisher.PreviewSettings(**opts).login_token()
    assert config.login_token() == "test-strife"
    dedicated = publisher.PreviewSettings(
        **opts, use_strife_token=True, token="test-preview"
    )
    assert dedicated.login_token() == "test-preview"


async def test_destination_must_match_preview_config():
    config = publisher.PreviewSettings(
        _env_file=None, token="test", guild_id=20, channel_id=10
    )
    channel = Mock(spec=discord.TextChannel, id=10, guild=SimpleNamespace(id=20))
    client = SimpleNamespace(fetch_channel=AsyncMock(return_value=channel))
    assert await publisher.preview_channel(client, config) is channel
    channel.guild.id = 99
    with pytest.raises(ValueError, match="preview guild"):
        await publisher.preview_channel(client, config)
    client.fetch_channel.return_value = Mock(spec=discord.DMChannel)
    with pytest.raises(ValueError, match="preview guild"):
        await publisher.preview_channel(client, config)


async def test_capture_rejects_stale_output_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "DIRECTORY", tmp_path)
    stale = tmp_path / "cropped.png"
    stale.write_bytes(b"previous")
    spawn = AsyncMock(return_value=SimpleNamespace(wait=AsyncMock(return_value=1)))
    monkeypatch.setattr(publisher.asyncio, "create_subprocess_exec", spawn)
    screen = publisher.CaptureSettings(
        _env_file=None, window_id=2, title="Test", crop="100x100:0,0,20,20"
    )
    dest = tmp_path / "frame.png"
    with pytest.raises(RuntimeError, match="capture failed"):
        await publisher.capture_frame(screen, dest)
    assert not dest.exists()
    assert spawn.await_args.args[-3:] == ("2", "Test", screen.crop)

    monkeypatch.setattr(publisher, "PreviewSettings", Mock())
    monkeypatch.setattr(publisher, "CaptureSettings", lambda: screen)
    client = Mock()
    monkeypatch.setattr(publisher.discord, "Client", client)
    with pytest.raises(RuntimeError, match="nothing published"):
        await publisher.publish(_load_emoji(), AsyncMock(), capture=True, delay=0)
    client.assert_not_called()
    assert spawn.await_args.args[-4:] == ("check", screen.bundle_id, "2", "Test")
