"""In-memory Discord: intercepts discord.py REST and mirrors gateway cache updates."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlparse

import discord
from discord.http import Route
from discord.permissions import Permissions

EPHEMERAL = 64
IS_COMPONENTS_V2 = 32768

_CALLBACK_MESSAGE = 4
_CALLBACK_DEFERRED_MESSAGE = 5
_CALLBACK_DEFERRED_UPDATE = 6
_CALLBACK_UPDATE_MESSAGE = 7
_CALLBACK_AUTOCOMPLETE = 8
_CALLBACK_MODAL = 9

_ALL_PERMISSIONS = str(Permissions.all().value)
_DEFAULT_EVERYONE = str(
    Permissions(
        create_instant_invite=True,
        add_reactions=True,
        stream=True,
        view_channel=True,
        send_messages=True,
        embed_links=True,
        attach_files=True,
        read_message_history=True,
        mention_everyone=True,
        use_external_emojis=True,
        connect=True,
        speak=True,
        use_voice_activation=True,
        change_nickname=True,
        use_application_commands=True,
        create_public_threads=True,
        create_private_threads=True,
        use_external_stickers=True,
        send_messages_in_threads=True,
    ).value
)
_ISO = "%Y-%m-%dT%H:%M:%S.000+00:00"
_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".json": "application/json",
    ".txt": "text/plain",
}


class SnowflakeGen:
    """Monotonic Discord-like snowflakes."""

    __slots__ = ("_n",)

    def __init__(self, start: int = 1_100_000_000_000_000_000) -> None:
        self._n = start

    def next(self) -> int:
        self._n += 1
        return self._n


def _now() -> str:
    return datetime.now(UTC).strftime(_ISO)


def _ids_from_route(route: Route) -> dict[str, str]:
    """Map template placeholders in ``route.path`` to values from ``route.url``."""
    template = route.path
    parsed = urlparse(route.url)
    actual = re.sub(r"^/api/v\d+", "", parsed.path)
    t_parts = template.strip("/").split("/")
    a_parts = actual.strip("/").split("/")
    ids: dict[str, str] = {}
    for t_part, a_part in zip(t_parts, a_parts, strict=False):
        if t_part.startswith("{") and t_part.endswith("}"):
            ids[t_part[1:-1]] = unquote(a_part)
    return ids


def _json_body(
    *, json_kw: Any = None, form: Any = None, payload: Any = None, multipart: Any = None
) -> dict[str, Any] | list[Any]:
    if payload is not None:
        if isinstance(payload, (bytes, str)):
            return json.loads(payload)
        return payload
    if json_kw is not None:
        if isinstance(json_kw, (bytes, str)):
            return json.loads(json_kw)
        return json_kw
    for parts in (form, multipart):
        if not parts:
            continue
        for part in parts:
            if part.get("name") != "payload_json":
                continue
            value = part.get("value")
            if isinstance(value, (bytes, bytearray)):
                value = value.decode()
            if isinstance(value, str):
                return json.loads(value)
            if isinstance(value, dict):
                return dict(value)
    return {}


def _filenames(
    *, files: Any = None, form: Any = None, multipart: Any = None
) -> list[str]:
    names: list[str] = []
    for collection in (files,):
        if not collection:
            continue
        for item in collection:
            name = getattr(item, "filename", None)
            if name:
                names.append(str(name))
    for parts in (form, multipart):
        if not parts:
            continue
        for part in parts:
            name = part.get("filename")
            if name:
                names.append(str(name))
    return names


_HTTP_REASONS = {
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    500: "Internal Server Error",
    502: "Bad Gateway",
}

_DM_CLOSED_CODE = 50007
_DM_CLOSED_MESSAGE = "Cannot send messages to this user"
_THREAD_ARCHIVED_CODE = 50083
_THREAD_ARCHIVED_MESSAGE = "Thread is archived"
_MISSING_ACCESS_CODE = 50001
_UNKNOWN_CHANNEL_CODE = 10003
_UNKNOWN_GUILD_CODE = 10004


class FakeHTTPResponse:
    """Minimal aiohttp-like response so discord.py can construct HTTPException subclasses."""

    def __init__(
        self,
        status: int,
        reason: str | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.reason = reason or _HTTP_REASONS.get(status, "Error")
        self.headers: dict[str, str] = headers or {}


FakeHTTPError = FakeHTTPResponse


def _http_error(
    status: int,
    message: str,
    *,
    code: int = 0,
    reason: str | None = None,
) -> None:
    """Raise the discord.py exception HTTPClient.request would raise for *status*."""
    response = FakeHTTPResponse(status, reason)
    payload = {"message": message, "code": int(code or 0)}
    if status == 403:
        raise discord.Forbidden(response, payload)
    if status == 404:
        raise discord.NotFound(response, payload)
    if status >= 500:
        raise discord.DiscordServerError(response, payload)
    raise discord.HTTPException(response, payload)


def _not_found(what: str) -> None:
    _http_error(404, f"Unknown {what}", code=0)


def _user_payload(
    user_id: int,
    name: str,
    *,
    bot: bool = False,
    discriminator: str = "0",
) -> dict[str, Any]:
    return {
        "id": str(user_id),
        "username": name,
        "discriminator": discriminator,
        "global_name": name,
        "avatar": None,
        "bot": bot,
        "public_flags": 0,
    }


@dataclass
class StoredUser:
    id: int
    name: str
    bot: bool = False
    discriminator: str = "0"

    def payload(self) -> dict[str, Any]:
        return _user_payload(
            self.id, self.name, bot=self.bot, discriminator=self.discriminator
        )


@dataclass
class StoredMember:
    user: StoredUser
    nick: str | None = None
    roles: list[int] = field(default_factory=list)

    def payload(
        self, *, include_user: bool = True, permissions: str | None = None
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "roles": [str(r) for r in self.roles],
            "joined_at": "2020-01-01T00:00:00.000+00:00",
            "deaf": False,
            "mute": False,
            "flags": 0,
            "nick": self.nick,
            "permissions": permissions
            if permissions is not None
            else _DEFAULT_EVERYONE,
        }
        if include_user:
            data["user"] = self.user.payload()
        return data


@dataclass
class StoredRole:
    id: int
    guild_id: int
    name: str
    permissions: str
    position: int = 0
    managed: bool = False
    color: int = 0
    tags: dict[str, Any] | None = None

    def payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": str(self.id),
            "name": self.name,
            "permissions": str(self.permissions),
            "position": self.position,
            "color": self.color,
            "colors": {
                "primary_color": self.color,
                "secondary_color": None,
                "tertiary_color": None,
            },
            "hoist": False,
            "managed": self.managed,
            "mentionable": False,
            "flags": 0,
        }
        if self.tags is not None:
            data["tags"] = dict(self.tags)
        return data


@dataclass
class StoredChannel:
    id: int
    guild_id: int | None
    name: str
    type: int
    parent_id: int | None = None
    topic: str | None = None
    position: int = 0
    owner_id: int | None = None
    archived: bool = False
    locked: bool = False
    auto_archive_duration: int = 1440
    member_ids: set[int] = field(default_factory=set)
    recipient_id: int | None = None

    def payload(self, fake: FakeDiscord) -> dict[str, Any]:
        if self.type == 1:
            recipient = fake.users[self.recipient_id] if self.recipient_id else None
            return {
                "id": str(self.id),
                "type": 1,
                "last_message_id": None,
                "recipients": [recipient.payload()] if recipient else [],
            }
        if self.type in (10, 11, 12):
            return {
                "id": str(self.id),
                "guild_id": str(self.guild_id),
                "parent_id": str(self.parent_id),
                "owner_id": str(self.owner_id or fake.bot_user_id),
                "name": self.name,
                "type": self.type,
                "member_count": max(1, len(self.member_ids)),
                "message_count": len(fake._channel_messages.get(self.id, [])),
                "total_message_sent": len(fake._channel_messages.get(self.id, [])),
                "rate_limit_per_user": 0,
                "last_message_id": None,
                "flags": 0,
                "newly_created": True,
                "thread_metadata": {
                    "archived": self.archived,
                    "auto_archive_duration": self.auto_archive_duration,
                    "archive_timestamp": _now(),
                    "locked": self.locked,
                    "invitable": True,
                    "create_timestamp": _now(),
                },
            }
        return {
            "id": str(self.id),
            "type": self.type,
            "guild_id": str(self.guild_id),
            "name": self.name,
            "position": self.position,
            "permission_overwrites": [],
            "nsfw": False,
            "parent_id": str(self.parent_id) if self.parent_id else None,
            "topic": self.topic,
            "last_message_id": None,
            "rate_limit_per_user": 0,
        }


@dataclass
class StoredGuild:
    id: int
    name: str
    owner_id: int
    channel_ids: list[int] = field(default_factory=list)
    member_ids: list[int] = field(default_factory=list)
    role_ids: list[int] = field(default_factory=list)


@dataclass
class StoredMessage:
    payload: dict[str, Any]
    channel_id: int
    ephemeral: bool = False
    recipient_id: int | None = None
    deleted: bool = False
    attachment_filenames: list[str] = field(default_factory=list)
    revisions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def id(self) -> int:
        return int(self.payload["id"])


@dataclass
class StoredInteraction:
    id: int
    token: str
    type: int
    user_id: int
    channel_id: int
    guild_id: int | None
    application_id: int
    message_id: int | None = None
    callback_type: int | None = None
    original_id: int | None = None
    ephemeral: bool = False
    followup_ids: list[int] = field(default_factory=list)
    modal: dict[str, Any] | None = None
    choices: list[dict[str, Any]] | None = None
    responded: bool = False


@dataclass
class InteractionResult:
    """What Discord showed after an interaction callback (and followups)."""

    token: str
    callback_type: int | None
    message: dict[str, Any] | None
    followups: list[dict[str, Any]]
    modal: dict[str, Any] | None
    ephemeral: bool
    choices: list[dict[str, Any]] | None = None
    _discord: FakeDiscord | None = field(default=None, repr=False, compare=False)
    _user_id: int | None = field(default=None, repr=False, compare=False)

    def view(self) -> dict[str, Any]:
        """Live original or followup payload, else this user's latest ephemeral."""
        candidates: list[dict[str, Any]] = []
        if self.message is not None:
            candidates.append(self.message)
        candidates.extend(self.followups)
        fake = self._discord
        if fake is not None:
            for payload in reversed(candidates):
                current = fake.get_message(int(payload["id"]))
                if current is not None:
                    return current
            if self._user_id is not None:
                ephemerals = fake.ephemerals_for(self._user_id)
                if ephemerals:
                    return ephemerals[-1]
        elif candidates:
            return candidates[-1]
        raise AssertionError("interaction produced no visible message")

    def text(self) -> str:
        """Flatten this interaction's callback message and followups.

        Uses live payloads so later edits of the same messages are included.
        Does not mix in unrelated ephemerals from the same user.
        """
        from tests.harness.render import text as flatten

        fake = self._discord
        seen: set[int] = set()
        chunks: list[str] = []

        def _add(payload: dict[str, Any] | None) -> None:
            if not payload:
                return
            mid = int(payload.get("id") or 0)
            live = payload
            if fake is not None and mid:
                live = fake.get_message(mid) or payload
            if mid:
                if mid in seen:
                    return
                seen.add(mid)
            blob = flatten(live)
            if blob:
                chunks.append(blob)

        _add(self.message)
        for follow in self.followups:
            _add(follow)
        return "\n".join(chunks)


@dataclass
class StoredEmoji:
    id: int
    name: str
    animated: bool = False


class FakeDiscord:
    """In-memory Discord API used by patching discord.py transport choke points."""

    def __init__(self) -> None:
        self.ids = SnowflakeGen()
        self.bot_user_id = self.ids.next()
        self.application_id = self.ids.next()
        self.bot_username = "StrifeTest"
        self.users: dict[int, StoredUser] = {}
        self.guilds: dict[int, StoredGuild] = {}
        self.channels: dict[int, StoredChannel] = {}
        self.members: dict[tuple[int, int], StoredMember] = {}
        self.roles: dict[int, StoredRole] = {}
        self.emojis: dict[int, StoredEmoji] = {}
        self.messages: dict[int, StoredMessage] = {}
        self._channel_messages: dict[int, list[int]] = {}
        self._ephemerals: dict[int, list[int]] = {}
        self.dms: dict[int, int] = {}
        self.interactions: dict[str, StoredInteraction] = {}
        self.rest_call_count = 0
        self.bot: discord.Client | None = None
        self._closed_dms: set[int] = set()
        self._fail_next: list[tuple[str, str, int, int | None, str | None]] = []
        self._sticky_faults: dict[tuple[str, str], tuple[int, dict[str, str]]] = {}
        self.sticky_fault_hits: dict[tuple[str, str], int] = {}
        self._auto_archived: set[int] = set()
        # Guilds the bot was removed from -> True once the server itself is deleted.
        self._left_guilds: dict[int, bool] = {}
        self.application_commands: list[dict[str, Any]] = []
        self.guild_commands: dict[int, list[dict[str, Any]]] = {}
        self.add_user(self.bot_user_id, self.bot_username, bot=True)

    def add_user(self, user_id: int, name: str, *, bot: bool = False) -> StoredUser:
        user = StoredUser(id=user_id, name=name, bot=bot)
        self.users[user_id] = user
        return user

    def add_guild(
        self, name: str = "Test Guild", *, owner_id: int | None = None
    ) -> StoredGuild:
        guild_id = self.ids.next()
        guild = StoredGuild(
            id=guild_id,
            name=name,
            owner_id=owner_id or self.bot_user_id,
        )
        self.guilds[guild_id] = guild
        everyone = StoredRole(
            id=guild_id,
            guild_id=guild_id,
            name="@everyone",
            permissions=_DEFAULT_EVERYONE,
            position=0,
        )
        self.roles[everyone.id] = everyone
        guild.role_ids.append(everyone.id)
        bot_role = StoredRole(
            id=self.ids.next(),
            guild_id=guild_id,
            name="StrifeTest",
            permissions=_ALL_PERMISSIONS,
            position=1,
            managed=True,
            tags={"bot_id": str(self.bot_user_id)},
        )
        self.roles[bot_role.id] = bot_role
        guild.role_ids.append(bot_role.id)
        self.add_member(guild_id, self.bot_user_id)
        if owner_id is not None:
            self.add_member(guild_id, owner_id)
        return guild

    def add_text_channel(self, guild_id: int, name: str) -> StoredChannel:
        channel = StoredChannel(
            id=self.ids.next(),
            guild_id=guild_id,
            name=name,
            type=0,
        )
        self.channels[channel.id] = channel
        self.guilds[guild_id].channel_ids.append(channel.id)
        return channel

    def add_member(
        self, guild_id: int, user_id: int, *, nick: str | None = None
    ) -> StoredMember:
        user = self.users[user_id]
        existing = self.members.get((guild_id, user_id))
        if existing is not None:
            return existing
        roles = [guild_id]
        guild = self.guilds[guild_id]
        if user.bot:
            for rid in guild.role_ids:
                role = self.roles.get(rid)
                if role is not None and role.managed and rid != guild_id:
                    roles.append(rid)
                    break
        member = StoredMember(user=user, nick=nick, roles=roles)
        self.members[(guild_id, user_id)] = member
        if user_id not in guild.member_ids:
            guild.member_ids.append(user_id)
        return member

    def computed_permissions(self, guild_id: int, user_id: int) -> str:
        guild = self.guilds[guild_id]
        if user_id == guild.owner_id:
            return _ALL_PERMISSIONS
        bits = 0
        member = self.members.get((guild_id, user_id))
        role_ids = list(member.roles) if member is not None else [guild_id]
        if guild_id not in role_ids:
            role_ids.insert(0, guild_id)
        for role_id in role_ids:
            role = self.roles.get(role_id)
            if role is None or role.guild_id != guild_id:
                continue
            bits |= int(role.permissions)
        perms = Permissions(bits)
        if perms.administrator:
            return _ALL_PERMISSIONS
        return str(bits)

    def grant(
        self,
        guild_id: int,
        user_id: int,
        *,
        administrator: bool = False,
        manage_guild: bool = False,
    ) -> StoredRole:
        """Give *user_id* a role with the requested guild permissions and feed Discord events."""
        if not administrator and not manage_guild:
            raise AssertionError(
                "grant() requires administrator=True and/or manage_guild=True"
            )
        perms = Permissions.none()
        labels: list[str] = []
        if administrator:
            perms.administrator = True
            labels.append("administrator")
        if manage_guild:
            perms.manage_guild = True
            labels.append("manage_guild")
        guild = self.guilds[guild_id]
        member = self.members.get((guild_id, user_id))
        if member is None:
            member = self.add_member(guild_id, user_id)
        position = (
            max((self.roles[rid].position for rid in guild.role_ids), default=0) + 1
        )
        role = StoredRole(
            id=self.ids.next(),
            guild_id=guild_id,
            name="+".join(labels),
            permissions=str(perms.value),
            position=position,
        )
        self.roles[role.id] = role
        guild.role_ids.append(role.id)
        if role.id not in member.roles:
            member.roles.append(role.id)
        self._feed_role_create(role)
        self._feed_member_update(guild_id, user_id)
        return role

    def bot_user_payload(self) -> dict[str, Any]:
        payload = self.users[self.bot_user_id].payload()
        payload.update(
            {"verified": True, "mfa_enabled": False, "flags": 0, "email": None}
        )
        return payload

    def attach_bot(self, bot: discord.Client, *, primary: bool = True) -> None:
        """Route *bot*'s REST calls here; *primary* also makes it the gateway target."""
        if primary:
            self.bot = bot

        async def _http_request(
            route: Route, *, files=None, form=None, **kwargs: Any
        ) -> Any:
            return await self.handle_http(route, files=files, form=form, **kwargs)

        bot.http.request = _http_request  # type: ignore[method-assign]

    def guild_create_payload(self, guild_id: int) -> dict[str, Any]:
        guild = self.guilds[guild_id]
        channels = [
            self.channels[cid].payload(self)
            for cid in guild.channel_ids
            if self.channels[cid].type not in (10, 11, 12)
        ]
        threads = [
            ch.payload(self)
            for ch in self.channels.values()
            if ch.guild_id == guild_id
            and ch.type in (10, 11, 12)
            and not (ch.archived and ch.id in self._auto_archived)
        ]
        members = [
            self.members[(guild_id, uid)].payload(
                permissions=self.computed_permissions(guild_id, uid)
            )
            for uid in guild.member_ids
            if (guild_id, uid) in self.members
        ]
        roles = [
            self.roles[rid].payload() for rid in guild.role_ids if rid in self.roles
        ]
        if not roles:
            roles = [
                {
                    "id": str(guild.id),
                    "name": "@everyone",
                    "permissions": _DEFAULT_EVERYONE,
                    "position": 0,
                    "color": 0,
                    "colors": {
                        "primary_color": 0,
                        "secondary_color": None,
                        "tertiary_color": None,
                    },
                    "hoist": False,
                    "managed": False,
                    "mentionable": False,
                    "flags": 0,
                }
            ]
        return {
            "id": str(guild.id),
            "name": guild.name,
            "icon": None,
            "splash": None,
            "discovery_splash": None,
            "owner_id": str(guild.owner_id),
            "region": "us-east",
            "afk_channel_id": None,
            "afk_timeout": 300,
            "widget_enabled": False,
            "widget_channel_id": None,
            "verification_level": 0,
            "default_message_notifications": 0,
            "explicit_content_filter": 0,
            "roles": roles,
            "emojis": [],
            "features": [],
            "mfa_level": 0,
            "application_id": None,
            "system_channel_id": None,
            "system_channel_flags": 0,
            "rules_channel_id": None,
            "vanity_url_code": None,
            "description": None,
            "banner": None,
            "premium_tier": 0,
            "premium_subscription_count": 0,
            "preferred_locale": "en-US",
            "public_updates_channel_id": None,
            "nsfw_level": 0,
            "stickers": [],
            "stage_instances": [],
            "guild_scheduled_events": [],
            "safety_alerts_channel_id": None,
            "unavailable": False,
            "joined_at": "2020-01-01T00:00:00.000+00:00",
            "large": False,
            "member_count": len(members),
            "voice_states": [],
            "members": members,
            "channels": channels,
            "threads": threads,
            "presences": [],
        }

    def get_message(self, message_id: int) -> dict[str, Any] | None:
        stored = self.messages.get(message_id)
        if stored is None or stored.deleted:
            return None
        return stored.payload

    def messages_in(
        self, channel_id: int, *, include_deleted: bool = False
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for mid in self._channel_messages.get(channel_id, []):
            stored = self.messages[mid]
            if stored.ephemeral:
                continue
            if stored.deleted and not include_deleted:
                continue
            out.append(stored.payload)
        return out

    def ephemerals_for(self, user_id: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for mid in self._ephemerals.get(user_id, []):
            stored = self.messages[mid]
            if stored.deleted:
                continue
            out.append(stored.payload)
        return out

    def dms_for(self, user_id: int) -> list[dict[str, Any]]:
        channel_id = self.dms.get(user_id)
        if channel_id is None:
            return []
        return self.messages_in(channel_id)

    def newest_thread(self, parent_id: int) -> StoredChannel | None:
        threads = [
            ch
            for ch in self.channels.values()
            if ch.parent_id == parent_id and ch.type in (10, 11, 12)
        ]
        if not threads:
            return None
        return max(threads, key=lambda ch: ch.id)

    def thread_for(
        self, parent_id: int, *, name_contains: str | None = None
    ) -> StoredChannel:
        threads = [
            ch
            for ch in self.channels.values()
            if ch.parent_id == parent_id and ch.type in (10, 11, 12)
        ]
        if name_contains:
            threads = [ch for ch in threads if name_contains.lower() in ch.name.lower()]
        if not threads:
            raise AssertionError(
                f"no thread in channel {parent_id}"
                + (f" containing {name_contains!r}" if name_contains else "")
            )
        return max(threads, key=lambda ch: ch.id)

    def close_dms(self, user_id: int) -> None:
        """Make REST DM creation and DM sends to *user_id* fail with Discord 50007."""
        self._closed_dms.add(int(user_id))

    def fail_next(
        self,
        method: str,
        path_template: str,
        status: int = 500,
        code: int | None = None,
        message: str | None = None,
    ) -> None:
        """Fail the next matching REST/webhook call with an HTTP error, then clear.

        *path_template* is discord.py's route path, e.g. ``/channels/{channel_id}/messages``.
        """
        self._fail_next.append(
            (method.upper(), path_template, int(status), code, message)
        )

    def unconsumed_faults(self) -> list[tuple[str, str, int]]:
        """``fail_next`` faults the bot never hit; teardown fails the test if any remain."""
        return [(method, path, status) for method, path, status, _, _ in self._fail_next]

    def fail_until_cleared(
        self, method: str, path_template: str, status: int = 500, **ids: int
    ) -> None:
        """Fail every matching REST call with *status* until ``clear_fault``.

        *ids* narrows the fault to route ids, e.g. ``channel_id=thread.id``.
        Hits are counted in ``sticky_fault_hits[(METHOD, path_template)]``.
        """
        key = (method.upper(), path_template)
        self._sticky_faults[key] = (
            int(status),
            {name: str(int(value)) for name, value in ids.items()},
        )
        self.sticky_fault_hits.setdefault(key, 0)

    def auto_archive_thread(self, thread_id: int) -> None:
        """Thread auto-archived while the bot was down (no THREAD_UPDATE).

        Like Discord, the next ``GUILD_CREATE`` leaves it out while it stays
        archived, so the bot has to fetch it over REST.
        """
        channel = self.channels[int(thread_id)]
        if channel.type not in (10, 11, 12):
            raise AssertionError(f"channel {thread_id} is not a thread")
        channel.archived = True
        self._auto_archived.add(channel.id)

    def clear_fault(self, method: str, path_template: str) -> None:
        """Stop a ``fail_until_cleared`` fault."""
        self._sticky_faults.pop((method.upper(), path_template), None)

    def _raise_if_sticky_fault(
        self, method: str, path: str, ids: dict[str, str]
    ) -> None:
        fault = self._sticky_faults.get((method, path))
        if fault is None:
            return
        status, want = fault
        if any(ids.get(name) != value for name, value in want.items()):
            return
        self.sticky_fault_hits[(method, path)] += 1
        _http_error(status, _HTTP_REASONS.get(status, "Error"))

    def user_delete_message(self, message_id: int) -> None:
        """Moderator/user deleted a message: store as deleted and feed MESSAGE_DELETE."""
        stored = self.messages.get(int(message_id))
        if stored is None:
            raise AssertionError(f"message {message_id} is not in the fake store")
        stored.deleted = True
        self._feed_message_delete(stored)

    def user_bulk_delete(self, channel_id: int, ids: list[int]) -> None:
        """Moderator bulk-deleted messages: store as deleted and feed MESSAGE_DELETE_BULK."""
        id_list = [int(i) for i in ids]
        for mid in id_list:
            stored = self.messages.get(mid)
            if stored is not None:
                stored.deleted = True
        if self.bot is None:
            return
        payload: dict[str, Any] = {
            "ids": [str(i) for i in id_list],
            "channel_id": str(int(channel_id)),
        }
        channel = self.channels.get(int(channel_id))
        if channel and channel.guild_id:
            payload["guild_id"] = str(channel.guild_id)
        self.bot._connection.parse_message_delete_bulk(payload)

    def user_delete_channel(self, channel_id: int) -> None:
        """User/moderator deleted a channel or thread; feed THREAD_DELETE or CHANNEL_DELETE."""
        self._delete_channel(int(channel_id), notify=True)

    def delete_channel_silently(self, channel_id: int) -> None:
        """Drop a channel/thread from the store without a gateway event (deleted while down)."""
        self._delete_channel(int(channel_id), notify=False)

    def member_leave(self, guild_id: int, user_id: int) -> None:
        """A member left the guild: drop them from the store and feed GUILD_MEMBER_REMOVE."""
        gid, uid = int(guild_id), int(user_id)
        user = self.users[uid]
        self.members.pop((gid, uid), None)
        guild = self.guilds[gid]
        if uid in guild.member_ids:
            guild.member_ids.remove(uid)
        bot = self.bot
        if bot is not None and not bot.is_closed():
            bot._connection.parse_guild_member_remove(
                {"guild_id": str(gid), "user": user.payload()}
            )

    def remove_bot_from_guild(self, guild_id: int, *, deleted: bool = False) -> None:
        """Strife was kicked or banned (or *deleted*: the server was deleted).

        Feeds GUILD_DELETE without ``unavailable``. Afterwards REST calls to
        that guild's channels fail like Discord's: 403 Missing Access, or
        404 Unknown Channel once the server is deleted.
        """
        gid = int(guild_id)
        self._left_guilds[gid] = deleted
        self.members.pop((gid, self.bot_user_id), None)
        guild = self.guilds[gid]
        if self.bot_user_id in guild.member_ids:
            guild.member_ids.remove(self.bot_user_id)
        bot = self.bot
        if bot is not None and not bot.is_closed():
            bot._connection.parse_guild_delete({"id": str(gid)})

    def guild_unavailable(self, guild_id: int) -> None:
        """Discord outage: feed GUILD_DELETE with ``unavailable: true``."""
        bot = self.bot
        if bot is not None and not bot.is_closed():
            bot._connection.parse_guild_delete(
                {"id": str(int(guild_id)), "unavailable": True}
            )

    def guild_available(self, guild_id: int) -> None:
        """The outage ended: feed GUILD_CREATE with ``unavailable: false``."""
        bot = self.bot
        if bot is not None and not bot.is_closed():
            bot._connection.parse_guild_create(self.guild_create_payload(int(guild_id)))

    def user_archive_thread(self, thread_id: int) -> None:
        """User archived a thread: set archived=True and feed THREAD_UPDATE."""
        channel = self.channels.get(int(thread_id))
        if channel is None:
            _not_found("Channel")
        if channel.type not in (10, 11, 12):
            raise AssertionError(f"channel {thread_id} is not a thread")
        channel.archived = True
        self._feed_thread_update(channel)

    def _consume_fail_next(self, method: str, path: str) -> None:
        for i, (want_method, want_path, status, code, message) in enumerate(
            self._fail_next
        ):
            if want_method == method and want_path == path:
                self._fail_next.pop(i)
                _http_error(
                    status,
                    message or _HTTP_REASONS.get(status, "Error"),
                    code=int(code or 0),
                )

    def _raise_if_closed_dm(
        self,
        method: str,
        path: str,
        ids: dict[str, str],
        body: dict[str, Any],
    ) -> None:
        if not self._closed_dms:
            return
        if method == "POST" and path == "/users/@me/channels":
            recipient = body.get("recipient_id")
            if recipient is not None and int(recipient) in self._closed_dms:
                _http_error(403, _DM_CLOSED_MESSAGE, code=_DM_CLOSED_CODE)
            return
        channel_id = ids.get("channel_id")
        if channel_id is None:
            return
        channel = self.channels.get(int(channel_id))
        if channel is None or channel.type != 1:
            return
        if channel.recipient_id not in self._closed_dms:
            return
        if method in {"POST", "PUT", "PATCH"} or (
            method == "GET" and "messages" in path
        ):
            _http_error(403, _DM_CLOSED_MESSAGE, code=_DM_CLOSED_CODE)

    def _raise_if_left_guild(self, ids: dict[str, str]) -> None:
        guild_id = ids.get("guild_id")
        if guild_id is None and ids.get("channel_id") is not None:
            channel = self.channels.get(int(ids["channel_id"]))
            guild_id = None if channel is None else channel.guild_id
        if guild_id is None or int(guild_id) not in self._left_guilds:
            return
        if self._left_guilds[int(guild_id)]:
            if "guild_id" in ids:
                _http_error(404, "Unknown Guild", code=_UNKNOWN_GUILD_CODE)
            _http_error(404, "Unknown Channel", code=_UNKNOWN_CHANNEL_CODE)
        _http_error(403, "Missing Access", code=_MISSING_ACCESS_CODE)

    def _raise_if_archived_thread(
        self, method: str, path: str, ids: dict[str, str]
    ) -> None:
        if method != "POST" or path != "/channels/{channel_id}/messages":
            return
        channel_id = ids.get("channel_id")
        if channel_id is None:
            return
        channel = self.channels.get(int(channel_id))
        if channel is None or channel.type not in (10, 11, 12) or not channel.archived:
            return
        _http_error(400, _THREAD_ARCHIVED_MESSAGE, code=_THREAD_ARCHIVED_CODE)

    def register_interaction(
        self,
        *,
        user_id: int,
        channel_id: int,
        guild_id: int | None,
        type: int,
        message_id: int | None = None,
    ) -> StoredInteraction:
        token = f"tok_{self.ids.next()}"
        stored = StoredInteraction(
            id=self.ids.next(),
            token=token,
            type=type,
            user_id=user_id,
            channel_id=channel_id,
            guild_id=guild_id,
            application_id=self.application_id,
            message_id=message_id,
        )
        self.interactions[token] = stored
        return stored

    def result_for(self, token: str) -> InteractionResult:
        ix = self.interactions[token]
        message = None
        if ix.original_id is not None:
            stored = self.messages.get(ix.original_id)
            if stored is not None and not stored.deleted:
                message = stored.payload
        followups = []
        for mid in ix.followup_ids:
            stored = self.messages.get(mid)
            if stored is not None and not stored.deleted:
                followups.append(stored.payload)
        return InteractionResult(
            token=token,
            callback_type=ix.callback_type,
            message=message,
            followups=followups,
            modal=ix.modal,
            ephemeral=ix.ephemeral,
            choices=ix.choices,
            _discord=self,
            _user_id=ix.user_id,
        )

    def _author_payload(self) -> dict[str, Any]:
        return self.users[self.bot_user_id].payload()

    def _content_type_for(self, filename: str) -> str:
        lower = filename.lower()
        for suffix, ctype in _CONTENT_TYPES.items():
            if lower.endswith(suffix):
                return ctype
        return "application/octet-stream"

    def _complete_attachments(
        self, attachments: list[Any] | None, filenames: list[str] | None
    ) -> list[dict[str, Any]]:
        names = [str(n) for n in (filenames or []) if n]
        atts = [dict(a) for a in (attachments or []) if isinstance(a, dict)]
        while len(atts) < len(names):
            atts.append({"filename": names[len(atts)]})
        if not atts and names:
            atts = [{"filename": name} for name in names]
        completed: list[dict[str, Any]] = []
        for i, att in enumerate(atts):
            item = dict(att)
            name = str(
                item.get("filename") or (names[i] if i < len(names) else "file.bin")
            )
            att_id = str(item.get("id") or self.ids.next())
            url = str(
                item.get("url")
                or f"https://cdn.discordapp.com/attachments/1/{att_id}/{name}"
            )
            item["id"] = att_id
            item["filename"] = name
            item["size"] = max(1, int(item.get("size") or 256))
            item["url"] = url
            item["proxy_url"] = str(item.get("proxy_url") or url)
            item["content_type"] = str(
                item.get("content_type") or self._content_type_for(name)
            )
            completed.append(item)
        return completed

    def _record_revision(self, stored: StoredMessage) -> None:
        stored.revisions.append(copy.deepcopy(stored.payload))

    def _store_message(
        self,
        channel_id: int,
        body: dict[str, Any],
        *,
        ephemeral: bool = False,
        recipient_id: int | None = None,
        filenames: list[str] | None = None,
        message_id: int | None = None,
    ) -> dict[str, Any]:
        channel = self.channels.get(channel_id)
        mid = message_id or self.ids.next()
        flags = int(body.get("flags") or 0)
        if ephemeral:
            flags |= EPHEMERAL
        filenames = list(filenames or [])
        attachments = self._complete_attachments(
            body.get("attachments") or [], filenames
        )
        if not filenames and attachments:
            filenames = [
                str(att.get("filename")) for att in attachments if att.get("filename")
            ]
        payload: dict[str, Any] = {
            "id": str(mid),
            "type": 0,
            "channel_id": str(channel_id),
            "guild_id": str(channel.guild_id) if channel and channel.guild_id else None,
            "author": self._author_payload(),
            "content": body.get("content") or "",
            "timestamp": _now(),
            "edited_timestamp": None,
            "tts": bool(body.get("tts", False)),
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": attachments,
            "embeds": body.get("embeds") or [],
            "pinned": False,
            "flags": flags,
            "components": body.get("components") or [],
        }
        if payload["guild_id"] is None:
            payload.pop("guild_id")
        stored = StoredMessage(
            payload=payload,
            channel_id=channel_id,
            ephemeral=ephemeral,
            recipient_id=recipient_id,
            attachment_filenames=filenames,
        )
        self._record_revision(stored)
        self.messages[mid] = stored
        if ephemeral and recipient_id is not None:
            self._ephemerals.setdefault(recipient_id, []).append(mid)
        else:
            self._channel_messages.setdefault(channel_id, []).append(mid)
        return payload

    def _patch_message(
        self,
        stored: StoredMessage,
        patch: dict[str, Any],
        filenames: list[str] | None = None,
    ) -> dict[str, Any]:
        payload = stored.payload
        if "content" in patch:
            payload["content"] = (
                patch["content"] if patch["content"] is not None else ""
            )
        if "embeds" in patch:
            payload["embeds"] = patch["embeds"] or []
        if "components" in patch:
            payload["components"] = patch["components"] or []
        if "flags" in patch and patch["flags"] is not None:
            payload["flags"] = int(patch["flags"])
        names = list(filenames or [])
        if "attachments" in patch or names:
            payload["attachments"] = self._complete_attachments(
                patch.get("attachments")
                if "attachments" in patch
                else payload.get("attachments"),
                names,
            )
        elif payload.get("attachments"):
            payload["attachments"] = self._complete_attachments(
                payload.get("attachments"), stored.attachment_filenames
            )
        payload["edited_timestamp"] = _now()
        if names:
            stored.attachment_filenames = list(names)
        self._record_revision(stored)
        return payload

    def _feed_thread_create(self, channel: StoredChannel) -> None:
        if self.bot is None:
            return
        payload = channel.payload(self)
        payload["newly_created"] = True
        self.bot._connection.parse_thread_create(payload)

    def _feed_thread_update(self, channel: StoredChannel) -> None:
        if self.bot is None:
            return
        self.bot._connection.parse_thread_update(channel.payload(self))

    def _feed_thread_delete(self, channel: StoredChannel) -> None:
        if self.bot is None:
            return
        self.bot._connection.parse_thread_delete(
            {
                "id": str(channel.id),
                "guild_id": str(channel.guild_id),
                "parent_id": str(channel.parent_id),
                "type": channel.type,
            }
        )

    def _feed_channel_delete(self, channel: StoredChannel) -> None:
        if self.bot is None or channel.guild_id is None:
            return
        self.bot._connection.parse_channel_delete(
            {
                "id": str(channel.id),
                "type": channel.type,
                "guild_id": str(channel.guild_id),
            }
        )

    def _feed_role_create(self, role: StoredRole) -> None:
        if self.bot is None:
            return
        self.bot._connection.parse_guild_role_create(
            {"guild_id": str(role.guild_id), "role": role.payload()}
        )

    def _feed_member_update(self, guild_id: int, user_id: int) -> None:
        member = self.members.get((guild_id, user_id))
        if member is None or self.bot is None:
            return
        payload = member.payload(
            permissions=self.computed_permissions(guild_id, user_id)
        )
        payload["guild_id"] = str(guild_id)
        self.bot._connection.parse_guild_member_update(payload)

    def _feed_message_delete(self, stored: StoredMessage) -> None:
        if self.bot is None:
            return
        payload = {
            "id": str(stored.id),
            "channel_id": str(stored.channel_id),
        }
        channel = self.channels.get(stored.channel_id)
        if channel and channel.guild_id:
            payload["guild_id"] = str(channel.guild_id)
        self.bot._connection.parse_message_delete(payload)

    def _message_from_channel(self, channel_id: int, message_id: int) -> dict[str, Any]:
        stored = self.messages.get(message_id)
        if stored is None or stored.deleted:
            _not_found("Message")
        return stored.payload

    async def handle_http(
        self, route: Route, *, files=None, form=None, **kwargs: Any
    ) -> Any:
        self.rest_call_count += 1
        method = route.method.upper()
        path = route.path
        ids = _ids_from_route(route)
        raw_body = _json_body(json_kw=kwargs.get("json"), form=form)
        body = raw_body if isinstance(raw_body, dict) else {}
        filenames = _filenames(files=files, form=form)
        self._consume_fail_next(method, path)
        self._raise_if_sticky_fault(method, path, ids)
        self._raise_if_closed_dm(method, path, ids, body)
        self._raise_if_left_guild(ids)
        self._raise_if_archived_thread(method, path, ids)
        key = (method, path)

        if key == ("GET", "/users/@me"):
            return self.bot_user_payload()
        if key == ("GET", "/users/{user_id}"):
            user = self.users.get(int(ids["user_id"]))
            if user is None:
                _not_found("User")
            return user.payload()
        if key == ("POST", "/users/@me/channels"):
            recipient_id = int(body["recipient_id"])
            return self._ensure_dm(recipient_id).payload(self)
        if key == ("GET", "/channels/{channel_id}"):
            channel = self.channels.get(int(ids["channel_id"]))
            if channel is None:
                _not_found("Channel")
            return channel.payload(self)
        if key == ("PATCH", "/channels/{channel_id}"):
            return self._patch_channel(int(ids["channel_id"]), body)
        if key == ("DELETE", "/channels/{channel_id}"):
            self._delete_channel(int(ids["channel_id"]))
            return None
        if key == ("POST", "/channels/{channel_id}/messages"):
            return self._store_message(
                int(ids["channel_id"]), body, filenames=filenames
            )
        if key == ("GET", "/channels/{channel_id}/messages/{message_id}"):
            return self._message_from_channel(
                int(ids["channel_id"]), int(ids["message_id"])
            )
        if key == ("PATCH", "/channels/{channel_id}/messages/{message_id}"):
            stored = self.messages.get(int(ids["message_id"]))
            if stored is None or stored.deleted:
                _not_found("Message")
            return self._patch_message(stored, body, filenames)
        if key == ("DELETE", "/channels/{channel_id}/messages/{message_id}"):
            stored = self.messages.get(int(ids["message_id"]))
            if stored is None:
                _not_found("Message")
            stored.deleted = True
            self._feed_message_delete(stored)
            return None
        if key == ("POST", "/channels/{channel_id}/messages/bulk-delete"):
            id_list = [int(x) for x in (body.get("messages") or [])]
            self.user_bulk_delete(int(ids["channel_id"]), id_list)
            return None
        if key == ("GET", "/channels/{channel_id}/messages"):
            return list(reversed(self.messages_in(int(ids["channel_id"]))))[:50]
        if key == ("POST", "/channels/{channel_id}/messages/{message_id}/threads"):
            return self._create_thread_from_message(
                int(ids["channel_id"]), int(ids["message_id"]), body
            )
        if key == ("POST", "/channels/{channel_id}/threads"):
            return self._create_thread(int(ids["channel_id"]), body)
        if key == ("PUT", "/channels/{channel_id}/thread-members/{user_id}"):
            channel = self.channels.get(int(ids["channel_id"]))
            if channel is None:
                _not_found("Channel")
            channel.member_ids.add(int(ids["user_id"]))
            return None
        if key == ("PUT", "/channels/{channel_id}/thread-members/@me"):
            channel = self.channels.get(int(ids["channel_id"]))
            if channel is None:
                _not_found("Channel")
            channel.member_ids.add(self.bot_user_id)
            return None
        if key == ("GET", "/guilds/{guild_id}/members/{member_id}"):
            gid = int(ids["guild_id"])
            uid = int(ids["member_id"])
            member = self.members.get((gid, uid))
            if member is None:
                _not_found("Member")
            return member.payload(permissions=self.computed_permissions(gid, uid))
        if key == ("GET", "/applications/{application_id}/emojis"):
            return {
                "items": [
                    {
                        "id": str(e.id),
                        "name": e.name,
                        "animated": e.animated,
                        "available": True,
                    }
                    for e in self.emojis.values()
                ]
            }
        if key == ("POST", "/applications/{application_id}/emojis"):
            emoji = StoredEmoji(id=self.ids.next(), name=body["name"], animated=False)
            self.emojis[emoji.id] = emoji
            return {
                "id": str(emoji.id),
                "name": emoji.name,
                "animated": emoji.animated,
                "available": True,
            }
        if key == ("DELETE", "/applications/{application_id}/emojis/{emoji_id}"):
            self.emojis.pop(int(ids["emoji_id"]), None)
            return None
        if key == ("PUT", "/applications/{application_id}/commands"):
            commands = raw_body if isinstance(raw_body, list) else []
            return self._upsert_commands(commands)
        if key == ("GET", "/applications/{application_id}/commands"):
            return list(self.application_commands)
        if key == ("PUT", "/applications/{application_id}/guilds/{guild_id}/commands"):
            commands = raw_body if isinstance(raw_body, list) else []
            return self._upsert_commands(commands, guild_id=int(ids["guild_id"]))
        if key == (
            "GET",
            "/applications/{application_id}/guilds/{guild_id}/commands",
        ):
            return list(self.guild_commands.get(int(ids["guild_id"]), []))
        if key == (
            "PUT",
            "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me",
        ):
            return None
        if key == (
            "DELETE",
            "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me",
        ):
            return None
        if key == (
            "DELETE",
            "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/{user_id}",
        ):
            return None
        if key == (
            "DELETE",
            "/channels/{channel_id}/messages/{message_id}/reactions",
        ):
            return None
        if key == ("POST", "/channels/{channel_id}/typing"):
            return None

        raise AssertionError(f"unhandled Discord REST route: {method} {path}")

    async def handle_webhook(self, route: Route, **kwargs: Any) -> Any:
        self.rest_call_count += 1
        method = route.method.upper()
        path = route.path
        ids = _ids_from_route(route)
        raw_body = _json_body(
            payload=kwargs.get("payload"),
            multipart=kwargs.get("multipart"),
        )
        body = raw_body if isinstance(raw_body, dict) else {}
        filenames = _filenames(
            files=kwargs.get("files"), multipart=kwargs.get("multipart")
        )
        token = ids.get("webhook_token", "")
        self._consume_fail_next(method, path)
        key = (method, path)

        if key == ("POST", "/interactions/{webhook_id}/{webhook_token}/callback"):
            return self._interaction_callback(token, body)
        if key == ("GET", "/webhooks/{webhook_id}/{webhook_token}/messages/@original"):
            return self._original_message(token)
        if key == (
            "PATCH",
            "/webhooks/{webhook_id}/{webhook_token}/messages/@original",
        ):
            return self._edit_original(token, body, filenames)
        if key == (
            "DELETE",
            "/webhooks/{webhook_id}/{webhook_token}/messages/@original",
        ):
            self._delete_original(token)
            return None
        if key == ("POST", "/webhooks/{webhook_id}/{webhook_token}"):
            return self._followup_send(token, body, filenames)
        if key == (
            "GET",
            "/webhooks/{webhook_id}/{webhook_token}/messages/{message_id}",
        ):
            return self._get_followup(token, int(ids["message_id"]))
        if key == (
            "PATCH",
            "/webhooks/{webhook_id}/{webhook_token}/messages/{message_id}",
        ):
            return self._edit_followup(token, int(ids["message_id"]), body, filenames)
        if key == (
            "DELETE",
            "/webhooks/{webhook_id}/{webhook_token}/messages/{message_id}",
        ):
            self._delete_followup(int(ids["message_id"]))
            return None

        raise AssertionError(f"unhandled Discord webhook route: {method} {path}")

    def ensure_dm_channel(self, recipient_id: int) -> StoredChannel:
        """Create the DM channel for *recipient_id* and feed CHANNEL_CREATE if new."""
        existing = self.dms.get(int(recipient_id))
        created = existing is None
        channel = self._ensure_dm(int(recipient_id))
        if created and self.bot is not None:
            self.bot._connection.parse_channel_create(channel.payload(self))
        return channel

    def _ensure_dm(self, recipient_id: int) -> StoredChannel:
        existing = self.dms.get(recipient_id)
        if existing is not None:
            return self.channels[existing]
        channel = StoredChannel(
            id=self.ids.next(),
            guild_id=None,
            name="",
            type=1,
            recipient_id=recipient_id,
        )
        self.channels[channel.id] = channel
        self.dms[recipient_id] = channel.id
        return channel

    def _create_thread_from_message(
        self, channel_id: int, message_id: int, body: dict[str, Any]
    ) -> dict[str, Any]:
        parent = self.channels.get(channel_id)
        if parent is None:
            _not_found("Channel")
        thread = StoredChannel(
            id=self.ids.next(),
            guild_id=parent.guild_id,
            name=body.get("name") or "thread",
            type=11,
            parent_id=channel_id,
            owner_id=self.bot_user_id,
            auto_archive_duration=int(body.get("auto_archive_duration") or 1440),
            member_ids={self.bot_user_id},
        )
        self.channels[thread.id] = thread
        if parent.guild_id is not None:
            self.guilds[parent.guild_id].channel_ids.append(thread.id)
        self._feed_thread_create(thread)
        return thread.payload(self)

    def _create_thread(self, channel_id: int, body: dict[str, Any]) -> dict[str, Any]:
        parent = self.channels.get(channel_id)
        if parent is None:
            _not_found("Channel")
        thread = StoredChannel(
            id=self.ids.next(),
            guild_id=parent.guild_id,
            name=body.get("name") or "thread",
            type=int(body.get("type") or 11),
            parent_id=channel_id,
            owner_id=self.bot_user_id,
            auto_archive_duration=int(body.get("auto_archive_duration") or 1440),
            member_ids={self.bot_user_id},
        )
        self.channels[thread.id] = thread
        if parent.guild_id is not None:
            self.guilds[parent.guild_id].channel_ids.append(thread.id)
        self._feed_thread_create(thread)
        return thread.payload(self)

    def _patch_channel(self, channel_id: int, body: dict[str, Any]) -> dict[str, Any]:
        channel = self.channels.get(channel_id)
        if channel is None:
            _not_found("Channel")
        if "name" in body and body["name"] is not None:
            channel.name = str(body["name"])
        if "archived" in body:
            channel.archived = bool(body["archived"])
        if "locked" in body:
            channel.locked = bool(body["locked"])
        if (
            "auto_archive_duration" in body
            and body["auto_archive_duration"] is not None
        ):
            channel.auto_archive_duration = int(body["auto_archive_duration"])
        if channel.type in (10, 11, 12):
            self._feed_thread_update(channel)
        return channel.payload(self)

    def _delete_channel(self, channel_id: int, *, notify: bool = True) -> None:
        channel = self.channels.get(channel_id)
        if channel is None:
            _not_found("Channel")
        if notify:
            if channel.type in (10, 11, 12):
                self._feed_thread_delete(channel)
            else:
                self._feed_channel_delete(channel)
        if channel.guild_id is not None:
            guild = self.guilds.get(channel.guild_id)
            if guild is not None:
                guild.channel_ids = [
                    cid for cid in guild.channel_ids if cid != channel_id
                ]
        del self.channels[channel_id]

    def _upsert_commands(
        self, commands: list[Any], *, guild_id: int | None = None
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for command in commands:
            data = dict(command)
            data.setdefault("id", str(self.ids.next()))
            data.setdefault("application_id", str(self.application_id))
            data.setdefault("version", str(self.ids.next()))
            data.setdefault("default_member_permissions", None)
            data.setdefault("dm_permission", True)
            data.setdefault("nsfw", False)
            if guild_id is not None:
                data["guild_id"] = str(guild_id)
            out.append(data)
        if guild_id is None:
            self.application_commands = list(out)
        else:
            self.guild_commands[int(guild_id)] = list(out)
        return out

    def _ix(self, token: str) -> StoredInteraction:
        ix = self.interactions.get(token)
        if ix is None:
            _not_found("Interaction")
        return ix

    def _callback_response(
        self,
        ix: StoredInteraction,
        callback_type: int,
        message: dict[str, Any] | None,
    ) -> dict[str, Any]:
        interaction_obj: dict[str, Any] = {
            "id": str(ix.id),
            "type": ix.type,
            "response_message_loading": callback_type == _CALLBACK_DEFERRED_MESSAGE,
            "response_message_ephemeral": ix.ephemeral,
        }
        if message is not None:
            interaction_obj["response_message_id"] = str(message["id"])
        result: dict[str, Any] = {"interaction": interaction_obj}
        resource: dict[str, Any] = {"type": callback_type}
        if message is not None:
            resource["message"] = message
        result["resource"] = resource
        return result

    def _interaction_callback(self, token: str, body: dict[str, Any]) -> dict[str, Any]:
        ix = self._ix(token)
        callback_type = int(body.get("type") or 0)
        data = body.get("data") or {}
        ix.callback_type = callback_type
        ix.responded = True
        flags = int(data.get("flags") or 0)
        ephemeral = bool(flags & EPHEMERAL)
        if ephemeral:
            ix.ephemeral = True

        if callback_type == _CALLBACK_AUTOCOMPLETE:
            ix.choices = list(data.get("choices") or [])
            return self._callback_response(ix, callback_type, None)
        if callback_type == _CALLBACK_MODAL:
            ix.modal = data
            return self._callback_response(ix, callback_type, None)

        message: dict[str, Any] | None = None
        if callback_type == _CALLBACK_MESSAGE:
            message = self._store_message(
                ix.channel_id,
                data,
                ephemeral=ephemeral,
                recipient_id=ix.user_id if ephemeral else None,
            )
            ix.original_id = int(message["id"])
        elif callback_type == _CALLBACK_DEFERRED_MESSAGE:
            if ephemeral:
                ix.ephemeral = True
            message = self._store_message(
                ix.channel_id,
                {"content": "", "flags": flags},
                ephemeral=ephemeral,
                recipient_id=ix.user_id if ephemeral else None,
            )
            ix.original_id = int(message["id"])
        elif callback_type in (_CALLBACK_DEFERRED_UPDATE, _CALLBACK_UPDATE_MESSAGE):
            if ix.message_id is None:
                _not_found("Message")
            stored = self.messages.get(ix.message_id)
            if stored is None or stored.deleted:
                _not_found("Message")
            ix.original_id = stored.id
            if callback_type == _CALLBACK_UPDATE_MESSAGE:
                message = self._patch_message(stored, data)
            else:
                message = stored.payload
        else:
            raise AssertionError(
                f"unhandled interaction callback type: {callback_type}"
            )
        return self._callback_response(ix, callback_type, message)

    def _original_message(self, token: str) -> dict[str, Any]:
        ix = self._ix(token)
        if ix.original_id is None:
            _not_found("Message")
        stored = self.messages.get(ix.original_id)
        if stored is None or stored.deleted:
            _not_found("Message")
        return stored.payload

    def _edit_original(
        self, token: str, body: dict[str, Any], filenames: list[str]
    ) -> dict[str, Any]:
        ix = self._ix(token)
        if ix.original_id is None:
            _not_found("Message")
        stored = self.messages.get(ix.original_id)
        if stored is None or stored.deleted:
            _not_found("Message")
        return self._patch_message(stored, body, filenames)

    def _delete_original(self, token: str) -> None:
        ix = self._ix(token)
        if ix.original_id is None:
            return
        stored = self.messages.get(ix.original_id)
        if stored is None:
            return
        stored.deleted = True
        self._feed_message_delete(stored)

    def _followup_send(
        self, token: str, body: dict[str, Any], filenames: list[str]
    ) -> dict[str, Any]:
        ix = self._ix(token)
        flags = int(body.get("flags") or 0)
        ephemeral = bool(flags & EPHEMERAL) or ix.ephemeral
        message = self._store_message(
            ix.channel_id,
            body,
            ephemeral=ephemeral,
            recipient_id=ix.user_id if ephemeral else None,
            filenames=filenames,
        )
        ix.followup_ids.append(int(message["id"]))
        return message

    def _get_followup(self, token: str, message_id: int) -> dict[str, Any]:
        stored = self.messages.get(message_id)
        if stored is None or stored.deleted:
            _not_found("Message")
        return stored.payload

    def _edit_followup(
        self, token: str, message_id: int, body: dict[str, Any], filenames: list[str]
    ) -> dict[str, Any]:
        stored = self.messages.get(message_id)
        if stored is None or stored.deleted:
            _not_found("Message")
        return self._patch_message(stored, body, filenames)

    def _delete_followup(self, message_id: int) -> None:
        stored = self.messages.get(message_id)
        if stored is None:
            _not_found("Message")
        stored.deleted = True
        self._feed_message_delete(stored)
