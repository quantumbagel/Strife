"""Boot a real StrifeBot against FakeDiscord and a per-test Postgres database."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import re
import shutil
import string
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import asyncpg
import yaml
from discord.user import ClientUser
from discord.webhook.async_ import AsyncWebhookAdapter

from strife.bot import StrifeBot
from strife.engine.workers import shutdown_workers
from strife.persistence.pool import _init_connection
from strife.settings import Settings, get_settings
from tests.harness.fake_discord import FakeDiscord
from tests.harness.postgres import _admin_connect_url
from tests.harness.render import set_custom_id_decoder
from tests.harness.users import FakeUser

REPO_ROOT = Path(__file__).resolve().parents[2]
_SIGNING_KEY = "test-signing-key-not-a-secret"
_DUMMY_TOKEN = "test-token"

_TIMER_KEYS = (
    "turn_timeout_seconds",
    "turn_warning_seconds",
    "play_hang_seconds",
    "turn_timeout_max_strikes",
)

# Default AFK timers for the harness. Human-driven tests need headroom under
# parallel load; tests that wait for a timeout/warning/takeover/skip must set
# their own timers via the ``boot`` fixture instead of relying on these.
DEFAULT_TURN_TIMEOUT_SECONDS = 12
DEFAULT_TURN_WARNING_SECONDS = 4
DEFAULT_PLAY_HANG_SECONDS = 20

PluginSource = str | Path | Callable[[Path], Any]
BeforeBoot = Callable[..., Any]


@dataclass(frozen=True)
class GuildRef:
    """Ids for a guild the fake Discord (and bot cache) know about."""

    guild_id: int
    games_channel_id: int
    name: str


def _clear_strife_env(monkeypatch: Any) -> None:
    for key in list(os.environ):
        if key.startswith("STRIFE_") and not key.startswith("STRIFE_TEST_"):
            monkeypatch.delenv(key, raising=False)


def _deep_merge(base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in overlay.items():
        existing = out.get(key)
        if isinstance(existing, dict) and isinstance(value, Mapping):
            out[key] = _deep_merge(existing, value)
        else:
            out[key] = value
    return out


def _clamp_timers(mapping: dict[str, Any]) -> None:
    for key in _TIMER_KEYS:
        if key not in mapping or mapping[key] is None:
            continue
        mapping[key] = max(1, int(mapping[key]))


def configure_games(
    config_dir: Path,
    defaults: dict[str, Any] | None = None,
    games: dict[str, dict] | None = None,
) -> None:
    """Load the copied ``games.yaml``, deep-merge *defaults* and *games*, and write it back.

    Per-game tables are merged into existing keys (other games are preserved).
    Timer fields are integers with a minimum of 1.
    """
    path = Path(config_dir) / "games.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise AssertionError(f"{path} must be a mapping")
    data: dict[str, Any] = dict(raw)
    current_defaults = (
        data.get("defaults") if isinstance(data.get("defaults"), dict) else {}
    )
    merged_defaults = _deep_merge(current_defaults, defaults or {})
    _clamp_timers(merged_defaults)
    data["defaults"] = merged_defaults

    current_games = data.get("games") if isinstance(data.get("games"), dict) else {}
    merged_games: dict[str, Any] = dict(current_games)
    for key, patch in (games or {}).items():
        existing = (
            merged_games.get(key) if isinstance(merged_games.get(key), dict) else {}
        )
        entry = _deep_merge(existing, patch or {})
        _clamp_timers(entry)
        if isinstance(entry.get("settings_overrides"), dict):
            entry["settings_overrides"] = dict(entry["settings_overrides"])
        merged_games[key] = entry
    data["games"] = merged_games
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def write_fast_timeouts(
    config_dir: Path, *, turn_timeout_seconds: int = DEFAULT_TURN_TIMEOUT_SECONDS
) -> None:
    """Merge short timers into the copied ``games.yaml`` without dropping other games.

    Keeps every repo game enabled as configured (including ``test`` disabled),
    shortens timers, and forces tic-tac-toe ``first_move=creator`` for determinism.
    """
    timeout = max(1, int(turn_timeout_seconds))
    path = Path(config_dir) / "games.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    existing_games = raw.get("games") if isinstance(raw.get("games"), dict) else {}
    per_game: dict[str, dict] = {}
    for key, entry in existing_games.items():
        if isinstance(entry, dict) and "turn_timeout_seconds" in entry:
            per_game[key] = {"turn_timeout_seconds": timeout}
    ttt = dict(per_game.get("tictactoe") or {})
    overrides = dict(ttt.get("settings_overrides") or {})
    overrides["first_move"] = "creator"
    ttt["settings_overrides"] = overrides
    ttt["turn_timeout_seconds"] = timeout
    per_game["tictactoe"] = ttt
    configure_games(
        config_dir,
        defaults={
            "turn_timeout_seconds": timeout,
            "turn_warning_seconds": DEFAULT_TURN_WARNING_SECONDS,
            "play_hang_seconds": DEFAULT_PLAY_HANG_SECONDS,
        },
        games=per_game,
    )


def _guard_aiohttp(monkeypatch: Any) -> None:
    async def _blocked(self: aiohttp.ClientSession, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            f"unexpected aiohttp request {args[:2]!r}; Discord transport must stay faked"
        )

    monkeypatch.setattr(aiohttp.ClientSession, "_request", _blocked)


def _assert_plugin_deps_fake_installed(sync_plugin_deps: bool) -> None:
    """Refuse to pip-install plugin extras unless tests stubbed ``subprocess.run``."""
    if not sync_plugin_deps:
        return
    import subprocess as real_subprocess

    import strife.plugins.deps as deps_mod

    if getattr(deps_mod.subprocess, "run", None) is real_subprocess.run:
        raise AssertionError(
            "sync_plugin_deps=True requires tests to fake subprocess.run at "
            "strife.plugins.deps before boot (never talk to a real pip index)"
        )


def _clear_process_caches() -> None:
    """Drop process-global caches so one test cannot leak into the next."""
    get_settings.cache_clear()
    try:
        from strife.plugins import deps as deps_mod

        deps_mod._host_constraint_lines.cache_clear()
        deps_mod.host_protected_distributions.cache_clear()
    except Exception:  # noqa: BLE001
        pass
    set_custom_id_decoder(None)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _install_plugins(
    plugins: Mapping[str, PluginSource] | None, plugins_dir: Path
) -> None:
    if not plugins:
        return
    plugins_dir.mkdir(parents=True, exist_ok=True)
    for name, source in plugins.items():
        dest = plugins_dir / name
        if callable(source):
            result = await _maybe_await(source(dest))
            if isinstance(result, (str, Path)):
                src = Path(result)
                if src.resolve() != dest.resolve():
                    if dest.exists():
                        shutil.rmtree(dest)
                    shutil.copytree(src, dest)
            continue
        src = Path(source)
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(src, dest)


def _cpu_pool_busy() -> bool:
    """True when the shared ``run_cpu`` pool still has queued or running work."""
    from strife.engine import workers

    executor = workers._executor
    if executor is None:
        return False
    try:
        if executor._work_queue.qsize() > 0:
            return True
        threads = getattr(executor, "_threads", None) or ()
        n_threads = len(threads)
        if n_threads == 0:
            return False
        idle = getattr(executor, "_idle_semaphore", None)
        if idle is None:
            return False
        return int(idle._value) < n_threads
    except Exception:  # noqa: BLE001 — private ThreadPoolExecutor internals
        return False


def _owner_id_from_guild(fake: FakeDiscord, guild) -> int:
    for uid in guild.member_ids:
        user = fake.users.get(uid)
        if user is not None and user.name == "owner" and not user.bot:
            return uid
    for uid in guild.member_ids:
        user = fake.users.get(uid)
        if user is not None and not user.bot:
            return uid
    return fake.bot_user_id


class BotHarness:
    """One real StrifeBot plus the in-memory Discord it talks to."""

    def __init__(
        self,
        *,
        bot: StrifeBot,
        discord: FakeDiscord,
        db: asyncpg.Connection,
        database_url: str,
        config_dir: Path,
        plugins_dir: Path,
        guild_id: int,
        games_channel_id: int,
        users: dict[str, FakeUser],
        monkeypatch: Any,
        session: aiohttp.ClientSession,
        signing_key: str,
        tick_seconds: float,
        sync_on_start: bool,
        sync_plugin_deps: bool,
        settings_overrides: Mapping[str, Any] | None = None,
    ) -> None:
        self.bot = bot
        self.discord = discord
        self.db = db
        self.database_url = database_url
        self.config_dir = config_dir
        self.plugins_dir = plugins_dir
        self.guild_id = guild_id
        self.games_channel_id = games_channel_id
        self.users = users
        self._monkeypatch = monkeypatch
        self._session = session
        self._signing_key = signing_key
        self._tick_seconds = tick_seconds
        self._sync_on_start = bool(sync_on_start)
        self._sync_plugin_deps = bool(sync_plugin_deps)
        self._settings_overrides = dict(settings_overrides or {})

    @property
    def alice(self) -> FakeUser:
        return self.users["alice"]

    @property
    def bob(self) -> FakeUser:
        return self.users["bob"]

    @property
    def carol(self) -> FakeUser:
        return self.users["carol"]

    @property
    def dave(self) -> FakeUser:
        return self.users["dave"]

    @property
    def eve(self) -> FakeUser:
        return self.users["eve"]

    @property
    def owner(self) -> FakeUser:
        return self.users["owner"]

    @classmethod
    async def start(
        cls,
        *,
        database_url: str,
        tmp_path: Path,
        monkeypatch: Any,
        discord: FakeDiscord | None = None,
        fast_timeouts: bool = True,
        defaults: dict[str, Any] | None = None,
        games: dict[str, dict] | None = None,
        plugins: Mapping[str, PluginSource] | None = None,
        before_boot: BeforeBoot | None = None,
        owner_ids: Sequence[int] | None = None,
        extra_guilds: Iterable[Mapping[str, Any]] | None = None,
        signing_key: str | None = None,
        tick_seconds: float = 0.25,
        sync_on_start: bool = False,
        sync_plugin_deps: bool = False,
        settings_overrides: Mapping[str, Any] | None = None,
    ) -> BotHarness:
        """*settings_overrides* replaces ``Settings`` fields (also on restart)."""
        _clear_strife_env(monkeypatch)
        _guard_aiohttp(monkeypatch)
        _clear_process_caches()
        _assert_plugin_deps_fake_installed(sync_plugin_deps)
        cls._patch_lifecycle_clock(monkeypatch, tick_seconds)
        cls._patch_resume_retry(monkeypatch)

        config_dir = tmp_path / "config"
        plugins_dir = tmp_path / "plugins"
        if not config_dir.exists():
            shutil.copytree(REPO_ROOT / "config", config_dir)
        plugins_dir.mkdir(parents=True, exist_ok=True)
        await _install_plugins(plugins, plugins_dir)
        if fast_timeouts:
            write_fast_timeouts(config_dir)
        if defaults or games:
            configure_games(config_dir, defaults=defaults, games=games)
        if before_boot is not None:
            await _maybe_await(before_boot(database_url, config_dir, plugins_dir))

        fake = discord or FakeDiscord()
        guild = next(iter(fake.guilds.values()), None)
        if guild is None:
            owner = fake.add_user(fake.ids.next(), "owner")
            guild = fake.add_guild("Test Guild", owner_id=owner.id)
            games_channel = fake.add_text_channel(guild.id, "games")
            names = ("alice", "bob", "carol", "dave", "eve")
            for name in names:
                user = fake.add_user(fake.ids.next(), name)
                fake.add_member(guild.id, user.id)
            games_channel_id = games_channel.id
        else:
            games_channel_id = next(
                ch.id
                for ch in fake.channels.values()
                if ch.guild_id == guild.id and ch.type == 0
            )

        if extra_guilds:
            for spec in extra_guilds:
                cls._add_guild_to_fake(
                    fake,
                    name=str(spec.get("name") or "Extra Guild"),
                    users=spec.get("users") or (),
                    owner_id=_owner_id_from_guild(fake, guild),
                )

        resolved_owner_ids: tuple[int, ...]
        if owner_ids is not None:
            resolved_owner_ids = tuple(int(i) for i in owner_ids)
        else:
            resolved_owner_ids = (_owner_id_from_guild(fake, guild),)

        resolved_signing_key = signing_key if signing_key is not None else _SIGNING_KEY
        settings = Settings(
            _env_file=None,
            discord_token=_DUMMY_TOKEN,
            database_url=database_url,
            owner_ids=resolved_owner_ids,
            log_level="WARNING",
            config_dir=config_dir,
            migrations_dir=REPO_ROOT / "migrations",
            changelog_dir=REPO_ROOT / "changelog",
            plugins_dir=plugins_dir,
            sync_on_start=bool(sync_on_start),
            sync_plugin_deps=bool(sync_plugin_deps),
            signing_key=resolved_signing_key,
            database_min_size=1,
            database_max_size=5,
            cpu_pool_size=1,
        )
        if settings_overrides:
            settings = settings.model_copy(update=dict(settings_overrides))
        bot = await cls._boot_bot(settings, fake, monkeypatch)
        db = await asyncpg.connect(database_url)
        await _init_connection(db)

        users = {
            fake.users[uid].name: FakeUser(
                harness=None,  # type: ignore[arg-type]  # filled below
                user_id=uid,
                name=fake.users[uid].name,
                guild_id=guild.id,
            )
            for uid in guild.member_ids
            if not fake.users[uid].bot
        }
        await asyncio.wait_for(bot.wait_until_live_resumed(), timeout=15)
        harness = cls(
            bot=bot,
            discord=fake,
            db=db,
            database_url=database_url,
            config_dir=config_dir,
            plugins_dir=plugins_dir,
            guild_id=guild.id,
            games_channel_id=games_channel_id,
            users=users,
            monkeypatch=monkeypatch,
            session=bot.http._HTTPClient__session,  # type: ignore[attr-defined]
            signing_key=resolved_signing_key,
            tick_seconds=float(tick_seconds),
            sync_on_start=bool(sync_on_start),
            sync_plugin_deps=bool(sync_plugin_deps),
            settings_overrides=settings_overrides,
        )
        for user in users.values():
            user.harness = harness
        await harness.settle()
        return harness

    @staticmethod
    def _patch_lifecycle_clock(monkeypatch: Any, tick_seconds: float) -> None:
        import strife.lifecycle.service as lifecycle_mod

        tick = float(tick_seconds)
        monkeypatch.setattr(lifecycle_mod, "_TICK_SECONDS", tick)
        monkeypatch.setattr(lifecycle_mod, "_MIN_WARNING_SECONDS", 2.0 * tick)

    @staticmethod
    def _patch_resume_retry(monkeypatch: Any) -> None:
        import strife.session.resume as resume_mod

        monkeypatch.setattr(resume_mod, "_RETRY_INITIAL_SECONDS", 0.02)
        monkeypatch.setattr(resume_mod, "_RETRY_MAX_SECONDS", 0.05)
        monkeypatch.setattr(resume_mod, "_BOOT_PASS_BUDGET_SECONDS", 6.0)
        monkeypatch.setattr(resume_mod, "_BACKGROUND_RETRY_INITIAL_SECONDS", 0.1)
        monkeypatch.setattr(resume_mod, "_BACKGROUND_RETRY_MAX_SECONDS", 0.4)

    @classmethod
    def _bind_custom_id_decoder(cls, bot: StrifeBot) -> None:
        encoder = getattr(getattr(bot, "router", None), "encoder", None)
        decode = getattr(encoder, "decode", None)
        set_custom_id_decoder(decode if callable(decode) else None)

    @classmethod
    async def _boot_bot(
        cls,
        settings: Settings,
        fake: FakeDiscord,
        monkeypatch: Any,
        *,
        primary: bool = True,
    ) -> StrifeBot:
        bot = StrifeBot(settings)
        fake.attach_bot(bot, primary=primary)
        bot._connection.application_id = fake.application_id
        bot._connection.user = ClientUser(
            state=bot._connection, data=fake.bot_user_payload()
        )

        async def _webhook_request(
            self: AsyncWebhookAdapter, route, session, **kwargs: Any
        ) -> Any:
            return await fake.handle_webhook(route, **kwargs)

        monkeypatch.setattr(AsyncWebhookAdapter, "request", _webhook_request)

        await bot._async_setup_hook()
        bot.http._HTTPClient__session = aiohttp.ClientSession()  # type: ignore[attr-defined]
        try:
            await bot.setup_hook()
        except BaseException:
            # A bot that never finished booting must not keep the instance lock.
            lock = getattr(bot, "instance_lock", None)
            if lock is not None:
                lock.abort()
            if not primary:
                await bot.close()
            raise

        for guild_id in fake.guilds:
            bot._connection.parse_guild_create(fake.guild_create_payload(guild_id))
        bot._ready.set()
        await asyncio.wait_for(bot.wait_until_live_resumed(), timeout=15)
        if primary:
            cls._bind_custom_id_decoder(bot)
        return bot

    async def boot_second_bot(self, **settings_overrides: Any) -> StrifeBot:
        """Boot another bot on this database and Discord while ``self.bot`` runs.

        *settings_overrides* replaces ``Settings`` fields of the first bot's.
        The new bot answers REST calls but gets no gateway events until
        ``adopt`` makes it the harness's bot. If ``setup_hook`` raises (the
        single-instance guard refusing it), the half-started bot is closed and
        the error propagates; closing it also stops the process-wide CPU pool,
        which the first bot restarts on demand.
        """
        settings = self.bot.settings.model_copy(update=settings_overrides)
        return await self._boot_bot(
            settings, self.discord, self._monkeypatch, primary=False
        )

    async def adopt(self, bot: StrifeBot) -> None:
        """Make *bot* (from ``boot_second_bot``) the bot this harness drives.

        The previous bot must already be closed.
        """
        self.discord.bot = bot
        self.bot = bot
        self._session = bot.http._HTTPClient__session  # type: ignore[attr-defined]
        self._bind_custom_id_decoder(bot)
        await self.settle()

    async def restart(
        self,
        *,
        before_boot: BeforeBoot | None = None,
        signing_key: str | None = None,
        sync_on_start: bool | None = None,
        sync_plugin_deps: bool | None = None,
    ) -> None:
        """Shut down the bot (pausing live matches) and boot a new one on the same DB.

        *before_boot* is ``async (database_url, config_dir, plugins_dir)`` and runs after
        the old bot is closed so tests can edit config or plugin files (e.g. change a
        build fingerprint) before the next ``setup_hook``.
        *signing_key* replaces the bot's custom-id HMAC key (simulates a new deploy).
        *sync_on_start* / *sync_plugin_deps* override the flags used on the next boot.
        """
        owner_ids = self.bot.settings.owner_ids
        await self.bot.close()
        try:
            await self._session.close()
        except Exception:  # noqa: BLE001
            pass
        if before_boot is not None:
            await _maybe_await(
                before_boot(self.database_url, self.config_dir, self.plugins_dir)
            )
        if signing_key is not None:
            self._signing_key = signing_key
        if sync_on_start is not None:
            self._sync_on_start = bool(sync_on_start)
        if sync_plugin_deps is not None:
            self._sync_plugin_deps = bool(sync_plugin_deps)
        _assert_plugin_deps_fake_installed(self._sync_plugin_deps)
        settings = Settings(
            _env_file=None,
            discord_token=_DUMMY_TOKEN,
            database_url=self.database_url,
            owner_ids=owner_ids,
            log_level="WARNING",
            config_dir=self.config_dir,
            migrations_dir=REPO_ROOT / "migrations",
            changelog_dir=REPO_ROOT / "changelog",
            plugins_dir=self.plugins_dir,
            sync_on_start=self._sync_on_start,
            sync_plugin_deps=self._sync_plugin_deps,
            signing_key=self._signing_key,
            database_min_size=1,
            database_max_size=5,
            cpu_pool_size=1,
        )
        if self._settings_overrides:
            settings = settings.model_copy(update=self._settings_overrides)
        bot = await self._boot_bot(settings, self.discord, self._monkeypatch)
        self.bot = bot
        self._session = bot.http._HTTPClient__session  # type: ignore[attr-defined]
        await self.settle()

    async def close(self) -> None:
        try:
            if not self.bot.is_closed():
                await self.bot.close()
        finally:
            try:
                await self._session.close()
            except Exception:  # noqa: BLE001
                pass
            await self.db.close()
            _clear_process_caches()
            shutdown_workers(wait=False)

    async def settle(self, *, quiet_iters: int = 4, interval: float = 0.015) -> None:
        """Wait until REST is quiet and the bot CPU pool has no in-flight work."""
        last = self.discord.rest_call_count
        stable = 0
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            if _cpu_pool_busy():
                stable = 0
                last = self.discord.rest_call_count
                continue
            count = self.discord.rest_call_count
            if count == last:
                stable += 1
                if stable >= quiet_iters:
                    return
            else:
                stable = 0
                last = count
        raise AssertionError(
            f"bot did not become quiescent (REST calls still arriving, last={last})"
        )

    async def wait_for(
        self,
        predicate: Callable[[], Any],
        timeout: float = 12.0,
        *,
        message: str | None = None,
    ) -> None:
        """Poll *predicate* until it is truthy or *timeout* elapses."""
        deadline = time.monotonic() + timeout
        last_exc: BaseException | None = None
        while time.monotonic() < deadline:
            try:
                result = predicate()
                if inspect.isawaitable(result):
                    result = await result
                if result:
                    return
            except Exception as exc:  # noqa: BLE001 — keep polling
                last_exc = exc
            await asyncio.sleep(0.01)
        detail = message or "wait_for predicate never became true"
        if last_exc is not None:
            detail = f"{detail} (last error: {last_exc})"
        raise AssertionError(detail)

    def t(self, key: str, **fmt: object) -> str:
        """User-facing string for ``key`` from the running bot's text.toml.

        Assert against this instead of copying wording into tests. Unlike the
        bot's lookup, a missing key fails the test.
        """
        section, _, name = key.partition(".")
        try:
            raw = self.bot.config.text._data[section][name]
        except KeyError:
            raise AssertionError(f"text.toml has no key {key!r}") from None
        return raw.format(**fmt) if fmt else raw

    def t_pattern(self, key: str, **fmt: object) -> re.Pattern[str]:
        """Regex for ``key`` where placeholders not given in ``fmt`` match anything."""
        raw = self.t(key)
        parts: list[str] = []
        for literal, field, _spec, _conv in string.Formatter().parse(raw):
            parts.append(re.escape(literal))
            if field is None:
                continue
            if field in fmt:
                parts.append(re.escape(str(fmt[field])))
            else:
                parts.append(".*?")
        return re.compile("".join(parts), re.DOTALL)

    def shows(self, blob: str, key: str, **fmt: object) -> bool:
        """True when ``blob`` contains the ``key`` string (unknown placeholders are wildcards)."""
        return self.t_pattern(key, **fmt).search(blob) is not None

    def thread_for(
        self, parent_id: int | None = None, *, name_contains: str | None = None
    ):
        return self.discord.thread_for(
            parent_id or self.games_channel_id, name_contains=name_contains
        )

    def thread_messages(self, thread_id: int) -> list[dict[str, Any]]:
        """Public (non-ephemeral) messages currently in *thread_id*."""
        return self.discord.messages_in(int(thread_id))

    async def match_row(
        self, *, thread_id: int | None = None, match_id: int | None = None
    ):
        """Return the ``matches`` row for a game thread or primary key."""
        if match_id is not None:
            return await self.db.fetchrow(
                "SELECT * FROM matches WHERE id = $1", match_id
            )
        if thread_id is None:
            raise AssertionError("match_row requires thread_id= or match_id=")
        return await self.db.fetchrow(
            "SELECT * FROM matches WHERE thread_id = $1", int(thread_id)
        )

    async def moves(self, match_id: int):
        """Moves for *match_id*, ordered by ``turn_index``."""
        return await self.db.fetch(
            "SELECT * FROM moves WHERE match_id = $1 ORDER BY turn_index",
            int(match_id),
        )

    async def player_seats(self, match_id: int) -> dict[int, int]:
        """Map ``user_id`` to ``seat_index`` for seated humans in *match_id*."""
        rows = await self.db.fetch(
            "SELECT user_id, seat_index FROM match_players "
            "WHERE match_id = $1 AND user_id IS NOT NULL",
            int(match_id),
        )
        return {int(row["user_id"]): int(row["seat_index"]) for row in rows}

    async def player_results(self, match_id: int) -> dict[int, str]:
        """Map seated human ``user_id`` to match result string."""
        rows = await self.db.fetch(
            "SELECT user_id, result FROM match_players "
            "WHERE match_id = $1 AND user_id IS NOT NULL",
            int(match_id),
        )
        return {int(row["user_id"]): str(row["result"]) for row in rows}

    async def wait_status(
        self,
        match: Any,
        *statuses: str,
        timeout: float = 15.0,
    ) -> Any:
        """Poll until the match row's ``status`` is one of *statuses*."""
        if hasattr(match, "keys") and "id" in match:
            match_id = int(match["id"])
        else:
            match_id = int(match)
        wanted = statuses or ("completed",)

        async def _done() -> bool:
            row = await self.match_row(match_id=match_id)
            return row is not None and row["status"] in wanted

        await self.wait_for(
            _done,
            timeout=timeout,
            message=f"match {match_id} never reached {wanted}",
        )
        return await self.match_row(match_id=match_id)

    def signed_custom_id(
        self,
        prefix: str,
        resource_id: int,
        source: str,
        payload: dict[str, Any] | None = None,
    ) -> str:
        """Encode a custom_id with the running bot's HMAC signing key."""
        encoder = getattr(getattr(self.bot, "router", None), "encoder", None)
        encode = getattr(encoder, "encode", None)
        if not callable(encode):
            raise AssertionError("bot has no custom-id encoder")
        return encode(prefix, int(resource_id), source, payload or {})

    async def terminate_bot_backends(self) -> int:
        """Kill other backends connected to this test database (simulates a drop)."""
        rows = await self.db.fetch(
            """
            SELECT pg_terminate_backend(pid) AS killed
            FROM pg_stat_activity
            WHERE datname = current_database() AND pid <> pg_backend_pid()
            """
        )
        return sum(1 for row in rows if row["killed"])

    @contextlib.asynccontextmanager
    async def database_down(self) -> AsyncIterator[int]:
        """Take the test database away from the bot until the block exits.

        New connections are refused first, then every other backend is killed,
        so a pooled connection is either dead or cannot be replaced. Unlike
        ``terminate_bot_backends`` alone, the outcome does not depend on
        whether the pool has noticed the closed sockets yet. Yields the number
        of backends killed.
        """
        # Postgres will not disallow connections to the database you are on.
        name = await self.db.fetchval("SELECT quote_ident(current_database())")
        admin = await asyncpg.connect(_admin_connect_url(self.database_url))
        try:
            await admin.execute(f"ALTER DATABASE {name} ALLOW_CONNECTIONS false")
            try:
                yield await self.terminate_bot_backends()
            finally:
                await admin.execute(f"ALTER DATABASE {name} ALLOW_CONNECTIONS true")
        finally:
            await admin.close()

    def game_name(self, key: str) -> str:
        """Display name for *key* from the running registry."""
        registry = self.bot.game_registry
        if registry is None:
            raise AssertionError("bot has no game registry")
        return str(registry.metadata(key).name)

    def enabled_games(self) -> list[Any]:
        """Registry metadata for games enabled in the running config."""
        registry = self.bot.game_registry
        if registry is None:
            raise AssertionError("bot has no game registry")
        return [
            meta
            for meta in registry.all()
            if self.bot.config.games.for_game(meta.key).enabled
        ]

    def add_text_channel(self, name: str):
        """Create a guild text channel and feed CHANNEL_CREATE to the bot."""
        channel = self.discord.add_text_channel(self.guild_id, name)
        if self.bot is not None:
            self.bot._connection.parse_channel_create(channel.payload(self.discord))
        return channel

    def ensure_dm_channel(self, user: FakeUser | int) -> int:
        """Ensure a DM channel exists for *user* (feeds CHANNEL_CREATE if new)."""
        user_id = int(user.id if isinstance(user, FakeUser) else user)
        return self.discord.ensure_dm_channel(user_id).id

    async def wait_live_rematch(
        self,
        *,
        exclude_ids: set[int] | None = None,
        timeout: float = 15.0,
    ):
        """Wait until a rematch offer with an enabled vote control is posted."""
        from tests.harness.render import find_live_rematch

        def _found() -> bool:
            try:
                find_live_rematch(self, exclude_ids=exclude_ids)
            except AssertionError:
                return False
            return True

        await self.wait_for(
            _found, timeout=timeout, message="live rematch never posted"
        )
        return find_live_rematch(self, exclude_ids=exclude_ids)

    async def add_guild(self, name: str, users: Iterable[Any] = ()) -> GuildRef:
        """Create another guild, add members, and feed ``GUILD_CREATE`` to the bot.

        *users* may mix ``FakeUser`` actors and stored user ids/names. Existing users
        can belong to several guilds. Returns guild and ``#games`` channel ids.
        """
        ref = self._add_guild_to_fake(
            self.discord,
            name=name,
            users=users,
            owner_id=self.owner.id,
        )
        for spec in users:
            actor = self._ensure_actor(spec, guild_id=ref.guild_id)
            if actor.name not in self.users:
                self.users[actor.name] = actor
        if self.bot is not None:
            self.bot._connection.parse_guild_create(
                self.discord.guild_create_payload(ref.guild_id)
            )
            await self.settle()
        return ref

    def set_shard_count(self, count: int) -> None:
        """Act as if discord.py launched ``count`` shards (``launch_shards`` sets both)."""
        self.bot.shard_count = count
        self.bot._connection.shard_count = count

    def shard_of(self, guild_id: int | None = None) -> int:
        """Shard that serves ``guild_id`` (default: the test guild)."""
        count = self.bot.shard_count or 1
        return (int(guild_id or self.guild_id) >> 22) % count

    async def gateway_disconnect(self, shard_id: int | None = None) -> None:
        """Drop a shard's gateway the way ``discord.shard.Shard`` reports it.

        discord.py dispatches this pair again for every failed reconnect
        attempt; call it again to mimic one.
        """
        shard = self.shard_of() if shard_id is None else shard_id
        self.bot.dispatch("disconnect")
        self.bot.dispatch("shard_disconnect", shard)
        await self.settle()

    async def gateway_resume(self, shard_id: int | None = None) -> None:
        """Feed RESUMED; the gateway tags its payload with the shard id."""
        shard = self.shard_of() if shard_id is None else shard_id
        self.bot._connection.parse_resumed({"__shard_id__": shard})
        await self.settle()

    async def gateway_reconnect(self, shard_id: int | None = None) -> None:
        """New gateway session: READY with unavailable guild stubs, then GUILD_CREATE.

        Returns once discord.py dispatches ``shard_ready`` (after its
        ``guild_ready_timeout``, 2s by default).
        """
        shard = self.shard_of() if shard_id is None else shard_id
        count = self.bot.shard_count or 1
        guild_ids = [gid for gid in self.discord.guilds if (gid >> 22) % count == shard]
        ready = asyncio.ensure_future(
            self.bot.wait_for("shard_ready", check=lambda s: s == shard, timeout=15)
        )
        self.bot._connection.parse_ready(
            {
                "v": 10,
                "user": self.discord.bot_user_payload(),
                "guilds": [{"id": str(gid), "unavailable": True} for gid in guild_ids],
                "session_id": f"harness-session-{shard}",
                "resume_gateway_url": "wss://gateway.invalid",
                "shard": [shard, count],
                "application": {"id": str(self.discord.application_id), "flags": 0},
            }  # type: ignore[arg-type]
        )
        for gid in guild_ids:
            self.bot._connection.parse_guild_create(
                self.discord.guild_create_payload(gid)
            )
        await ready
        await self.settle()

    def _ensure_actor(self, spec: Any, *, guild_id: int) -> FakeUser:
        if isinstance(spec, FakeUser):
            return spec
        if isinstance(spec, int):
            stored = self.discord.users[spec]
            existing = self.users.get(stored.name)
            if existing is not None:
                return existing
            actor = FakeUser(
                harness=self, user_id=stored.id, name=stored.name, guild_id=guild_id
            )
            return actor
        name = str(spec)
        if name in self.users:
            return self.users[name]
        for user in self.discord.users.values():
            if user.name == name and not user.bot:
                actor = FakeUser(
                    harness=self, user_id=user.id, name=user.name, guild_id=guild_id
                )
                return actor
        raise AssertionError(f"unknown user {spec!r}")

    @staticmethod
    def _add_guild_to_fake(
        fake: FakeDiscord,
        *,
        name: str,
        users: Iterable[Any],
        owner_id: int,
    ) -> GuildRef:
        guild = fake.add_guild(name, owner_id=owner_id)
        games = fake.add_text_channel(guild.id, "games")
        for spec in users:
            if isinstance(spec, FakeUser):
                uid = spec.id
            elif isinstance(spec, int):
                uid = spec
            else:
                uname = str(spec)
                match = next(
                    (u for u in fake.users.values() if u.name == uname and not u.bot),
                    None,
                )
                if match is None:
                    match = fake.add_user(fake.ids.next(), uname)
                uid = match.id
            if uid not in fake.users:
                raise AssertionError(f"unknown user id {uid}")
            fake.add_member(guild.id, uid)
        return GuildRef(guild_id=guild.id, games_channel_id=games.id, name=name)
