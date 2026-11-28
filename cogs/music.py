"""Discord-facing music commands. Delegates state to ``services``."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import time
from collections.abc import Awaitable, Callable

import discord
from discord.ext import commands

from cogs.music_commands import MusicCommandExtras
from cogs.music_idle import MusicIdle
from cogs.music_play import MusicPlay
from cogs.music_voice import MusicVoiceEvents
from services.guild_queue import GuildQueue, GuildQueueRegistry, LoopMode
from services.loop_control import _break_track_loop_on_failure
from services.playback_clock import PlaybackClock
from services.track_embeds import error as error_card
from services.track_embeds import now_playing
from services.track_source import TrackInfo, TrackSource

_LOG_PLAYBACK = logging.getLogger("futaba.playback")


class Music(MusicPlay, MusicIdle, MusicVoiceEvents, MusicCommandExtras, commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        source: TrackSource,
        queues: GuildQueueRegistry,
        idle_disconnect_seconds: float = 900,
        idle_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.bot = bot
        self._source = source
        self._queues = queues
        # Text channel of the last music command per guild, so auto-advance
        # (which has no ctx) can still report tracks it had to skip.
        self._announce_channels: dict[int, discord.abc.Messageable] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._generations: dict[int, int] = {}
        self._loading: dict[int, GuildQueue] = {}
        self._loading_tracks: dict[int, TrackInfo] = {}
        self._empty_voice_tasks: dict[int, asyncio.Task[None]] = {}
        self._voice_removal_tasks: dict[int, asyncio.Task[None]] = {}
        self._prefetch_queries: dict[int, str] = {}
        self._idle_disconnect_seconds = idle_disconnect_seconds
        self._idle_sleep = idle_sleep
        self._idle_tasks: dict[int, asyncio.Task[None]] = {}
        self._monotonic = monotonic
        self._playback_clocks: dict[int, PlaybackClock] = {}

    def _lock_for(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    def cog_unload(self) -> None:
        for guild_id in list(self._idle_tasks):
            self._cancel_idle(guild_id)
        for task in self._empty_voice_tasks.values():
            task.cancel()
        for task in self._voice_removal_tasks.values():
            task.cancel()
        self._source.close()

    # -- helpers ----------------------------------------------------------

    async def _ensure_voice(self, ctx: commands.Context) -> bool:
        if ctx.voice_client is not None:
            return True
        if ctx.author.voice is None:
            await self._send(
                ctx, error_card("You are not connected to a voice channel!")
            )
            return False
        if ctx.voice_client is None:
            async with self._lock_for(ctx.guild.id):
                if ctx.guild.voice_client is None:
                    await ctx.author.voice.channel.connect()
        return True

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            raise commands.NoPrivateMessage("Music commands require a server.")
        return True

    async def cog_before_invoke(self, ctx: commands.Context) -> None:
        """Remember the channel for later voice lifecycle notices."""
        if ctx.guild is not None:
            self._announce_channels[ctx.guild.id] = ctx.channel
            self._cancel_idle(ctx.guild.id)

    async def cog_after_invoke(self, ctx: commands.Context) -> None:
        if ctx.voice_client is not None:
            self._arm_idle(ctx.voice_client)

    async def cog_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        if isinstance(error, commands.MissingRequiredArgument):
            await self._send(
                ctx, error_card(f"Missing {error.param.name}; see !help {ctx.command}.")
            )
        elif isinstance(error, commands.BadArgument):
            await self._send(ctx, error_card(f"Invalid argument: {error}"))
        elif isinstance(error, commands.NoPrivateMessage):
            await self._send(ctx, error_card(str(error)))
        else:
            _LOG_PLAYBACK.error("music command failed", exc_info=error)
            await self._send(ctx, error_card("Music command failed; try again."))
        if ctx.voice_client is not None:
            self._arm_idle(ctx.voice_client)

    def _queue_for(self, ctx: commands.Context) -> GuildQueue:
        if ctx.guild is None:
            raise commands.CommandError("Music commands require a server context.")
        self._announce_channels[ctx.guild.id] = ctx.channel
        return self._queues.for_guild(ctx.guild.id)

    def _elapsed(self, guild_id: int) -> int:
        clock = self._playback_clocks.get(guild_id)
        return clock.elapsed(self._monotonic()) if clock else 0

    async def _announce_skip(
        self, guild_id: int, track: TrackInfo | None, exc: Exception
    ) -> None:
        channel = self._announce_channels.get(guild_id)
        if channel is None or track is None:
            return
        try:
            await self._send(
                channel,
                error_card(f"Skipped {track.title} — could not stream it: {exc}"),
            )
        except Exception:
            _LOG_PLAYBACK.exception("failed to announce skipped track")

    async def _start_next(
        self, voice_client: discord.VoiceClient, queue: GuildQueue, generation: int
    ) -> TrackInfo | None:
        nxt = queue.advance()
        if nxt is None:
            return None
        self._loading_tracks[voice_client.guild.id] = nxt
        audio = await self._source.build_audio(
            nxt.query, loop=self.bot.loop, volume=queue.volume
        )
        if queue.current is not nxt:
            if hasattr(audio, "cleanup"):
                audio.cleanup()
            return None
        if not await self._wait_for_audio_connection(voice_client, queue, nxt, audio):
            return None
        if not self._audio_ready(voice_client, queue, generation, audio):
            return None
        self._play_audio(voice_client, queue, audio)
        self._prefetch_next(voice_client.guild.id, queue)
        return nxt

    async def _wait_for_audio_connection(
        self,
        voice: discord.VoiceClient,
        queue: GuildQueue,
        track: TrackInfo,
        audio: discord.AudioSource,
    ) -> bool:
        if voice.is_connected() or await self._wait_for_connection(voice, queue):
            return True
        if self._queues.for_guild(voice.guild.id) is queue:
            queue.current = None
            queue.enqueue_front(track)
        if hasattr(audio, "cleanup"):
            audio.cleanup()
        return False

    def _play_audio(
        self,
        voice: discord.VoiceClient,
        queue: GuildQueue,
        audio: discord.AudioSource,
    ) -> None:
        self._cancel_idle(voice.guild.id)
        try:
            voice.play(
                audio,
                after=lambda err: self._on_track_end(voice, queue, err),
            )
            self._playback_clocks[voice.guild.id] = PlaybackClock(self._monotonic())
        except Exception:
            if hasattr(audio, "cleanup"):
                audio.cleanup()
            raise

    def _audio_ready(
        self,
        voice_client: discord.VoiceClient,
        queue: GuildQueue,
        generation: int,
        audio: discord.AudioSource,
    ) -> bool:
        if (
            generation != self._generations.get(voice_client.guild.id, 0)
            or not voice_client.is_connected()
            or self._queues.for_guild(voice_client.guild.id) is not queue
        ):
            if hasattr(audio, "cleanup"):
                audio.cleanup()
            return False
        if isinstance(audio, discord.PCMVolumeTransformer):
            audio.volume = queue.volume
        return True

    def _prefetch_next(self, guild_id: int, queue: GuildQueue) -> None:
        if queue.loop_mode is LoopMode.TRACK and queue.current:
            query = queue.current.query
        elif queue.pending:
            query = queue.pending[0].query
        elif queue.loop_mode is LoopMode.QUEUE and queue.current:
            query = queue.current.query
        else:
            self._cancel_prefetch(guild_id)
            return
        if self._prefetch_queries.get(guild_id) != query:
            self._cancel_prefetch(guild_id)
        self._prefetch_queries[guild_id] = query
        self._source.prefetch(query, loop=self.bot.loop, guild_id=guild_id)

    def _cancel_prefetch(self, guild_id: int) -> None:
        query = self._prefetch_queries.pop(guild_id, None)
        if query is not None:
            self._source.cancel_prefetch(query, guild_id=guild_id)

    def _on_track_end(
        self,
        voice_client: discord.VoiceClient,
        queue: GuildQueue,
        err: Exception | None,
    ) -> None:
        # Runs on a discord.py audio thread, NOT the asyncio loop, so we
        # bounce the advance back onto the loop with run_coroutine_threadsafe.
        if err is not None:
            _LOG_PLAYBACK.error("playback error: %s", err)
        future = asyncio.run_coroutine_threadsafe(
            self._advance_after_finish(voice_client, queue, err), self.bot.loop
        )
        future.add_done_callback(self._log_advance_error)

    @staticmethod
    def _log_advance_error(future: concurrent.futures.Future[None]) -> None:
        try:
            future.result()
        except Exception:
            _LOG_PLAYBACK.exception("automatic queue advance failed")

    async def _start_next_playable(
        self, voice_client: discord.VoiceClient, queue: GuildQueue
    ) -> TrackInfo | None:
        """Iterate over failures so a broken playlist cannot grow the call stack."""
        guild_id = voice_client.guild.id
        generation = self._generations.get(guild_id, 0)
        while voice_client.is_connected():
            if not self._playback_still_current(guild_id, queue, generation):
                return None
            try:
                started = await self._start_next(voice_client, queue, generation)
                if started is not None or not queue.pending:
                    return started
                await asyncio.sleep(0)
            except Exception as exc:
                if not await self._handle_start_failure(
                    voice_client, queue, generation, exc
                ):
                    return None
        return None

    def _playback_still_current(
        self, guild_id: int, queue: GuildQueue, generation: int
    ) -> bool:
        return (
            generation == self._generations.get(guild_id, 0)
            and self._queues.for_guild(guild_id) is queue
        )

    async def _handle_start_failure(
        self,
        voice: discord.VoiceClient,
        queue: GuildQueue,
        generation: int,
        exc: Exception,
    ) -> bool:
        guild_id = voice.guild.id
        if generation != self._generations.get(guild_id, 0):
            return False
        if self._queues.for_guild(guild_id) is not queue:
            return False
        if not voice.is_connected():
            return await self._retry_after_disconnect(voice, queue)
        _LOG_PLAYBACK.error("failed to start next track: %s", exc)
        await self._announce_skip(guild_id, queue.current, exc)
        queue.current = None
        _break_track_loop_on_failure(queue)
        await asyncio.sleep(0)
        return True

    async def _retry_after_disconnect(
        self, voice: discord.VoiceClient, queue: GuildQueue
    ) -> bool:
        failed = queue.current
        queue.current = None
        if failed is not None:
            queue.enqueue_front(failed)
        return await self._wait_for_connection(voice, queue)

    async def _run_start(
        self, voice: discord.VoiceClient, queue: GuildQueue
    ) -> TrackInfo | None:
        try:
            return await self._start_next_playable(voice, queue)
        finally:
            guild_id = voice.guild.id
            if self._loading.get(guild_id) is queue:
                self._loading.pop(guild_id, None)
                self._loading_tracks.pop(guild_id, None)
            self._arm_idle(voice)

    async def _advance_after_finish(
        self,
        voice_client: discord.VoiceClient,
        queue: GuildQueue,
        err: Exception | None = None,
    ) -> None:
        guild_id = voice_client.guild.id
        if not await self._wait_for_connection(voice_client, queue):
            return
        async with self._lock_for(guild_id):
            claimed, failed = self._claim_advance(voice_client, queue, err)
        if claimed:
            await self._finish_after_claim(voice_client, queue, failed, err)

    def _claim_advance(
        self,
        voice: discord.VoiceClient,
        queue: GuildQueue,
        err: Exception | None,
    ) -> tuple[bool, TrackInfo | None]:
        guild_id = voice.guild.id
        if self._queues.for_guild(guild_id) is not queue:
            return False, None
        if voice.is_playing() or voice.is_paused() or guild_id in self._loading:
            return False, None
        self._loading[guild_id] = queue
        self._loading_tracks.pop(guild_id, None)
        self._cancel_idle(guild_id)
        self._playback_clocks.pop(guild_id, None)
        failed = queue.current if err is not None else None
        if err is not None:
            queue.current = None
        return True, failed

    async def _finish_after_claim(
        self,
        voice: discord.VoiceClient,
        queue: GuildQueue,
        failed: TrackInfo | None,
        err: Exception | None,
    ) -> None:
        guild_id = voice.guild.id
        if failed is not None and err is not None:
            await self._announce_skip(guild_id, failed, err)
        if await self._wait_for_connection(voice, queue):
            started = await self._run_start(voice, queue)
            channel = self._announce_channels.get(guild_id)
            if started is not None and channel is not None:
                await self._send(channel, now_playing(started, self._elapsed(guild_id)))
        elif self._loading.get(guild_id) is queue:
            self._loading.pop(guild_id, None)

    async def _wait_for_connection(
        self, voice_client: discord.VoiceClient, queue: GuildQueue
    ) -> bool:
        if voice_client.is_connected():
            return True
        timeout = max(5.0, float(getattr(voice_client, "timeout", 30.0)))
        for _ in range(int(timeout * 2)):
            if self._queues.for_guild(voice_client.guild.id) is not queue:
                return False
            await asyncio.sleep(0.5)
            if voice_client.is_connected():
                return True
        return False


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(
        Music(
            bot,
            TrackSource.with_defaults(),
            GuildQueueRegistry(),
            idle_disconnect_seconds=float(getattr(bot, "idle_disconnect_seconds", 900)),
        )
    )
