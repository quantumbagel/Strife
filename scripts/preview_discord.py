"""Opt-in Discord REST publisher and macOS capture for preview_game.py."""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import NamedTuple

import discord
from dotenv import dotenv_values
from pydantic import Field, PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from strife.presentation.components import DeferredViewFile, ViewFile
from strife.presentation.emoji import EmojiResolver
from strife.presentation.message import to_discord_files

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / ".preview"


class CompiledFrame(NamedTuple):
    number: int
    view: discord.ui.LayoutView
    files: list[ViewFile | DeferredViewFile]


class PreviewSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="STRIFE_PREVIEW_",
        env_file=(DIRECTORY / ".env", DIRECTORY / "destination"),
        extra="ignore",
        hide_input_in_errors=True,
    )
    token: SecretStr | None = Field(default=None, min_length=1)
    use_strife_token: bool = False
    guild_id: PositiveInt
    channel_id: PositiveInt

    def login_token(self) -> str:
        if self.token is not None:
            return self.token.get_secret_value()
        if self.use_strife_token:
            token = dotenv_values(ROOT / ".env", interpolate=False).get(
                "STRIFE_DISCORD_TOKEN"
            )
            if not token:
                raise ValueError(
                    "STRIFE_DISCORD_TOKEN is missing from the project .env"
                )
            return token
        raise ValueError(
            "Configure STRIFE_PREVIEW_TOKEN or enable STRIFE_PREVIEW_USE_STRIFE_TOKEN"
        )


class CaptureSettings(BaseSettings):
    model_config = PreviewSettings.model_config
    bundle_id: str = "com.hnc.Discord"
    window_id: PositiveInt
    title: str = Field(min_length=1)
    crop: str = Field(pattern=r"^\d+x\d+:\d+,\d+,\d+,\d+$")


async def capture_frame(screen: CaptureSettings, output: Path | None = None) -> None:
    """Without an output path, check the window identity without taking a screenshot."""
    process = await asyncio.create_subprocess_exec(
        "swift",
        "scripts/capture_preview.swift",
        "check" if output is None else "capture",
        screen.bundle_id,
        str(screen.window_id),
        screen.title,
        *([screen.crop] if output is not None else []),
        cwd=ROOT,
        stdout=asyncio.subprocess.DEVNULL,
    )
    try:
        status = await asyncio.wait_for(process.wait(), timeout=30)
    except TimeoutError as exc:
        process.kill()
        await process.wait()
        raise RuntimeError("Window capture timed out") from exc
    if status:
        if output is None:
            raise RuntimeError("Window check failed; nothing published")
        raise RuntimeError("Window capture failed; check the last published frame")
    if output is None:
        return
    (DIRECTORY / "cropped.png").replace(output)
    print(f"Captured {output}")


async def preview_channel(
    client: discord.Client, config: PreviewSettings
) -> discord.TextChannel:
    channel = await client.fetch_channel(config.channel_id)
    if (
        not isinstance(channel, discord.TextChannel)
        or channel.id != config.channel_id
        or channel.guild.id != config.guild_id
    ):
        raise ValueError("Expected a text channel in the configured preview guild")
    return channel


async def show_frames(
    channel: discord.TextChannel,
    bot_id: int,
    frames: list[CompiledFrame],
    screen: CaptureSettings | None,
    delay: float,
) -> None:
    DIRECTORY.mkdir(mode=0o700, exist_ok=True)
    state = DIRECTORY / f"message-{bot_id}-{channel.guild.id}-{channel.id}.txt"
    message = None
    if state.exists():
        try:
            message = await channel.fetch_message(int(state.read_text()))
        except discord.NotFound:
            pass  # The developer deleted the previous preview.
        if message is not None and message.author.id != bot_id:
            raise ValueError("Saved preview message belongs to a different author")
    folder = Path(tempfile.mkdtemp(dir=DIRECTORY, prefix="run-")) if screen else None
    for number, view, attachments in frames:
        files = to_discord_files(attachments)
        kwargs = {"view": view, "allowed_mentions": discord.AllowedMentions.none()}
        if message is None:
            message = await channel.send(**kwargs, files=files, silent=True)
            state.write_text(str(message.id))
        else:
            # Explicit [] is important when switching from a chess board to a text view.
            await message.edit(**kwargs, attachments=files)
        print(f"Published frame {number}: {message.jump_url}", flush=True)
        if screen and folder:
            await asyncio.sleep(delay)
            await capture_frame(screen, folder / f"frame-{number:04}.png")


async def publish(
    emoji: EmojiResolver,
    render: Callable[[], Awaitable[list[CompiledFrame]]],
    *,
    capture: bool,
    delay: float,
) -> None:
    config = PreviewSettings()
    screen = CaptureSettings() if capture else None
    if screen:
        await capture_frame(screen)
    async with discord.Client(intents=discord.Intents.none()) as client:
        # REST login only: no gateway, production settings, session or database.
        await client.login(config.login_token())
        channel = await preview_channel(client, config)
        emoji.config.path = None  # Sync the preview app's emoji in memory only.
        await emoji.sync(client)
        frames = await render()
        await show_frames(channel, client.user.id, frames, screen, delay)
