"""Regression tests for the Discord-facing playback path."""

from __future__ import annotations

import asyncio
import inspect
import threading
from types import SimpleNamespace

import discord
import pytest
from discord.ext import commands

from cogs.music import Music
from services.guild_queue import GuildQueueRegistry, LoopMode
from services.track_embeds import playlist_added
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
        self.guild.voice_client = self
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
        if not self.connected:
            raise RuntimeError("Not connected")
        if self.is_playing():
            raise RuntimeError("Already playing audio")
        self.started.append(audio)
        self.after = after

    def stop(self) -> None:
        self.started.clear()

    async def disconnect(self) -> None:
        self.connected = False
        self.guild.voice_client = None

    async def move_to(self, channel: str) -> None:
        self.channel = channel


class FakeContext:
    def __init__(self, voice: FakeVoice) -> None:
        self.guild = voice.guild
        self.voice_client = voice
        self.channel = self
        self.author = SimpleNamespace(voice=SimpleNamespace(channel=voice.channel))
        self.messages: list[str | discord.Embed] = []
        self.fail_skip = False

    def typing(self) -> FakeTyping:
        return FakeTyping()

    async def send(
        self, message: str | None = None, *, embed: discord.Embed | None = None
    ) -> None:
        value = embed if embed is not None else message
        if self.fail_skip and isinstance(value, str) and value.startswith("Skipped"):
            raise RuntimeError("cannot send")
        if (
            self.fail_skip
            and isinstance(value, discord.Embed)
            and (value.description or "").startswith("Skipped")
        ):
            raise RuntimeError("cannot send")
        assert value is not None
        self.messages.append(value)


class FakeSource:
    def __init__(self) -> None:
        self.loading = asyncio.Event()
        self.release = asyncio.Event()
        self.broken: set[str] = set()
        self.build_attempts = 0
        self.max_build_attempts: int | None = None
        self.prefetched: list[str] = []
        self.cancelled_prefetches: list[str] = []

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
        self.prefetched.append(query)

    def cancel_prefetch(self, query: str, **_kwargs: object) -> None:
        self.cancelled_prefetches.append(query)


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
        await asyncio.wait_for(b, 1)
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
        assert voice.connected
        assert 1 in cog._idle_tasks
        assert any(
            isinstance(message, discord.Embed)
            and message.description == "Playback was stopped."
            for message in ctx.messages
        )
        assert cog._queues.for_guild(1).current is None
        assert not cog._queues.for_guild(1).pending

    asyncio.run(scenario())


class FailThenWaitSource(FakeSource):
    async def build_audio(self, query: str, **_kwargs: object) -> str:
        self.build_attempts += 1
        if query == "bad":
            raise RuntimeError("broken")
        self.loading.set()
        await self.release.wait()
        return query


def test_stop_during_retry_cancels_later_track() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FailThenWaitSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        cog._queues.for_guild(1).enqueue(track("good"))
        playing = asyncio.create_task(Music.play.callback(cog, ctx, url="bad"))
        await source.loading.wait()
        await asyncio.wait_for(Music.stop.callback(cog, ctx), 1)
        source.release.set()
        await playing
        assert voice.started == []
        assert voice.connected
        assert 1 in cog._idle_tasks
        assert not cog._queues.for_guild(1).pending

    asyncio.run(scenario())


def test_stop_does_not_wait_for_broken_playlist() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        source.release.set()
        source.broken = {"bad"}
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        for _ in range(50):
            cog._queues.for_guild(1).enqueue(track("bad"))
        playing = asyncio.create_task(Music.play.callback(cog, ctx, url="bad"))
        await source.loading.wait()
        await asyncio.wait_for(Music.stop.callback(cog, ctx), 1)
        await playing
        assert source.build_attempts < 51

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
        assert not any(
            isinstance(message, discord.Embed) and message.title == "Added Track"
            for message in ctx.messages
        )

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


def test_long_volume_error_stays_within_discord_limit() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        await Music.volume.callback(cog, ctx, level=int("9" * 2048))
        cog._announce_channels[1] = ctx
        await cog._announce_skip(1, track("x" * 2100), RuntimeError("bad"))

        assert all(
            (
                len(message.description or "") <= 2000
                if isinstance(message, discord.Embed)
                else len(message) <= 2000
            )
            for message in ctx.messages
        )

    asyncio.run(scenario())


def test_track_loop_prefetches_current_track() -> None:
    voice, source = FakeVoice(), FakeSource()
    cog = Music(SimpleNamespace(loop=None), source, GuildQueueRegistry())
    queue = cog._queues.for_guild(voice.guild.id)
    queue.current = track("current")
    queue.enqueue(track("next"))
    queue.loop_mode = LoopMode.TRACK

    cog._prefetch_next(voice.guild.id, queue)

    assert source.prefetched == ["current"]


def test_queue_edits_replace_or_cancel_prefetch() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        queue = cog._queues.for_guild(1)
        queue.enqueue(track("first"))
        queue.enqueue(track("second"))
        cog._prefetch_next(1, queue)

        await Music.remove.callback(cog, ctx, position="1")
        assert source.cancelled_prefetches == ["first"]
        assert source.prefetched[-1] == "second"

        await Music.clear.callback(cog, ctx)
        assert source.cancelled_prefetches == ["first", "second"]

    asyncio.run(scenario())


def test_playlist_limit_is_disclosed() -> None:
    message = playlist_added([track("item")] * 100, 1)

    assert "first 100 playlist entries" in message.description


def test_cog_registers_inherited_commands() -> None:
    cog = Music(SimpleNamespace(loop=None), FakeSource(), GuildQueueRegistry())

    names = {command.name for command in cog.get_commands()}
    listeners = {name for name, _ in cog.get_listeners()}

    assert {"join", "play", "playnext", "stop", "queue", "volume"} <= names
    assert "on_voice_state_update" in listeners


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

        card = ctx.messages[0]
        assert isinstance(card, discord.Embed)
        assert card.title == "Now Playing"
        assert "Song" in (card.description or "")
        assert "2:05" in card.fields[0].value
        assert card.footer.text == "Requested by alice"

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
        voice.guild.voice_client = None
        member = SimpleNamespace(id=5, guild=voice.guild)
        await cog.on_voice_state_update(
            member,
            SimpleNamespace(channel="voice"),
            SimpleNamespace(channel=None),
        )

        assert cog._queues.for_guild(1) is not old
        assert not cog._queues.for_guild(1).pending

    asyncio.run(scenario())


def test_bot_kick_drops_queue_after_voice_client_is_removed(monkeypatch) -> None:
    import cogs.music_voice as music_voice

    monkeypatch.setattr(
        music_voice, "_VOICE_REMOVAL_GRACE_SECONDS", 0.01, raising=False
    )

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
            member, SimpleNamespace(channel="voice"), SimpleNamespace(channel=None)
        )
        assert cog._queues.for_guild(1) is old
        await asyncio.sleep(0.015)
        voice.guild.voice_client = None
        await asyncio.sleep(0.03)

        assert cog._queues.for_guild(1) is not old
        assert not cog._queues.for_guild(1).pending

    asyncio.run(scenario())


def test_transient_voice_disconnect_keeps_queue() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        bot = SimpleNamespace(
            loop=asyncio.get_running_loop(), user=SimpleNamespace(id=5)
        )
        cog = Music(bot, source, GuildQueueRegistry())
        queue = cog._queues.for_guild(1)
        queue.current = track("playing")
        queue.enqueue(track("next"))
        member = SimpleNamespace(id=5, guild=voice.guild)
        await cog.on_voice_state_update(
            member,
            SimpleNamespace(channel="voice"),
            SimpleNamespace(channel=None),
        )
        assert cog._queues.for_guild(1) is queue
        assert queue.current.title == "playing"
        assert [item.title for item in queue.pending] == ["next"]

    asyncio.run(scenario())


def test_voice_reconnect_resumes_pending_track() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        source.release.set()
        bot = SimpleNamespace(
            loop=asyncio.get_running_loop(), user=SimpleNamespace(id=5)
        )
        cog = Music(bot, source, GuildQueueRegistry())
        queue = cog._queues.for_guild(1)
        queue.enqueue(track("next"))
        member = SimpleNamespace(id=5, guild=voice.guild)

        await cog.on_voice_state_update(
            member,
            SimpleNamespace(channel=None),
            SimpleNamespace(channel="voice"),
        )
        for _ in range(10):
            if voice.started:
                break
            await asyncio.sleep(0.01)

        assert voice.started == ["next"]
        assert cog._queues.for_guild(1) is queue

    asyncio.run(scenario())


def test_reconnect_resumes_after_previous_wait_timed_out(monkeypatch) -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        source.release.set()
        bot = SimpleNamespace(
            loop=asyncio.get_running_loop(), user=SimpleNamespace(id=5)
        )
        cog = Music(bot, source, GuildQueueRegistry())
        queue = cog._queues.for_guild(1)
        queue.current = track("ended")
        queue.enqueue(track("next"))
        voice.connected = False

        async def connection_timed_out(*_args: object) -> bool:
            return voice.connected

        monkeypatch.setattr(cog, "_wait_for_connection", connection_timed_out)
        await cog._advance_after_finish(voice, queue)
        assert queue.current.title == "ended"
        voice.connected = True
        member = SimpleNamespace(id=5, guild=voice.guild)
        await cog.on_voice_state_update(
            member, SimpleNamespace(channel=None), SimpleNamespace(channel="voice")
        )
        for _ in range(10):
            if voice.started:
                break
            await asyncio.sleep(0.01)
        assert voice.started == ["next"]

    asyncio.run(scenario())


def test_voice_reconnect_during_load_starts_same_track() -> None:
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
        voice.connected = False
        source.release.set()
        await asyncio.sleep(0)
        voice.connected = True
        await asyncio.wait_for(playing, 1)
        assert voice.started == ["A"]
        assert cog._queues.for_guild(1).current.title == "A"

    asyncio.run(scenario())


def test_voice_loss_reports_queued_track_instead_of_unavailable(monkeypatch) -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)

        async def connection_timed_out(*_args: object) -> bool:
            return False

        monkeypatch.setattr(cog, "_wait_for_connection", connection_timed_out)
        playing = asyncio.create_task(Music.play.callback(cog, ctx, url="A"))
        await source.loading.wait()
        voice.connected = False
        source.release.set()
        await asyncio.wait_for(playing, 1)

        assert [item.title for item in cog._queues.for_guild(1).pending] == ["A"]
        card = ctx.messages[-1]
        assert isinstance(card, discord.Embed)
        assert "voice" in (card.description or "").lower()
        assert "unavailable" not in (card.description or "").lower()

    asyncio.run(scenario())


def test_skip_during_loading_starts_next_track() -> None:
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
        cog._queues.for_guild(1).enqueue(track("B"))

        await Music.skip.callback(cog, ctx)
        card = ctx.messages[-1]
        assert isinstance(card, discord.Embed)
        assert card.title == "Skipped"
        source.release.set()
        await asyncio.wait_for(playing, 1)
        assert voice.started == ["B"]

    asyncio.run(scenario())


class DropBeforePlayVoice(FakeVoice):
    def __init__(self) -> None:
        super().__init__()
        self.dropped = asyncio.Event()

    def play(self, audio: str, *, after: object) -> None:
        if not self.dropped.is_set():
            self.connected = False
            self.dropped.set()
        super().play(audio, after=after)


def test_voice_drop_just_before_play_retries_same_track() -> None:
    async def scenario() -> None:
        voice, source = DropBeforePlayVoice(), FakeSource()
        source.release.set()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        playing = asyncio.create_task(Music.play.callback(cog, ctx, url="A"))
        await voice.dropped.wait()
        voice.connected = True
        await asyncio.wait_for(playing, 1)

        assert voice.started == ["A"]
        assert source.build_attempts == 2

    asyncio.run(scenario())


def test_empty_voice_channel_disconnects_and_discards_queue(monkeypatch) -> None:
    import cogs.music_voice as music_module

    monkeypatch.setattr(music_module, "_EMPTY_VOICE_GRACE_SECONDS", 0)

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
        ctx = FakeContext(voice)
        cog._announce_channels[1] = ctx
        member = SimpleNamespace(id=9, guild=voice.guild)
        await cog.on_voice_state_update(member, SimpleNamespace(), SimpleNamespace())
        await asyncio.wait_for(cog._empty_voice_tasks[1], 1)

        assert not voice.connected
        assert cog._queues.for_guild(1) is not old
        assert ctx.messages == ["Leaving the empty voice channel."]

    asyncio.run(scenario())


def test_listener_rejoins_during_grace_period_keeps_queue(monkeypatch) -> None:
    import cogs.music_voice as music_module

    monkeypatch.setattr(music_module, "_EMPTY_VOICE_GRACE_SECONDS", 0.01)

    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSource()
        channel = SimpleNamespace(members=[])
        voice.channel = channel
        bot = SimpleNamespace(
            loop=asyncio.get_running_loop(), user=SimpleNamespace(id=5)
        )
        cog = Music(bot, source, GuildQueueRegistry())
        queue = cog._queues.for_guild(1)
        member = SimpleNamespace(id=9, guild=voice.guild)
        await cog.on_voice_state_update(member, SimpleNamespace(), SimpleNamespace())
        channel.members.append(SimpleNamespace(bot=False))
        await cog.on_voice_state_update(member, SimpleNamespace(), SimpleNamespace())
        await asyncio.sleep(0.02)

        assert voice.connected
        assert cog._queues.for_guild(1) is queue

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


def test_audio_thread_callback_advances_queue() -> None:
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
        cog._queues.for_guild(1).enqueue(track("B"))
        voice.started.clear()
        thread = threading.Thread(target=voice.after, args=(None,))
        thread.start()
        thread.join()
        for _ in range(10):
            if voice.started:
                break
            await asyncio.sleep(0.01)

        assert voice.started == ["B"]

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

        assert [message.description for message in ctx.messages] == [
            "Missing url; see !help play.",
            "Invalid argument: volume must be a number",
        ]
        assert all(message.color == discord.Color.red() for message in ctx.messages)

    asyncio.run(scenario())
