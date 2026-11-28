"""Music commands use the pure cards with real queue positions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
from test_music_playback import FakeContext, FakeSource, FakeVoice

from cogs.music import Music
from services.guild_queue import GuildQueueRegistry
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

    asyncio.run(scenario())
