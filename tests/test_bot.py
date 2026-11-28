"""Entry-point configuration tests."""

from __future__ import annotations

import asyncio
import json
import logging
import signal

import pytest

import bot as bot_module
from bot import JsonFormatter, _build_bot


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "bad"])
def test_idle_timeout_rejects_invalid_env(monkeypatch, raw: str) -> None:
    monkeypatch.setenv("IDLE_DISCONNECT_SECONDS", raw)
    with pytest.raises(ValueError, match="IDLE_DISCONNECT_SECONDS"):
        bot_module._read_idle_disconnect_seconds()


def test_idle_timeout_defaults_to_fifteen_minutes(monkeypatch) -> None:
    monkeypatch.delenv("IDLE_DISCONNECT_SECONDS", raising=False)
    assert bot_module._read_idle_disconnect_seconds() == 900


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


def test_main_closes_bot_when_start_fails(monkeypatch) -> None:
    monkeypatch.delenv("IDLE_DISCONNECT_SECONDS", raising=False)

    class FakeBot:
        closed = False

        async def __aenter__(self) -> FakeBot:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            self.closed = True

        def event(self, callback: object) -> object:
            return callback

        async def load_extension(self, _name: str) -> None:
            assert self.idle_disconnect_seconds == 900

        async def start(self, _token: str) -> None:
            raise RuntimeError("login failed")

    fake = FakeBot()
    monkeypatch.setattr(bot_module, "_build_bot", lambda: fake)
    monkeypatch.setattr(bot_module, "_read_token", lambda: "test-token")
    monkeypatch.setattr(bot_module, "load_dotenv", lambda: None)

    with pytest.raises(RuntimeError, match="login failed"):
        asyncio.run(bot_module._main())

    assert fake.closed


def test_sigterm_handler_schedules_clean_bot_close() -> None:
    class FakeLoop:
        def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
            self.loop = loop
            self.handler = None

        def add_signal_handler(self, sig: signal.Signals, handler: object) -> None:
            assert sig is signal.SIGTERM
            self.handler = handler

        def create_task(self, coro):
            return self.loop.create_task(coro)

    class FakeBot:
        closed = False

        async def close(self) -> None:
            self.closed = True

    async def scenario() -> None:
        loop = FakeLoop(asyncio.get_running_loop())
        bot = FakeBot()
        assert bot_module._install_shutdown_handler(bot, loop)
        assert loop.handler is not None
        loop.handler()
        await asyncio.sleep(0)
        assert bot.closed

    asyncio.run(scenario())
