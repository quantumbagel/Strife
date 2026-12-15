"""Fake Discord users that drive the bot through real gateway interaction payloads."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import discord
from discord import AppCommandOptionType
from discord.app_commands import Command, Group

from tests.harness.fake_discord import InteractionResult
from tests.harness.render import buttons, selects, walk_components

if TYPE_CHECKING:
    from tests.harness.bot import BotHarness

_OPTION_TYPE_MAP = {
    AppCommandOptionType.subcommand: 1,
    AppCommandOptionType.subcommand_group: 2,
    AppCommandOptionType.string: 3,
    AppCommandOptionType.integer: 4,
    AppCommandOptionType.boolean: 5,
    AppCommandOptionType.user: 6,
    AppCommandOptionType.channel: 7,
    AppCommandOptionType.role: 8,
    AppCommandOptionType.mentionable: 9,
    AppCommandOptionType.number: 10,
    AppCommandOptionType.attachment: 11,
}

_COMPONENT_BUTTON = 2
_OPTION_USER = 6
_OPTION_CHANNEL = 7
_OPTION_ROLE = 8
_OPTION_MENTIONABLE = 9
_HANDLER_TASK_PREFIXES = (
    "discord.py:",
    "CommandTree-invoker",
    "discord-ui-view-dispatch-",
    "discord-ui-modal-dispatch-",
    "discord-ui-dynamic-item-",
)


def _is_discord_handler_task(task: asyncio.Task) -> bool:
    name = task.get_name()
    return any(name.startswith(prefix) for prefix in _HANDLER_TASK_PREFIXES)


def _lookup_command(tree: discord.app_commands.CommandTree, parts: list[str]):
    current = tree.get_command(parts[0])
    if current is None:
        raise AssertionError(f"command {parts[0]!r} is not registered on the tree")
    for part in parts[1:]:
        getter = getattr(current, "get_command", None)
        if getter is None:
            raise AssertionError(f"{current} has no subcommand {part!r}")
        nxt = getter(part)
        if nxt is None:
            raise AssertionError(f"subcommand {part!r} not found under {parts[0]}")
        current = nxt
    return current


def _option_value(param, value: Any) -> Any:
    option_type = param.type
    if option_type is AppCommandOptionType.boolean:
        if isinstance(value, str):
            return value.lower() in {"1", "true", "yes"}
        return bool(value)
    if option_type is AppCommandOptionType.integer:
        return int(value)
    if option_type is AppCommandOptionType.number:
        return float(value)
    if option_type is AppCommandOptionType.user:
        return str(getattr(value, "id", value))
    if option_type is AppCommandOptionType.channel:
        return str(getattr(value, "id", value))
    if option_type is AppCommandOptionType.role:
        return str(getattr(value, "id", value))
    return str(value)


def _build_options(command: Command, options: dict[str, Any]) -> list[dict[str, Any]]:
    params = {p.name: p for p in command.parameters}
    out: list[dict[str, Any]] = []
    for name, value in options.items():
        param = params.get(name)
        if param is None:
            raise AssertionError(
                f"option {name!r} is not on /{command.qualified_name}; "
                f"known: {sorted(params)}"
            )
        out.append(
            {
                "name": name,
                "type": _OPTION_TYPE_MAP[param.type],
                "value": _option_value(param, value),
            }
        )
    return out


def _nest_command_data(
    parts: list[str], leaf: Command, options: dict[str, Any]
) -> dict[str, Any]:
    leaf_options = _build_options(leaf, options)
    if len(parts) == 1:
        return {
            "id": "1",
            "name": parts[0],
            "type": 1,
            "options": leaf_options,
        }
    data: dict[str, Any] = {
        "name": parts[-1],
        "type": 1,
        "options": leaf_options,
    }
    for name in reversed(parts[1:-1]):
        data = {"name": name, "type": 2, "options": [data]}
    return {
        "id": "1",
        "name": parts[0],
        "type": 1,
        "options": [data],
    }


def _message_id(message: dict[str, Any] | int) -> int:
    if isinstance(message, int):
        return message
    return int(message["id"])


class FakeUser:
    """Actor that talks to the bot the way a Discord user would."""

    def __init__(
        self, harness: BotHarness, user_id: int, name: str, guild_id: int
    ) -> None:
        self.harness = harness
        self.id = user_id
        self.name = name
        self.guild_id = guild_id

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"

    def dms(self) -> list[dict[str, Any]]:
        """Messages the bot sent to this user's DM channel."""
        return self.harness.discord.dms_for(self.id)

    def ephemerals(self) -> list[dict[str, Any]]:
        """Ephemeral messages visible only to this user."""
        return self.harness.discord.ephemerals_for(self.id)

    def visible_messages(self, thread_id: int) -> list[dict[str, Any]]:
        """Public thread messages, this user's ephemerals in that thread, and their DMs."""
        seen: set[int] = set()
        out: list[dict[str, Any]] = []

        def _add(messages: list[dict[str, Any]]) -> None:
            for message in messages:
                mid = int(message["id"])
                if mid in seen:
                    continue
                seen.add(mid)
                out.append(message)

        _add(self.harness.discord.messages_in(int(thread_id)))
        for message in self.ephemerals():
            if int(message.get("channel_id") or 0) == int(thread_id):
                _add([message])
        _add(self.dms())
        return out

    async def slash(
        self,
        name: str,
        /,
        subcommand: str | None = None,
        *,
        channel: int | None = None,
        **options: Any,
    ) -> InteractionResult:
        """Invoke a chat-input command through ``parse_interaction_create``.

        *name* is positional-only so a command option literally named ``name``
        (e.g. ``/strife bot remove name:``) can be passed as a keyword.
        """
        parts = [p for p in name.split() if p]
        if subcommand:
            parts.extend(p for p in subcommand.split() if p)
        command = _lookup_command(self.harness.bot.tree, parts)
        if isinstance(command, Group):
            raise AssertionError(f"/{' '.join(parts)} is a group, not a command")
        channel_id = int(channel or self.harness.games_channel_id)
        data = _nest_command_data(parts, command, options)
        payload = self._interaction_payload(
            type=2,
            channel_id=channel_id,
            data=self._with_resolved(data, channel_id),
        )
        return await self._dispatch(payload)

    async def slash_and_confirm_forfeit(self, *, channel: int) -> InteractionResult:
        """Confirm a real slash prompt, or return the initial refusal unchanged."""
        prompt = await self.slash("strife", subcommand="forfeit", channel=channel)
        if not self.harness.shows(prompt.text(), "forfeit.title"):
            return prompt
        return await self.click(prompt.view(), source="confirm")

    async def autocomplete(
        self,
        name: str,
        /,
        focused: str,
        subcommand: str | None = None,
        *,
        channel: int | None = None,
        **options: Any,
    ) -> list[dict[str, Any]]:
        """Type-4 autocomplete; returns the choice list from the callback.

        *name* is positional-only so a focused option can itself be called ``name``.
        """
        parts = [p for p in name.split() if p]
        if subcommand:
            parts.extend(p for p in subcommand.split() if p)
        command = _lookup_command(self.harness.bot.tree, parts)
        if isinstance(command, Group):
            raise AssertionError(f"/{' '.join(parts)} is a group, not a command")
        channel_id = int(channel or self.harness.games_channel_id)
        merged = dict(options)
        merged.setdefault(focused, "")
        data = _nest_command_data(parts, command, merged)

        def _mark_focused(node: dict[str, Any]) -> None:
            for opt in node.get("options") or []:
                if opt.get("name") == focused and "value" in opt:
                    opt["focused"] = True
                    return
                _mark_focused(opt)

        _mark_focused(data)
        payload = self._interaction_payload(
            type=4,
            channel_id=channel_id,
            data=self._with_resolved(data, channel_id),
        )
        result = await self._dispatch(payload)
        return result.choices or []

    async def click(
        self,
        message: dict[str, Any] | int,
        *,
        label: str | None = None,
        custom_id: str | None = None,
        emoji: str | None = None,
        source: str | None = None,
        allow_disabled: bool = False,
    ) -> InteractionResult:
        """Click a button on *message* (type 3, component_type 2)."""
        payload_msg = self._resolve_message(message)
        match = None
        for button in buttons(payload_msg):
            if label is not None and (button.label or "") != label:
                continue
            if custom_id is not None and button.custom_id != custom_id:
                continue
            if emoji is not None and (button.emoji or "") != emoji:
                continue
            if source is not None and button.source != source:
                continue
            match = button
            break
        if match is None:
            found = [
                f"label={b.label!r} source={b.source!r} id={b.custom_id!r} disabled={b.disabled}"
                for b in buttons(payload_msg)
            ]
            raise AssertionError(
                "button not found "
                f"(label={label!r} custom_id={custom_id!r} emoji={emoji!r} source={source!r}); "
                f"available: {found}"
            )
        if match.disabled and not allow_disabled:
            raise AssertionError(f"button {match.label!r} ({match.source}) is disabled")
        if not match.custom_id:
            raise AssertionError(
                f"button {match.label!r} has no custom_id (link button?)"
            )
        data = {
            "custom_id": match.custom_id,
            "component_type": _COMPONENT_BUTTON,
        }
        payload = self._interaction_payload(
            type=3,
            channel_id=int(payload_msg["channel_id"]),
            data=data,
            message=payload_msg,
        )
        return await self._dispatch(payload)

    async def click_custom_id(
        self,
        message_or_id: dict[str, Any] | int,
        custom_id: str,
        component_type: int = 2,
        values: list[str] | None = None,
        *,
        channel_id: int | None = None,
    ) -> InteractionResult:
        """Dispatch a component interaction with a raw/forged *custom_id*."""
        payload_msg = self._resolve_message(message_or_id)
        data: dict[str, Any] = {
            "custom_id": custom_id,
            "component_type": int(component_type),
        }
        if values is not None:
            data["values"] = list(values)
        payload = self._interaction_payload(
            type=3,
            channel_id=int(channel_id or payload_msg["channel_id"]),
            data=data,
            message=payload_msg,
        )
        return await self._dispatch(payload)

    async def dispatch_component(
        self,
        message_or_id: dict[str, Any] | int,
        custom_id: str,
        *,
        component_type: int = 2,
        values: list[str] | None = None,
        channel_id: int | None = None,
    ) -> str:
        """Gateway component interaction that does not require a successful callback.

        Returns the interaction token. Use this for forged or expired custom ids
        where the bot may refuse to ack.
        """
        payload_msg = self._resolve_message(message_or_id)
        data: dict[str, Any] = {
            "custom_id": custom_id,
            "component_type": int(component_type),
        }
        if values is not None:
            data["values"] = list(values)
        payload = self._interaction_payload(
            type=3,
            channel_id=int(channel_id or payload_msg["channel_id"]),
            data=data,
            message=payload_msg,
        )
        self.harness.bot._connection.parse_interaction_create(payload)
        await self.harness.settle()
        return str(payload["token"])

    async def select(
        self,
        message: dict[str, Any] | int,
        values: list[str],
        *,
        custom_id: str | None = None,
        placeholder: str | None = None,
        source: str | None = None,
    ) -> InteractionResult:
        payload_msg = self._resolve_message(message)
        match = None
        for sel in selects(payload_msg):
            if custom_id is not None and sel.custom_id != custom_id:
                continue
            if placeholder is not None and (sel.placeholder or "") != placeholder:
                continue
            if source is not None and sel.source != source:
                continue
            match = sel
            break
        if match is None:
            found = [
                f"placeholder={s.placeholder!r} source={s.source!r} id={s.custom_id!r}"
                for s in selects(payload_msg)
            ]
            raise AssertionError(f"select not found; available: {found}")
        if match.disabled:
            raise AssertionError(f"select {match.placeholder!r} is disabled")
        if not match.custom_id:
            raise AssertionError("select has no custom_id")
        data = {
            "custom_id": match.custom_id,
            "component_type": match.component_type,
            "values": list(values),
        }
        payload = self._interaction_payload(
            type=3,
            channel_id=int(payload_msg["channel_id"]),
            data=data,
            message=payload_msg,
        )
        return await self._dispatch(payload)

    async def submit_modal(
        self,
        result_or_modal: InteractionResult | dict[str, Any],
        **field_values: Any,
    ) -> InteractionResult:
        if isinstance(result_or_modal, InteractionResult):
            modal = result_or_modal.modal
        else:
            modal = result_or_modal
        if not modal:
            raise AssertionError("no modal to submit")
        provided = dict(field_values)
        components: list[dict[str, Any]] = []
        for item in walk_components(modal.get("components") or []):
            custom_id = item.get("custom_id")
            if not custom_id:
                continue
            ctype = int(item.get("type") or 0)
            if ctype == 4:
                if custom_id not in provided:
                    default = item.get("value") or item.get("placeholder") or "1"
                    provided[custom_id] = str(default)
                components.append(
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 4,
                                "custom_id": custom_id,
                                "value": provided[custom_id],
                            }
                        ],
                    }
                )
            elif ctype in {3, 5, 6, 7, 8}:
                if custom_id not in provided:
                    continue
                raw = provided[custom_id]
                values = raw if isinstance(raw, list) else [str(raw)]
                components.append(
                    {
                        "type": ctype,
                        "custom_id": custom_id,
                        "values": [str(v) for v in values],
                    }
                )
        for name, value in field_values.items():
            if any(
                (
                    row.get("custom_id") == name
                    or (row.get("components") or [{}])[0].get("custom_id") == name
                )
                for row in components
            ):
                continue
            if isinstance(value, list):
                components.append(
                    {"type": 3, "custom_id": name, "values": [str(v) for v in value]}
                )
            else:
                components.append(
                    {
                        "type": 1,
                        "components": [
                            {"type": 4, "custom_id": name, "value": str(value)}
                        ],
                    }
                )
        data = {"custom_id": modal.get("custom_id"), "components": components}
        channel_id = self.harness.games_channel_id
        parent_message: dict[str, Any] | None = None
        if isinstance(result_or_modal, InteractionResult):
            ix = self.harness.discord.interactions.get(result_or_modal.token)
            if ix is not None:
                channel_id = ix.channel_id
                if ix.message_id is not None:
                    stored = self.harness.discord.messages.get(ix.message_id)
                    if stored is not None:
                        parent_message = stored.payload
        payload = self._interaction_payload(
            type=5, channel_id=channel_id, data=data, message=parent_message
        )
        return await self._dispatch(payload)

    async def say(self, channel: int, content: str) -> None:
        """MESSAGE_CREATE via ``parse_message_create`` (mention-prefix admin commands)."""
        user = self.harness.discord.users[self.id]
        stored_channel = self.harness.discord.channels[int(channel)]
        payload = {
            "id": str(self.harness.discord.ids.next()),
            "type": 0,
            "channel_id": str(channel),
            "guild_id": str(stored_channel.guild_id)
            if stored_channel.guild_id
            else None,
            "author": user.payload(),
            "content": content,
            "timestamp": "2020-01-01T00:00:00.000+00:00",
            "edited_timestamp": None,
            "tts": False,
            "mention_everyone": False,
            "mentions": [self.harness.discord.bot_user_payload()],
            "mention_roles": [],
            "attachments": [],
            "embeds": [],
            "pinned": False,
            "flags": 0,
            "components": [],
        }
        if payload["guild_id"] is None:
            payload.pop("guild_id")
        self.harness.bot._connection.parse_message_create(payload)
        await self.harness.settle()

    def _resolve_message(self, message: dict[str, Any] | int) -> dict[str, Any]:
        if isinstance(message, dict):
            mid = int(message["id"])
        else:
            mid = int(message)
        current = self.harness.discord.get_message(mid)
        if current is None:
            raise AssertionError(f"message {mid} is gone")
        return current

    def _interaction_payload(
        self,
        *,
        type: int,
        channel_id: int,
        data: dict[str, Any],
        message: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        fake = self.harness.discord
        channel = fake.channels[channel_id]
        guild_id = channel.guild_id if channel.guild_id is not None else self.guild_id
        if channel.type == 1:
            guild_id = None
        ix = fake.register_interaction(
            user_id=self.id,
            channel_id=channel_id,
            guild_id=guild_id,
            type=type,
            message_id=int(message["id"]) if message is not None else None,
        )
        channel_payload = {
            "id": str(channel.id),
            "type": channel.type,
            "name": channel.name,
            "guild_id": str(channel.guild_id) if channel.guild_id else None,
        }
        if channel.parent_id is not None:
            channel_payload["parent_id"] = str(channel.parent_id)
        if channel.type in (10, 11, 12):
            # Discord sends the whole thread; discord.py needs it when the
            # thread isn't cached (e.g. archived and not yet fetched).
            channel_payload = channel.payload(fake)
        payload: dict[str, Any] = {
            "id": str(ix.id),
            "application_id": str(fake.application_id),
            "type": type,
            "token": ix.token,
            "version": 1,
            "channel_id": str(channel_id),
            "channel": channel_payload,
            "data": data,
            "attachment_size_limit": 26214400,
            "locale": "en-US",
            "entitlements": [],
        }
        if guild_id is not None:
            member = fake.members[(guild_id, self.id)]
            payload["guild_id"] = str(guild_id)
            payload["member"] = member.payload(
                permissions=fake.computed_permissions(guild_id, self.id)
            )
            payload["app_permissions"] = fake.computed_permissions(
                guild_id, fake.bot_user_id
            )
            payload["guild_locale"] = "en-US"
            payload["authorizing_integration_owners"] = {"0": str(guild_id)}
            payload["context"] = 0
        else:
            payload["user"] = fake.users[self.id].payload()
            payload["app_permissions"] = "0"
            payload["authorizing_integration_owners"] = {"1": str(self.id)}
            payload["context"] = 1
        if message is not None:
            payload["message"] = message
        return payload

    def _with_resolved(self, data: dict[str, Any], channel_id: int) -> dict[str, Any]:
        fake = self.harness.discord
        channel = fake.channels.get(int(channel_id))
        guild_id = channel.guild_id if channel is not None else self.guild_id
        users: dict[str, Any] = {}
        members: dict[str, Any] = {}
        channels: dict[str, Any] = {}
        roles: dict[str, Any] = {}

        def _add_user(raw: Any) -> None:
            try:
                uid = int(getattr(raw, "id", raw))
            except TypeError, ValueError:
                return
            stored = fake.users.get(uid)
            if stored is None:
                return
            key = str(uid)
            users[key] = stored.payload()
            if guild_id is None:
                return
            member = fake.members.get((guild_id, uid))
            if member is None:
                return
            mp = member.payload(
                include_user=False,
                permissions=fake.computed_permissions(guild_id, uid),
            )
            members[key] = mp

        def _add_channel(raw: Any) -> None:
            try:
                cid = int(getattr(raw, "id", raw))
            except TypeError, ValueError:
                return
            stored = fake.channels.get(cid)
            if stored is None:
                return
            channels[str(cid)] = stored.payload(fake)

        def _add_role(raw: Any) -> None:
            try:
                rid = int(getattr(raw, "id", raw))
            except TypeError, ValueError:
                return
            stored = fake.roles.get(rid)
            if stored is None:
                return
            roles[str(rid)] = stored.payload()

        def _walk(node: dict[str, Any]) -> None:
            for opt in node.get("options") or []:
                _walk(opt)
                if "value" not in opt:
                    continue
                otype = int(opt.get("type") or 0)
                value = opt["value"]
                if otype == _OPTION_USER:
                    _add_user(value)
                elif otype == _OPTION_CHANNEL:
                    _add_channel(value)
                elif otype == _OPTION_ROLE:
                    _add_role(value)
                elif otype == _OPTION_MENTIONABLE:
                    _add_user(value)
                    _add_role(value)

        _walk(data)
        resolved: dict[str, Any] = {}
        if users:
            resolved["users"] = users
        if members:
            resolved["members"] = members
        if channels:
            resolved["channels"] = channels
        if roles:
            resolved["roles"] = roles
        if resolved:
            data = dict(data)
            data["resolved"] = resolved
        return data

    async def _dispatch(self, payload: dict[str, Any]) -> InteractionResult:
        token = payload["token"]
        loop = asyncio.get_running_loop()
        before = {task for task in asyncio.all_tasks(loop) if not task.done()}
        self.harness.bot._connection.parse_interaction_create(payload)
        await asyncio.sleep(0)
        spawned = {
            task
            for task in asyncio.all_tasks(loop)
            if not task.done() and task not in before and _is_discord_handler_task(task)
        }
        if spawned:
            _done, pending = await asyncio.wait(spawned, timeout=15.0)
            if pending:
                raise AssertionError(
                    f"interaction {token} handler still running after 15s "
                    f"(type={payload.get('type')})"
                )
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            ix = self.harness.discord.interactions.get(token)
            if ix is not None and ix.responded:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError(
                f"interaction {token} never received a callback "
                f"(type={payload.get('type')})"
            )
        await self.harness.settle()
        return self.harness.discord.result_for(token)
