"""Idle lifecycle tests with a controllable sleep gate."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from cogs.music import Music
from services.guild_queue import GuildQueueRegistry


class FakeSleep:
    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        await self.release.wait()


class FakeVoice:
    def __init__(self) -> None:
        self.guild = SimpleNamespace(id=1, voice_client=self)
        self.playing = False
        self.paused = False
        self.disconnected = False

    def is_playing(self) -> bool:
        return self.playing

    def is_paused(self) -> bool:
        return self.paused

    async def disconnect(self) -> None:
        self.disconnected = True
        self.guild.voice_client = None


class FakeChannel:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send(self, message: str) -> None:
        self.messages.append(message)


class FakeSource:
    def close(self) -> None:
        pass


def test_idle_disconnect_clears_queue_and_announces() -> None:
    async def scenario() -> None:
        sleep, voice, channel = FakeSleep(), FakeVoice(), FakeChannel()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            FakeSource(),
            GuildQueueRegistry(),
            idle_disconnect_seconds=12,
            idle_sleep=sleep,
        )
        old_queue = cog._queues.for_guild(1)
        cog._announce_channels[1] = channel
        cog._arm_idle(voice)
        cog._arm_idle(voice)
        await asyncio.sleep(0)
        assert sleep.calls == [12]
        sleep.release.set()
        await asyncio.wait_for(cog._idle_tasks[1], 1)
        assert voice.disconnected
        assert cog._queues.for_guild(1) is not old_queue
        assert channel.messages == ["Leaving voice after inactivity."]

    asyncio.run(scenario())


@pytest.mark.parametrize("paused", [False, True])
def test_playback_cancels_idle_but_pause_counts(paused: bool) -> None:
    async def scenario() -> None:
        sleep, voice = FakeSleep(), FakeVoice()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            FakeSource(),
            GuildQueueRegistry(),
            idle_sleep=sleep,
        )
        voice.playing = True
        voice.paused = paused
        cog._arm_idle(voice)
        assert (1 in cog._idle_tasks) is paused
        if paused:
            cog._cancel_idle(1)
            await asyncio.sleep(0)
        assert not voice.disconnected

    asyncio.run(scenario())


def test_loading_and_voice_replacement_prevent_idle_disconnect() -> None:
    async def scenario() -> None:
        sleep, voice = FakeSleep(), FakeVoice()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            FakeSource(),
            GuildQueueRegistry(),
            idle_sleep=sleep,
        )
        cog._loading[1] = cog._queues.for_guild(1)
        cog._arm_idle(voice)
        assert not cog._idle_tasks
        cog._loading.clear()
        cog._arm_idle(voice)
        voice.guild.voice_client = FakeVoice()
        sleep.release.set()
        await asyncio.wait_for(cog._idle_tasks[1], 1)
        assert not voice.disconnected

    asyncio.run(scenario())


def test_cog_unload_cancels_idle_timer() -> None:
    async def scenario() -> None:
        sleep, voice = FakeSleep(), FakeVoice()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            FakeSource(),
            GuildQueueRegistry(),
            idle_sleep=sleep,
        )
        cog._arm_idle(voice)
        task = cog._idle_tasks[1]
        cog.cog_unload()
        await asyncio.sleep(0)
        assert task.cancelled()

    asyncio.run(scenario())
