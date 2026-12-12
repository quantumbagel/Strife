from __future__ import annotations

import asyncio
import hashlib
import io
from collections.abc import Sequence

import discord

from strife.presentation.compiler import Compiler
from strife.presentation.components import DeferredViewFile, LayoutView, ViewFile


def to_discord_files(
    files: Sequence[ViewFile | DeferredViewFile] | None,
) -> list[discord.File]:
    converted: list[discord.File] = []
    for item in files or []:
        if not isinstance(item, (ViewFile, DeferredViewFile)):
            raise TypeError(
                f"LayoutView.files entries must be ViewFile, got {type(item).__name__}"
            )
        kwargs: dict = {
            "fp": io.BytesIO(item.data),
            "filename": item.filename,
        }
        if item.description:
            kwargs["description"] = item.description
        converted.append(discord.File(**kwargs))
    return converted


def _file_key(view: LayoutView) -> tuple:
    # Don't keep a second copy of attachments for every active match.
    return tuple(
        (item.filename, item.description, hashlib.sha256(item.data).digest())
        for item in view.files or ()
    )


class ViewSurface:
    def __init__(self, compiler: Compiler, *, prefix: str, resource_id: int) -> None:
        self.compiler = compiler
        self._prefix = prefix
        self._resource_id = resource_id
        self._message: discord.Message | None = None
        self._mirrors: list[discord.Message] = []
        self._uploaded: tuple = ()
        self._file_lock: asyncio.Lock | None = None

    @property
    def prefix(self) -> str:
        return self._prefix

    @property
    def resource_id(self) -> int:
        return self._resource_id

    @property
    def message(self) -> discord.Message | None:
        return self._message

    @property
    def message_id(self) -> int | None:
        return self._message.id if self._message else None

    def set_prefix(self, prefix: str) -> None:
        self._prefix = prefix

    def bind(self, message: discord.Message) -> None:
        """Attach this surface to an existing Discord message (resume)."""
        self._message = message
        self._uploaded = ()

    async def send(
        self,
        target: discord.Interaction | discord.abc.Messageable,
        view: LayoutView,
        *,
        ephemeral: bool = False,
    ) -> discord.Message:
        compiled = self.compiler.compile(
            view, resource_id=self._resource_id, prefix=self._prefix
        )
        files = to_discord_files(view.files)
        uploaded = _file_key(view)
        if isinstance(target, discord.Interaction):
            kwargs: dict = {"view": compiled}
            if ephemeral:
                kwargs["ephemeral"] = True
            if files:
                kwargs["files"] = files
            await target.response.send_message(**kwargs)
            self._message = await target.original_response()
        else:
            kwargs = {"view": compiled}
            if files:
                kwargs["files"] = files
            self._message = await target.send(**kwargs)
        self._uploaded = uploaded
        return self._message

    async def edit_interaction(
        self,
        interaction: discord.Interaction,
        view: LayoutView,
    ) -> discord.Message:
        compiled = self.compiler.compile(
            view, resource_id=self._resource_id, prefix=self._prefix
        )
        files = to_discord_files(view.files)
        kwargs: dict = {"view": compiled}
        if files:
            kwargs["attachments"] = files
        self._uploaded = ()
        if not interaction.response.is_done():
            await interaction.response.edit_message(**kwargs)
            self._message = await interaction.original_response()
        else:
            # Deferred component: the original response is the clicked message,
            # and unlike Message.edit this also reaches ephemeral messages.
            await interaction.edit_original_response(**kwargs)
            self._message = await interaction.original_response()
        return self._message

    def add_mirror(self, message: discord.Message | None) -> None:
        if message is None:
            return
        if self._message is not None and message.id == self._message.id:
            return
        if any(existing.id == message.id for existing in self._mirrors):
            return
        self._mirrors.append(message)

    async def _edit_bound_message(
        self, message: discord.Message, view: LayoutView
    ) -> None:
        compiled = self.compiler.compile(
            view, resource_id=self._resource_id, prefix=self._prefix
        )
        kwargs: dict = {"content": None, "embeds": [], "view": compiled}
        if not view.files or message is not self._message:
            if view.files:
                kwargs["attachments"] = to_discord_files(view.files)
            await message.edit(**kwargs)
            return
        # Omitting attachments retains the message's current files. Only trust
        # confirmed writes to this exact binding, never a mirror or a resume.
        if self._file_lock is None:
            self._file_lock = asyncio.Lock()
        async with self._file_lock:
            uploaded = _file_key(view)
            if message is not self._message or uploaded != self._uploaded:
                kwargs["attachments"] = to_discord_files(view.files)
            self._uploaded = ()  # an interrupted edit may have reached Discord
            await message.edit(**kwargs)
            if self._message is message:
                self._uploaded = uploaded

    async def send_to_thread(
        self, thread: discord.Thread, view: LayoutView
    ) -> discord.Message:
        compiled = self.compiler.compile(
            view, resource_id=self._resource_id, prefix=self._prefix
        )
        files = to_discord_files(view.files)
        kwargs: dict = {"view": compiled}
        if files:
            kwargs["files"] = files
        uploaded = _file_key(view)
        self._message = await thread.send(**kwargs)
        self._uploaded = uploaded
        return self._message

    async def update(self, view: LayoutView) -> None:
        if self._message is None:
            raise RuntimeError("No message bound to surface")
        await self._edit_bound_message(self._message, view)
        remaining: list[discord.Message] = []
        for mirror in self._mirrors:
            try:
                await self._edit_bound_message(mirror, view)
            except discord.HTTPException:
                continue
            remaining.append(mirror)
        self._mirrors = remaining

    async def disable_all(self) -> None:
        messages = [self._message, *self._mirrors]
        for message in messages:
            if message is None:
                continue
            try:
                view = discord.ui.LayoutView.from_message(message)
                view.stop()
                for item in view.walk_children():
                    if hasattr(item, "disabled"):
                        item.disabled = True
                await message.edit(view=view)
            except discord.HTTPException:
                pass

    async def delete(self) -> None:
        messages = [self._message, *self._mirrors]
        self._message = None
        self._mirrors = []
        for message in messages:
            if message is None:
                continue
            try:
                await message.delete()
            except discord.HTTPException:
                pass
