from __future__ import annotations

import asyncio
import logging
import signal

from pydantic import ValidationError

from strife.bot import StrifeBot
from strife.config.errors import ConfigError
from strife.logging import configure_logging
from strife.settings import Settings, get_settings

_SETTING_HINTS = {
    "discord_token": "the bot token from the Discord Developer Portal",
    "database_url": "a PostgreSQL URL such as postgresql://user:password@host:5432/dbname",
    "owner_ids": "comma-separated Discord user IDs such as 111,222, or empty",
    "log_level": "one of DEBUG, INFO, WARNING, ERROR, CRITICAL",
}
_ERROR_TYPE_HINTS = {
    "bool_parsing": "true or false",
    "int_parsing": "a whole number",
    "float_parsing": "a number",
    "greater_than": "a number greater than 0",
    "greater_than_equal": "a number, 0 or more",
}


def _load_settings() -> Settings:
    """Load settings; report problems by setting name only.

    Pydantic's error text echoes the offending input, which may be the token or
    the database URL, so nothing from the exception is shown.
    """
    try:
        return get_settings()
    except ValidationError as exc:
        prefix = str(Settings.model_config.get("env_prefix", ""))
        problems: dict[str, str] = {}
        for error in exc.errors():
            field = str(error["loc"][0]) if error["loc"] else ""
            name = f"{prefix}{field}".upper() if field else "settings"
            if name in problems:
                continue
            if error["type"] == "missing":
                problems[name] = (
                    f"{name} is not set. Set it in the environment or in .env "
                    "(see .env.example)."
                )
                continue
            hint = _SETTING_HINTS.get(field) or _ERROR_TYPE_HINTS.get(
                error["type"], "a valid value"
            )
            problems[name] = f"{name} has an invalid value. Expected {hint}."
        raise ConfigError(
            "Invalid settings:\n  " + "\n  ".join(problems.values())
        ) from None


async def _run() -> None:
    settings = _load_settings()
    configure_logging(settings.log_level)
    bot = StrifeBot(settings)

    async with bot:
        loop = asyncio.get_running_loop()
        shutdown_tasks: set[asyncio.Task] = set()

        def _shutdown() -> None:
            if any(not task.done() for task in shutdown_tasks):
                return
            task = asyncio.create_task(bot.close())
            shutdown_tasks.add(task)

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _shutdown)
        await bot.start(settings.discord_token)
        lock = getattr(bot, "instance_lock", None)
        if lock is not None and lock.fenced is not None:
            # The bot stopped itself because another process took over.
            raise ConfigError(lock.fenced)


def main() -> None:
    try:
        asyncio.run(_run())
    except ConfigError as exc:
        logging.getLogger("strife").error("%s", exc)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
