"""Futaba DJ entry point. Wires intents, loads cogs, runs the client."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from datetime import datetime, timezone

import discord
from discord.ext import commands
from dotenv import load_dotenv

from cogs.help_command import FutabaHelpCommand


class JsonFormatter(logging.Formatter):
    """Format one log record as JSON for Docker log collection."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def _build_intents() -> discord.Intents:
    intents = discord.Intents.default()
    # message_content is privileged — must also be enabled in the
    # Discord developer portal for `!`-prefix commands to fire.
    intents.message_content = True
    return intents


def _read_token() -> str:
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise RuntimeError(
            "DISCORD_TOKEN env var is unset; expected a Discord bot token string"
        )
    return token


def _read_idle_disconnect_seconds() -> float:
    """Read idle timeout; e.g. IDLE_DISCONNECT_SECONDS=900."""
    raw = os.environ.get("IDLE_DISCONNECT_SECONDS", "900")
    try:
        seconds = float(raw)
    except ValueError as exc:
        raise ValueError(f"IDLE_DISCONNECT_SECONDS={raw!r}; expected > 0") from exc
    if not 0 < seconds < float("inf"):
        raise ValueError(f"IDLE_DISCONNECT_SECONDS={raw!r}; expected > 0")
    return seconds


def _build_bot() -> commands.Bot:
    """Create a bot whose replies cannot ping from untrusted titles."""
    return commands.Bot(
        command_prefix="!",
        intents=_build_intents(),
        allowed_mentions=discord.AllowedMentions.none(),
        help_command=FutabaHelpCommand(),
    )


def _configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def _install_shutdown_handler(
    bot: commands.Bot, loop: asyncio.AbstractEventLoop
) -> bool:
    try:
        loop.add_signal_handler(signal.SIGTERM, lambda: loop.create_task(bot.close()))
        return True
    except NotImplementedError:
        return False


async def _main() -> None:
    load_dotenv()
    _configure_logging()
    async with _build_bot() as bot:
        loop = asyncio.get_running_loop()
        has_signal_handler = _install_shutdown_handler(bot, loop)
        bot.idle_disconnect_seconds = _read_idle_disconnect_seconds()

        @bot.event
        async def on_ready() -> None:
            logging.getLogger("futaba.bot").info(
                "logged in as %s (ID: %s)", bot.user, bot.user.id
            )

        try:
            await bot.load_extension("cogs.music")
            await bot.start(_read_token())
        finally:
            if has_signal_handler:
                loop.remove_signal_handler(signal.SIGTERM)


if __name__ == "__main__":
    asyncio.run(_main())
