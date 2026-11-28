"""Music commands use the pure cards with real queue positions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
from test_music_playback import FakeContext, FakeSource, FakeVoice

from cogs.music import Music
from services.guild_queue import GuildQueueRegistry, LoopMode
from services.track_types import TrackInfo


class FakeTime:
    now = 100.0

    def __call__(self) -> float:
        return self.now


class FakeTimedSource(FakeSource):
    async def probe_many(self, query: str, **_kwargs: object) -> list[TrackInfo]:
        return [await self.probe(query)]

    async def probe(self, query: str, **_kwargs: object) -> TrackInfo:
        return TrackInfo(query, query, 120, f"https://example.com/{query}", "alice")


class FakePausableVoice(FakeVoice):
    def __init__(self) -> None:
        super().__init__()
        self.paused = False

    def is_playing(self) -> bool:
        return super().is_playing() and not self.paused

    def is_paused(self) -> bool:
        return self.paused

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False


class FakeSlowProbeSource(FakeTimedSource):
    def __init__(self) -> None:
        super().__init__()
        self.probing = asyncio.Event()
        self.release_probe = asyncio.Event()

    async def probe_many(self, query: str, **_kwargs: object) -> list[TrackInfo]:
        self.probing.set()
        await self.release_probe.wait()
        return await super().probe_many(query)


def test_play_queue_card_has_eta_positions_and_avatar() -> None:
    async def scenario() -> None:
        voice, source, clock = FakeVoice(), FakeTimedSource(), FakeTime()
        source.release.set()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
            monotonic=clock,
        )
        ctx = FakeContext(voice)
        ctx.author.display_avatar = SimpleNamespace(url="https://example.com/avatar")
        await Music.play.callback(cog, ctx, url="first")
        clock.now = 130
        await Music.play.callback(cog, ctx, url="second")
        card = ctx.messages[-1]
        assert isinstance(card, discord.Embed)
        assert card.title == "Added Track"
        assert [field.value for field in card.fields] == ["2:00", "1:30", "#1", "#2"]
        assert card.footer.icon_url == "https://example.com/avatar"

    asyncio.run(scenario())


def test_playnext_precedes_pending_and_queue_has_page() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeTimedSource()
        source.release.set()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        await Music.play.callback(cog, ctx, url="first")
        await Music.play.callback(cog, ctx, url="second")
        await Music.playnext.callback(cog, ctx, url="urgent")
        card = ctx.messages[-1]
        assert isinstance(card, discord.Embed)
        assert card.title == "Added Track"
        assert [field.value for field in card.fields][-2:] == ["#1", "#2"]
        await Music.show_queue.callback(cog, ctx)
        assert "urgent" in ctx.messages[-1].description

    asyncio.run(scenario())


def test_playnext_starts_with_duration_card() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeTimedSource()
        source.release.set()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        await Music.playnext.callback(cog, ctx, url="urgent")
        assert ctx.messages[-1].title == "Now Playing"
        assert [(field.name, field.value) for field in ctx.messages[-1].fields] == [
            ("Duration", "2:00")
        ]

    asyncio.run(scenario())


def test_pause_freezes_now_playing_progress_until_resume() -> None:
    async def scenario() -> None:
        voice, source, clock = FakePausableVoice(), FakeTimedSource(), FakeTime()
        source.release.set()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
            monotonic=clock,
        )
        ctx = FakeContext(voice)
        await Music.play.callback(cog, ctx, url="song")
        assert [(field.name, field.value) for field in ctx.messages[-1].fields] == [
            ("Duration", "2:00")
        ]
        clock.now = 130
        await Music.pause.callback(cog, ctx)
        clock.now = 180
        await Music.nowplaying.callback(cog, ctx)
        assert "0:30 / 2:00" in ctx.messages[-1].fields[0].value
        await Music.resume.callback(cog, ctx)
        clock.now = 190
        await Music.nowplaying.callback(cog, ctx)
        assert "0:40 / 2:00" in ctx.messages[-1].fields[0].value

    asyncio.run(scenario())


def test_auto_advance_announces_now_playing_card() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeTimedSource()
        source.release.set()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        await Music.play.callback(cog, ctx, url="first")
        await Music.play.callback(cog, ctx, url="second")
        voice.started.clear()
        await cog._advance_after_finish(voice, cog._queues.for_guild(1))
        card = ctx.messages[-1]
        assert isinstance(card, discord.Embed)
        assert card.title == "Now Playing"
        assert "second" in card.description
        assert [(field.name, field.value) for field in card.fields] == [
            ("Duration", "2:00")
        ]

    asyncio.run(scenario())


def test_queued_eta_excludes_finished_track_while_advancing() -> None:
    async def scenario() -> None:
        voice, clock = FakeVoice(), FakeTime()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            FakeTimedSource(),
            GuildQueueRegistry(),
            monotonic=clock,
        )
        queue = cog._queues.for_guild(1)
        old = TrackInfo("old", "old", 120, "old", "alice")
        added = TrackInfo("next", "next", 120, "next", "alice")
        queue.current = old
        queue.enqueue(added)
        cog._loading[1] = queue
        card = cog._queued_card(voice, queue, added)
        assert card.fields[1].value == "0:00"
        assert card.fields[3].value == "#1"

        queue.current = TrackInfo("loading", "loading", 120, "loading", "alice")
        cog._loading_tracks[1] = queue.current
        card = cog._queued_card(voice, queue, added)
        assert card.fields[1].value == "2:00"

    asyncio.run(scenario())


def test_queued_eta_unknown_when_current_track_loops() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeTimedSource()
        source.release.set()
        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
        )
        ctx = FakeContext(voice)
        await Music.play.callback(cog, ctx, url="first")
        cog._queues.for_guild(1).loop_mode = LoopMode.TRACK
        await Music.play.callback(cog, ctx, url="second")
        assert ctx.messages[-1].fields[1].value == "unknown"
        await Music.show_queue.callback(cog, ctx)
        assert (
            next(
                field.value for field in ctx.messages[-1].fields if field.name == "Loop"
            )
            == "track"
        )

    asyncio.run(scenario())


def test_play_cancels_idle_timer_before_slow_probe() -> None:
    async def scenario() -> None:
        voice, source = FakeVoice(), FakeSlowProbeSource()
        source.release.set()
        idle_expired = asyncio.Event()

        async def idle_sleep(_seconds: float) -> None:
            await idle_expired.wait()

        cog = Music(
            SimpleNamespace(loop=asyncio.get_running_loop()),
            source,
            GuildQueueRegistry(),
            idle_sleep=idle_sleep,
        )
        ctx = FakeContext(voice)
        cog._arm_idle(voice)
        timer = cog._idle_tasks[1]
        await cog.cog_before_invoke(ctx)
        playing = asyncio.create_task(Music.play.callback(cog, ctx, url="song"))
        await source.probing.wait()
        idle_expired.set()
        await asyncio.sleep(0)
        assert timer.cancelled()
        assert voice.connected
        source.release_probe.set()
        await playing
        assert voice.started == ["song"]

    asyncio.run(scenario())
