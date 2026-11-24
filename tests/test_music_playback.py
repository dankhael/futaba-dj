"""Regression tests for the Discord-facing playback path."""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import discord
import pytest
from discord.ext import commands

from cogs.music import Music
from services.guild_queue import GuildQueueRegistry, LoopMode
from services.track_source import TrackInfo


def track(title: str) -> TrackInfo:
    return TrackInfo(title, title, 0, title, "tester")


class FakeTyping:
    async def __aenter__(self) -> None:
        pass

    async def __aexit__(self, *_exc: object) -> None:
        pass


class FakeVoice:
    def __init__(self) -> None:
        self.guild = SimpleNamespace(id=1)
        self.channel = "voice"
        self.started: list[str] = []
        self.after = None
        self.connected = True
        self.source = None

    def is_connected(self) -> bool:
        return self.connected

    def is_playing(self) -> bool:
        return bool(self.started)

    def is_paused(self) -> bool:
        return False

    def play(self, audio: str, *, after: object) -> None:
        if self.is_playing():
            raise RuntimeError("Already playing audio")
        self.started.append(audio)
        self.after = after

    async def disconnect(self) -> None:
        self.connected = False

    async def move_to(self, channel: str) -> None:
        self.channel = channel


class FakeContext:
    def __init__(self, voice: FakeVoice) -> None:
        self.guild = voice.guild
        self.voice_client = voice
        self.channel = self
        self.author = SimpleNamespace(voice=SimpleNamespace(channel=voice.channel))
        self.messages: list[str] = []
        self.fail_skip = False

    def typing(self) -> FakeTyping:
        return FakeTyping()

    async def send(self, message: str) -> None:
        if self.fail_skip and message.startswith("Skipped"):
            raise RuntimeError("cannot send")
        self.messages.append(message)


class FakeSource:
    def __init__(self) -> None:
        self.loading = asyncio.Event()
        self.release = asyncio.Event()
        self.broken: set[str] = set()
        self.build_attempts = 0
        self.max_build_attempts: int | None = None

    async def probe_many(self, query: str, **_kwargs: object) -> list[TrackInfo]:
        return [track(query)]

    async def probe(self, query: str, **_kwargs: object) -> TrackInfo:
        return track(query)

    async def build_audio(self, query: str, **_kwargs: object) -> str:
        self.build_attempts += 1
        if (
            self.max_build_attempts is not None
            and self.build_attempts > self.max_build_attempts
        ):
            pytest.fail("playback retried a broken track beyond the test limit")
        self.loading.set()
        await self.release.wait()
        if query in self.broken:
            raise RuntimeError("broken")
        return query

    def prefetch(self, query: str, **_kwargs: object) -> None:
        pass


class FakeTransformer:
    def __init__(self, volume: float) -> None:
        self.volume = volume


class FakeVolumeSource(FakeSource):
    async def build_audio(self, query: str, **kwargs: object) -> FakeTransformer:
        self.loading.set()
        await self.release.wait()
        return FakeTransformer(float(kwargs["volume"]))


def test_concurrent_play_does_not_advance_twice() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        first, second = FakeContext(voice), FakeContext(voice)
        a = asyncio.create_task(Music.play.callback(cog, first, url="A"))
        await source.loading.wait()
        b = asyncio.create_task(Music.play.callback(cog, second, url="B"))
        source.release.set()
        await asyncio.gather(a, b)
        assert voice.started == ["A"]
        assert [item.title for item in cog._queues.for_guild(1).pending] == ["B"]

    asyncio.run(scenario())


def test_broken_queue_loop_ends_after_one_attempt() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        source.release.set()
        source.broken.add("bad")
        source.max_build_attempts = 1
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        cog._queues.for_guild(1).loop_mode = LoopMode.QUEUE
        await asyncio.wait_for(Music.play.callback(cog, ctx, url="bad"), 1)
        assert source.build_attempts == 1
        assert not voice.started
        assert not cog._queues.for_guild(1).pending

    asyncio.run(scenario())


def test_stop_during_loading_cancels_start_and_clears_queue() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        playing = asyncio.create_task(Music.play.callback(cog, ctx, url="A"))
        await source.loading.wait()
        stopping = asyncio.create_task(Music.stop.callback(cog, ctx))
        await asyncio.sleep(0)
        source.release.set()
        await asyncio.gather(playing, stopping)
        assert voice.started == []
        assert not voice.connected
        assert "Playback was stopped." in ctx.messages
        assert cog._queues.for_guild(1).current is None
        assert not cog._queues.for_guild(1).pending

    asyncio.run(scenario())


def test_failed_skip_announcement_does_not_block_next_track() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        source.release.set()
        source.broken.add("bad")
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        ctx.fail_skip = True
        queue = cog._queues.for_guild(1)
        queue.enqueue(track("good"))
        await Music.playnext.callback(cog, ctx, url="bad")
        assert voice.started == ["good"]
        assert not any(message.startswith("Up next") for message in ctx.messages)

    asyncio.run(scenario())


def test_queue_message_stays_within_discord_limit() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        for _ in range(20):
            cog._queues.for_guild(1).enqueue(track("x" * 100))
        await Music.show_queue.callback(cog, ctx)
        assert len(ctx.messages[0]) <= 2000

    asyncio.run(scenario())


def test_late_callback_does_not_advance_new_playback() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        source.release.set()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        await Music.play.callback(cog, ctx, url="A")
        voice.started.clear()  # A has ended; its after callback is still pending.
        await Music.play.callback(cog, ctx, url="B")
        await cog._advance_after_finish(voice, cog._queues.for_guild(1))
        assert voice.started == ["B"]
        assert cog._queues.for_guild(1).current.title == "B"

    asyncio.run(scenario())


def test_nowplaying_shows_duration_and_requester() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        cog._queues.for_guild(1).current = TrackInfo(
            "q", "Song", 125, "https://example/song", "alice"
        )

        await Music.nowplaying.callback(cog, ctx)

        assert ctx.messages == ["Now playing: **Song** (2:05) — requested by alice"]

    asyncio.run(scenario())


def test_join_moves_to_callers_channel() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        ctx.author.voice.channel = "other channel"

        await Music.join.callback(cog, ctx)

        assert voice.channel == "other channel"
        assert ctx.messages == ["Joined other channel"]

    asyncio.run(scenario())


def test_bot_kick_discards_old_queue() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        bot = SimpleNamespace(
            loop=asyncio.get_running_loop(), user=SimpleNamespace(id=5)
        )
        cog = Music(bot, source, GuildQueueRegistry())
        old = cog._queues.for_guild(1)
        old.enqueue(track("old"))
        member = SimpleNamespace(id=5, guild=voice.guild)
        await cog.on_voice_state_update(
            member,
            SimpleNamespace(channel="voice"),
            SimpleNamespace(channel=None),
        )

        assert cog._queues.for_guild(1) is not old
        assert not cog._queues.for_guild(1).pending

    asyncio.run(scenario())


def test_empty_voice_channel_disconnects_and_discards_queue() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        voice.channel = SimpleNamespace(members=[])
        voice.guild.voice_client = voice
        bot = SimpleNamespace(
            loop=asyncio.get_running_loop(), user=SimpleNamespace(id=5)
        )
        cog = Music(bot, source, GuildQueueRegistry())
        old = cog._queues.for_guild(1)
        old.enqueue(track("old"))
        member = SimpleNamespace(id=9, guild=voice.guild)
        await cog.on_voice_state_update(member, SimpleNamespace(), SimpleNamespace())

        assert not voice.connected
        assert cog._queues.for_guild(1) is not old

    asyncio.run(scenario())


def test_finished_track_advances_after_voice_reconnects() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        source.release.set()
        voice.connected = False
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        queue = cog._queues.for_guild(1)
        queue.enqueue(track("next"))
        advancing = asyncio.create_task(cog._advance_after_finish(voice, queue))
        await asyncio.sleep(0)
        voice.connected = True
        await asyncio.wait_for(advancing, 1)
        assert voice.started == ["next"]

    asyncio.run(scenario())


def test_volume_change_during_loading_applies_to_started_audio(monkeypatch) -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeVolumeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        playing = asyncio.create_task(Music.play.callback(cog, ctx, url="A"))
        await source.loading.wait()
        await Music.volume.callback(cog, ctx, level=80)
        source.release.set()
        await playing
        assert voice.started[0].volume == 0.8

    monkeypatch.setattr(discord, "PCMVolumeTransformer", FakeTransformer)
    asyncio.run(scenario())


def test_music_commands_reject_dm_context() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        ctx.guild = None
        with pytest.raises(commands.NoPrivateMessage):
            await cog.cog_check(ctx)

    asyncio.run(scenario())


def test_usage_errors_get_explanatory_replies() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        ctx.command = "play"
        parameter = commands.Parameter("url", inspect.Parameter.KEYWORD_ONLY)
        await cog.cog_command_error(ctx, commands.MissingRequiredArgument(parameter))
        await cog.cog_command_error(
            ctx, commands.BadArgument("volume must be a number")
        )

        assert ctx.messages == [
            "Missing url; see !help play.",
            "Invalid argument: volume must be a number",
        ]

    asyncio.run(scenario())
