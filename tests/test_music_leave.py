"""Immediate voice departure keeps stale playback from restarting."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from test_music_playback import FakeContext, FakeSource, FakeVoice, track

from cogs.music import Music
from services.guild_queue import GuildQueueRegistry


def test_leave_disconnects_immediately_and_discards_queue() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        source.release.set()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        await Music.play.callback(cog, ctx, url="first")
        old_queue = cog._queues.for_guild(1)
        old_queue.enqueue(track("second"))
        await Music.leave.callback(cog, ctx)
        assert not voice.connected
        assert cog._queues.for_guild(1) is not old_queue
        assert ctx.messages[-1].title == "Left voice"

    asyncio.run(scenario())


def test_leave_during_load_cannot_start_stale_audio() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        playing = asyncio.create_task(Music.play.callback(cog, ctx, url="first"))
        await source.loading.wait()
        await Music.leave.callback(cog, ctx)
        source.release.set()
        await playing
        assert not voice.connected
        assert voice.started == []
        assert not cog._queues.for_guild(1).pending

    asyncio.run(scenario())
