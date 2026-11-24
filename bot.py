"""Futaba DJ entry point. Wires intents, loads cogs, runs the client."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime

import discord
from discord.ext import commands
from dotenv import load_dotenv


class JsonFormatter(logging.Formatter):
    """Format one log record as JSON for Docker log collection."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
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


def _build_bot() -> commands.Bot:
    """Create a bot whose replies cannot ping from untrusted titles."""
    return commands.Bot(
        command_prefix="!",
        intents=_build_intents(),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def _main() -> None:
    load_dotenv()
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    bot = _build_bot()

    @bot.event
    async def on_ready() -> None:
        logging.getLogger("futaba.bot").info(
            "logged in as %s (ID: %s)", bot.user, bot.user.id
        )

    await bot.load_extension("cogs.music")
    await bot.start(_read_token())


if __name__ == "__main__":
    asyncio.run(_main())
