"""Entry-point configuration tests."""

from __future__ import annotations

import asyncio
import json
import logging

from bot import JsonFormatter, _build_bot


def test_json_formatter_emits_structured_record() -> None:
    record = logging.LogRecord(
        "futaba.test", logging.WARNING, __file__, 1, "failed %s", ("x",), None
    )

    entry = json.loads(JsonFormatter().format(record))

    assert entry["level"] == "WARNING"
    assert entry["logger"] == "futaba.test"
    assert entry["message"] == "failed x"
    assert "time" in entry


def test_bot_disables_all_mentions() -> None:
    async def scenario() -> None:
        bot = _build_bot()
        try:
            assert bot.allowed_mentions.everyone is False
            assert bot.allowed_mentions.users is False
            assert bot.allowed_mentions.roles is False
        finally:
            await bot.close()

    asyncio.run(scenario())
