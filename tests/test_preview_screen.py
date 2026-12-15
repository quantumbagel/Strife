from unittest.mock import AsyncMock

import discord
import pytest

from scripts import preview_screen as preview


@pytest.fixture
def screens():
    config = preview.load_app_config(preview.ROOT / "config")
    return preview.ScreenPreview(config, preview.EmojiResolver(config.emoji))


async def test_all_screens_compile_without_live_routes(screens):
    for name in preview.SCREENS:
        view = await screens.build(name, preview.parse_args([name]))
        assert view.to_components(), name
        for item in view.walk_children():
            if custom_id := getattr(item, "custom_id", None):
                assert custom_id.startswith("preview:"), (name, custom_id)


async def test_command_states_use_the_requested_data(screens):
    async def components(*args):
        view = await screens.build(args[0], preview.parse_args(args))
        return view.to_components()

    assert await components("catalog") != await components("catalog", "--page", "2")
    assert await components("replay") != await components("replay", "--page", "3")
    assert "ABC234" in str(await components("profile"))
    assert "ABC234" not in str(await components("profile-empty"))
    assert "Coup" in str(await components("lobby", "--game", "coup"))
    assert await components("settings") != await components("settings", "--readonly")
    with pytest.raises(ValueError, match="sample replay"):
        await components("replay", "--page", "1000")


async def test_commands_offline_by_default_and_capture_in_order(monkeypatch):
    publish = AsyncMock()
    monkeypatch.setattr(preview, "publish", publish)
    names = ["about", "background", "about"]
    await preview.run(preview.parse_args(names))
    publish.assert_not_awaited()
    with pytest.raises(SystemExit):
        preview.parse_args(["about", "--capture"])
    await preview.run(preview.parse_args([*names, "--publish", "--capture"]))
    publish.assert_awaited_once()
    assert publish.await_args.kwargs["capture"]
    frames = await publish.await_args.args[1]()
    assert [f.number for f in frames] == [1, 2, 3]
    assert frames[0].view.to_components() == frames[2].view.to_components()
    labels = [
        item.label
        for item in frames[1].view.walk_children()
        if isinstance(item, discord.ui.Button)
    ]
    assert labels == ["Back"]
