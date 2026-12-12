from __future__ import annotations

import asyncio
import hashlib

import discord
from discord import app_commands
from discord.ext import commands

from strife import __platform_version__, __version__
from strife.changelog import ChangelogCatalog
from strife.commands.about import AboutService
from strife.commands.admin import AdminCommands
from strife.commands.autocomplete import submitted_notice
from strife.commands.catalog import CatalogService
from strife.commands.play import register_play
from strife.commands.server_settings import ServerSettingsService
from strife.commands.strife_group import register_strife_group
from strife.config import load_app_config
from strife.config.errors import ConfigError
from strife.engine.registry import GameRegistry
from strife.engine.workers import shutdown_workers, start_workers
from strife.lifecycle.service import LifecycleService
from strife.logging import configure_logging, get_logger
from strife.matchmaking.registries import SessionRegistries
from strife.matchmaking.service import LobbyService, SessionFinalizer
from strife.persistence.instance_lock import InstanceLock
from strife.persistence.migrator import Migrator
from strife.persistence.pool import Pool, create_pool
from strife.persistence.repositories import (
    GuildRepository,
    MatchRepository,
    MoveRepository,
    UserRepository,
)
from strife.plugins.manager import PluginManager
from strife.presentation.compiler import Compiler
from strife.presentation.emoji import EmojiResolver
from strife.presentation.mentions import install_discord_mentions
from strife.presentation.user_error import UserErrorPresenter
from strife.presentation.user_success import UserSuccessPresenter
from strife.replay.profile import ProfileService
from strife.replay.service import ReplayService
from strife.routing.cache import InMemoryPayloadCache
from strife.routing.custom_id import CustomIdEncoder
from strife.routing.router import InteractionRouter
from strife.session.errors import SessionError
from strife.session.resume import LiveMatchResumer, resume_live_matches
from strife.settings import Settings

log = get_logger("bot")

# docker compose stop_grace_period is 30s; leave room for pool/gateway close.
_SHUTDOWN_GAMES_TIMEOUT_SECONDS = 15.0
_SHUTDOWN_OFFERS_TIMEOUT_SECONDS = 5.0
_SHUTDOWN_TASKS_TIMEOUT_SECONDS = 5.0
_SHUTDOWN_WORKERS_TIMEOUT_SECONDS = 5.0
_SHUTDOWN_POOL_TIMEOUT_SECONDS = 5.0


class StrifeCommandTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Autocomplete notices ("There are no open lobbies…") are selectable in
        # Discord; answer with the notice instead of running the command.
        notice = submitted_notice(interaction)
        if notice is None:
            return True
        await interaction.response.send_message(notice, ephemeral=True)
        return False


class StrifeBot(commands.AutoShardedBot):
    def __init__(self, settings: Settings):
        # Channel/thread and member removals, message deletes, and owner
        # commands (including DMs). Interactions need no additional intents.
        intents = discord.Intents(
            guilds=True, members=True, messages=True, message_content=True
        )
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            chunk_guilds_at_startup=False,
            member_cache_flags=discord.MemberCacheFlags.none(),
            max_messages=None,
            tree_cls=StrifeCommandTree,
        )
        self.settings = settings
        self.pool: Pool | None = None
        self.game_registry: GameRegistry | None = None
        self.plugin_manager: PluginManager | None = None
        self.sessions: SessionRegistries | None = None
        self.router: InteractionRouter | None = None
        self.emoji: EmojiResolver | None = None
        self.config = None
        self.lifecycle: LifecycleService | None = None
        self.lobby: LobbyService | None = None
        self.finalizer: SessionFinalizer | None = None
        self.changelogs: ChangelogCatalog | None = None
        self.about: AboutService | None = None
        self._background_tasks: list[asyncio.Task] = []
        self._strife_close_task: asyncio.Task | None = None
        self._live_resume_done = asyncio.Event()
        self.live_resumer: LiveMatchResumer | None = None
        self.matches: MatchRepository | None = None
        self.moves: MoveRepository | None = None

    async def setup_hook(self) -> None:
        install_discord_mentions()
        configure_logging(self.settings.log_level)
        self.config = load_app_config(self.settings.config_dir)
        start_workers(max_workers=self.settings.cpu_pool_size)
        self.pool = await create_pool(
            self.settings.database_url,
            min_size=self.settings.database_min_size,
            max_size=self.settings.database_max_size,
            command_timeout=self.settings.database_command_timeout,
            acquire_timeout=self.settings.database_acquire_timeout,
            pgbouncer=self.settings.database_pgbouncer,
        )
        # One process per database. The lock comes before migrations, so a
        # process that is refused, or still waiting for its predecessor to stop,
        # never changes the schema under a process that is serving. Nothing is
        # served until setup_hook returns, so it also comes before any resume,
        # lobby or command sync.
        self.instance_lock: InstanceLock | None = None
        if self.settings.single_instance:

            def _instance_lock_lost(reason: str) -> None:
                # Another process now owns this database's live matches. Pausing
                # ours would write to rows it is serving, so cut every database
                # write first; close() then skips its usual cleanup.
                if self.pool is not None:
                    self.pool.terminate()
                if self.finalizer is not None:
                    self.finalizer.abort()
                # A session that is "pausing" ignores input and, when its task is
                # cancelled, returns instead of finalizing the match.
                if self.sessions is not None:
                    for session in self.sessions.active_games.values():
                        session._pausing = True
                self._instance_fence_task = asyncio.create_task(self.close())

            self.instance_lock = InstanceLock(self.pool, on_lost=_instance_lock_lost)
            await self.instance_lock.acquire(self.settings.single_instance_wait)
        else:
            log.warning(
                "Single-instance guard is off (STRIFE_SINGLE_INSTANCE=false); "
                "a second process on this database would corrupt live matches"
            )

        migrator = Migrator(self.pool, self.settings.migrations_dir)
        applied = await migrator.run()
        if applied:
            log.info("Applied migrations: %s", ", ".join(applied))

        log.info("Strife %s (platform %s)", __version__, __platform_version__)
        self.plugin_manager = PluginManager.from_paths(
            config_dir=self.settings.config_dir,
            plugins_dir=self.settings.plugins_dir,
        )
        self.game_registry = GameRegistry()
        if self.settings.sync_plugin_deps:
            try:
                installed = await asyncio.to_thread(
                    self.plugin_manager.ensure_dependencies
                )
                if installed:
                    log.info("Installed plugin extras: %s", ", ".join(installed))
            except ConfigError:
                raise
            except Exception:
                log.exception("Failed to sync plugin extras")
        self.plugin_manager.load(self.game_registry)
        self.changelogs = ChangelogCatalog()
        self.changelogs.load_host(self.settings.changelog_dir)
        self.changelogs.load_plugins(self.plugin_manager.active_records())

        self.emoji = EmojiResolver(self.config.emoji)
        await self.emoji.sync(self)

        cache = InMemoryPayloadCache()
        raw_key = self.settings.signing_key or self.settings.discord_token
        signing_key = hashlib.sha256(raw_key.encode()).digest()
        encoder = CustomIdEncoder(cache, signing_key=signing_key)
        compiler = Compiler(self.emoji, encoder)
        self.sessions = SessionRegistries()
        user_errors = UserErrorPresenter(
            compiler, self.emoji, self.config.text, self.sessions
        )
        user_success = UserSuccessPresenter(compiler, self.emoji, self.config.text)

        @self.tree.error
        async def on_app_command_error(
            interaction: discord.Interaction, error: app_commands.AppCommandError
        ) -> None:
            original = (
                error.original
                if isinstance(error, app_commands.CommandInvokeError)
                else error
            )
            if isinstance(error, app_commands.CheckFailure):
                if not interaction.response.is_done():
                    code = (
                        "errors.guild_only"
                        if isinstance(error, app_commands.NoPrivateMessage)
                        else "common.forbidden"
                    )
                    try:
                        await user_errors.send(interaction, code)
                    except discord.HTTPException:
                        pass
                    except Exception:
                        log.exception(
                            "Failed to send application command error feedback"
                        )
                return
            if isinstance(original, discord.InteractionResponded):
                return
            already_visible = (
                interaction.response.is_done()
                and interaction.response.type
                not in (
                    discord.InteractionResponseType.deferred_channel_message,
                    discord.InteractionResponseType.deferred_message_update,
                )
            )
            log.exception("Application command error", exc_info=original)
            if already_visible:
                return
            try:
                await user_errors.send(interaction, "common.error")
            except discord.HTTPException:
                pass
            except Exception:
                log.exception("Failed to send application command error feedback")

        self.matches = MatchRepository(self.pool)
        self.moves = MoveRepository(self.pool)
        users = UserRepository(self.pool)
        guilds = GuildRepository(self.pool)
        finalizer = SessionFinalizer(
            registries=self.sessions,
            matches=self.matches,
            users=users,
            guilds=guilds,
            may_write=self._holds_database,
        )
        self.finalizer = finalizer

        self.lobby = LobbyService(
            self,
            self.sessions,
            self.game_registry,
            compiler,
            self.config,
            self.emoji,
            finalizer,
            user_errors=user_errors,
            user_success=user_success,
        )
        self.lifecycle = LifecycleService(
            self,
            self.sessions,
            self.game_registry,
            self.lobby,
            self.config.text,
            self.config,
            self.emoji,
        )
        self.lobby.lifecycle = self.lifecycle
        finalizer.lifecycle = self.lifecycle

        self.replay = ReplayService(
            self.matches,
            self.moves,
            self.game_registry,
            compiler,
            self.config.text,
            user_errors,
        )
        self.profile = ProfileService(
            users,
            self.matches,
            compiler,
            self.config.text,
            self.game_registry,
            self.replay,
        )
        self.catalog = CatalogService(
            self.game_registry,
            self.config,
            compiler,
            self.emoji,
            self.config.text,
            self.changelogs,
        )
        self.about = AboutService(
            compiler,
            self.emoji,
            self.config.text,
            self.changelogs,
            self.game_registry,
            self.config,
        )
        self.server_settings = ServerSettingsService(
            guilds, compiler, self.emoji, self.config.text, user_errors, user_success
        )

        self.router = InteractionRouter(
            sessions=self.sessions,
            replay=self.replay,
            lobby=self.lobby,
            lifecycle=self.lifecycle,
            profile=self.profile,
            catalog=self.catalog,
            about=self.about,
            server_settings=self.server_settings,
            encoder=encoder,
            text=self.config.text,
            user_errors=user_errors,
            wait_until_live_resumed=self.wait_until_live_resumed,
            live_resume_pending=self.live_resume_pending,
        )

        register_play(self.tree, self.lobby, self.game_registry)
        register_strife_group(
            self.tree,
            lobby=self.lobby,
            lifecycle=self.lifecycle,
            replay=self.replay,
            profile=self.profile,
            catalog=self.catalog,
            about=self.about,
            server_settings=self.server_settings,
            registry=self.game_registry,
            live_resume_user_pending=lambda user_id: (
                self.live_resumer is not None
                and self.live_resumer.pending_thread_for_user(user_id) is not None
            ),
        )
        from strife.commands.game_commands import register_game_slash_commands

        register_game_slash_commands(
            self.tree,
            self.game_registry,
            self.sessions,
            user_errors,
            user_success,
            games_config=self.config.games,
            live_resume_pending=self.live_resume_pending,
        )

        await self.add_cog(AdminCommands(self, self.settings))
        self.lifecycle.start()
        self._background_tasks.append(asyncio.create_task(self._resume_live_matches()))
        if self.settings.sync_on_start:
            try:
                synced = await self.tree.sync()
                log.info("Synced %s application command(s)", len(synced))
            except Exception:
                log.exception("Failed to sync application commands")
        else:
            log.info(
                "Skipping command tree sync (set STRIFE_SYNC_ON_START=true or run strife/sync)"
            )
        log.info("Strife subsystems wired")

    async def on_ready(self) -> None:
        log.info(
            "Ready as %s (%s) shards=%s guilds=%s",
            self.user,
            self.user.id if self.user else "?",
            self.shard_count or 1,
            len(self.guilds),
        )

    def _holds_database(self) -> bool:
        """False while the single-instance lock is lost: writes could clobber another process."""
        lock = getattr(self, "instance_lock", None)
        return lock is None or lock.held

    async def wait_until_live_resumed(self) -> None:
        await self._live_resume_done.wait()

    def live_resume_pending(self, thread_id: int) -> bool:
        """True while the live match in *thread_id* is still waiting to resume."""
        resumer = self.live_resumer
        return resumer is not None and resumer.is_pending(thread_id)

    async def _resume_live_matches(self) -> None:
        """Rebuild live matches after the gateway is ready, then open lobbies.

        Matches that Discord or the database could not answer for are left
        live and retried in the background; lobbies open without them.
        """
        try:
            await self.wait_until_ready()
            await resume_live_matches(self)
        except Exception:
            log.exception("Live match resume failed")
        finally:
            self._live_resume_done.set()

    async def _close_rematch_offers(self) -> None:
        rematch = getattr(self.lifecycle, "rematch", None) if self.lifecycle else None
        if rematch is None:
            return
        try:
            await asyncio.wait_for(
                rematch.close_all(), timeout=_SHUTDOWN_OFFERS_TIMEOUT_SECONDS
            )
        except TimeoutError:
            log.warning("Timed out disabling rematch offers during shutdown")
        except Exception:
            log.exception("Failed to disable rematch offers during shutdown")

    async def _shutdown_session(self, session) -> None:
        if self.pool is not None and getattr(session, "_match_id", None) is not None:
            try:
                paused = await session.pause()
            except Exception:
                log.exception("Failed to pause session %s during shutdown", session.id)
                paused = False
            if paused:
                return
        else:
            try:
                await session.cancel("restart")
            except Exception:
                log.exception(
                    "Failed to abandon session %s during shutdown", session.id
                )
        if session.task and not session.task.done():
            try:
                await session.task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("Session task failed during shutdown")

    async def on_message(self, message: discord.Message) -> None:
        # The separate AdminCommands listener still receives strife/ messages.
        # Avoid building a commands.Context for every line of unrelated chat.
        if (
            self.command_prefix is commands.when_mentioned
            and not message.content.startswith("<@")
        ):
            return
        await self.process_commands(message)

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type is discord.InteractionType.component and self.router:
            await self.router.dispatch(interaction)

    # Interactions arrive over the gateway, so turn clocks stop while a shard
    # is down. discord.py fires shard_disconnect on every failed reconnect
    # attempt, then shard_connect (READY, new session) or shard_resumed.
    async def on_shard_disconnect(self, shard_id: int) -> None:
        if self.lifecycle is not None:
            self.lifecycle.gateway_disconnected(shard_id)

    async def on_shard_connect(self, shard_id: int) -> None:
        if self.lifecycle is not None:
            await self.lifecycle.gateway_connected(shard_id)

    async def on_shard_resumed(self, shard_id: int) -> None:
        if self.lifecycle is not None:
            await self.lifecycle.gateway_connected(shard_id)

    async def on_raw_message_delete(
        self, payload: discord.RawMessageDeleteEvent
    ) -> None:
        if self.lobby:
            await self.lobby.handle_message_deleted(payload.message_id)

    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        if self.lobby:
            for message_id in payload.message_ids:
                await self.lobby.handle_message_deleted(message_id)

    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self._cancel_live_sessions_for_deleted_channel(channel.id)
        if self.lobby:
            await self.lobby.handle_channel_deleted(channel.id)

    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        await self._cancel_live_sessions_for_deleted_channel(payload.thread_id)
        if self.lobby:
            await self.lobby.handle_channel_deleted(payload.thread_id)

    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        # MemberCacheFlags.none() means the member is not cached, so
        # on_member_remove never fires. The raw event still does.
        await self._release_departed_member(payload.guild_id, payload.user.id)

    async def _release_departed_member(self, guild_id: int, user_id: int) -> None:
        """Free a player who left the guild: leave their lobby, or forfeit a live seat."""
        sessions = self.sessions
        if sessions is None:
            return
        loc = sessions.location_of(user_id)
        if loc is None or loc.guild_id != guild_id:
            return
        if loc.kind == "game":
            if self.lifecycle is None:
                return
            try:
                await self.lifecycle.forfeit(loc.thread_id, user_id)
            except (SessionError, PermissionError):
                return
            return
        if self.lobby is not None:
            await self.lobby.release_departed_member(user_id)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        # discord.py dispatches guild_remove only for a GUILD_DELETE without
        # "unavailable": Strife was kicked or banned, left, or the server was
        # deleted. An outage sends unavailable=true and dispatches
        # guild_unavailable instead, which must not end anything.
        await self._release_removed_guild(guild.id)

    async def _release_removed_guild(self, guild_id: int) -> None:
        """Strife left *guild_id* for good: close its lobbies, abandon its matches."""
        sessions = self.sessions
        if sessions is None:
            return
        # Lobbies first: once a lobby is gone, a start in flight cannot promote
        # it into a new match that the sweep below would miss.
        closed = 0
        if self.lobby is not None:
            try:
                closed = await self.lobby.close_lobbies_for_guild(guild_id)
            except Exception:
                log.exception(
                    "Failed to close lobbies after leaving guild %s", guild_id
                )
        doomed = [
            session
            for session in list(sessions.active_games.values())
            if session.guild_id == guild_id
        ]
        log.info(
            "Removed from guild %s: closed %s lobby(s), ending %s live match(es)",
            guild_id,
            closed,
            len(doomed),
        )
        # Each cancel saves the match as abandoned and releases its players.
        # Its channels are unreachable now, so the sessions skip Discord edits.
        for session in doomed:
            session.mark_guild_removed()
        results = await asyncio.gather(
            *(session.cancel("guild_removed") for session in doomed),
            return_exceptions=True,
        )
        for session, result in zip(doomed, results):
            if isinstance(result, Exception):
                log.error(
                    "Failed to end session %s after leaving guild %s",
                    session.id,
                    guild_id,
                    exc_info=result,
                )

    async def _cancel_live_sessions_for_deleted_channel(self, channel_id: int) -> None:
        sessions = self.sessions
        if sessions is None:
            return
        to_cancel = []
        session = sessions.get_game(channel_id)
        if session is not None:
            to_cancel.append(session)
        for game in list(sessions.active_games.values()):
            if session is not None and game is session:
                continue
            if getattr(game, "lobby_channel_id", None) == channel_id:
                to_cancel.append(game)
        for session in to_cancel:
            try:
                await session.cancel("thread_deleted")
            except Exception:
                log.exception(
                    "Failed to cancel session %s after channel/thread delete",
                    session.id,
                )

    async def _cancel_and_await(
        self, tasks: list[asyncio.Task], *, timeout: float
    ) -> None:
        pending = [task for task in tasks if not task.done()]
        for task in pending:
            task.cancel()
        if not pending:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=timeout,
            )
        except TimeoutError:
            log.warning(
                "Timed out waiting for %s cancelled task(s) during shutdown",
                len(pending),
            )

    async def close(self) -> None:
        current = asyncio.current_task()
        if self._strife_close_task is not None:
            if self._strife_close_task is not current:
                await self._strife_close_task
            return
        self._strife_close_task = current

        lock = getattr(self, "instance_lock", None)
        try:
            await self._cancel_and_await(
                list(self._background_tasks), timeout=_SHUTDOWN_TASKS_TIMEOUT_SECONDS
            )
            if lock is not None and lock.fenced is not None:
                # Another process serves the live matches now. Pausing sessions or
                # closing lobbies would write over its work, so just stop them.
                if self.finalizer is not None:
                    self.finalizer.abort()
                if self.lifecycle:
                    await self.lifecycle.stop()
                stopping = [
                    s.task
                    for s in (
                        self.sessions.active_games.values() if self.sessions else ()
                    )
                    if s.task
                ]
                stopping += list(getattr(self.lobby, "_background_tasks", None) or ())
                await self._cancel_and_await(
                    stopping, timeout=_SHUTDOWN_TASKS_TIMEOUT_SECONDS
                )
                return
            if self.lobby is not None:
                lobby_tasks = getattr(self.lobby, "_background_tasks", None)
                if lobby_tasks:
                    await self._cancel_and_await(
                        list(lobby_tasks), timeout=_SHUTDOWN_TASKS_TIMEOUT_SECONDS
                    )
            if self.lifecycle:
                await self.lifecycle.stop()
            # Drop open rematch offers first so none turns into a new lobby mid-shutdown.
            await self._close_rematch_offers()
            if self.lobby:
                close_lobbies = getattr(self.lobby, "close_all_lobbies", None)
                if close_lobbies is not None:
                    try:
                        await close_lobbies()
                    except Exception:
                        log.exception("Failed to close lobbies during shutdown")
            if self.sessions:
                sessions = list(self.sessions.active_games.values())
                if sessions:
                    # Each finalize is several Discord calls; run them side by side
                    # so they fit in the container's stop grace period.
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(
                                *(self._shutdown_session(s) for s in sessions),
                                return_exceptions=True,
                            ),
                            timeout=_SHUTDOWN_GAMES_TIMEOUT_SECONDS,
                        )
                    except TimeoutError:
                        log.warning(
                            "Timed out pausing %s session(s) during shutdown; "
                            "live rows stay in the database for the next boot",
                            len(sessions),
                        )
                # Abandoned matches just registered offers of their own.
                await self._close_rematch_offers()
            # Results still waiting for the database get one last attempt.
            if self.finalizer is not None:
                await self.finalizer.close()
            # Matches are paused: a process waiting for the lock may take over now.
            if lock is not None:
                await lock.release()
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(shutdown_workers, wait=True),
                    timeout=_SHUTDOWN_WORKERS_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                log.warning("Timed out shutting down CPU workers")
            if self.pool:
                try:
                    await asyncio.wait_for(
                        self.pool.close(),
                        timeout=_SHUTDOWN_POOL_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    log.warning(
                        "Timed out closing the database pool; terminating connections"
                    )
                    self.pool.terminate()
        finally:
            if lock is not None:
                lock.abort()
            await super().close()
