"""Discord-facing music commands. Delegates state to ``services``."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from collections.abc import Awaitable, Callable

import discord
from discord.ext import commands

from cogs.music_commands import MusicCommandExtras
from cogs.music_idle import MusicIdle
from cogs.music_voice import MusicVoiceEvents
from services.guild_queue import GuildQueue, GuildQueueRegistry, LoopMode
from services.loop_control import _break_track_loop_on_failure
from services.track_source import TrackInfo, TrackSource

_LOG_PLAYBACK = logging.getLogger("futaba.playback")
_UNAVAILABLE = "Could not start any track — every entry was unavailable."


class Music(MusicIdle, MusicVoiceEvents, MusicCommandExtras, commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        source: TrackSource,
        queues: GuildQueueRegistry,
        idle_disconnect_seconds: float = 900,
        idle_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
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
        self._empty_voice_tasks: dict[int, asyncio.Task[None]] = {}
        self._voice_removal_tasks: dict[int, asyncio.Task[None]] = {}
        self._prefetch_queries: dict[int, str] = {}
        self._idle_disconnect_seconds = idle_disconnect_seconds
        self._idle_sleep = idle_sleep
        self._idle_tasks: dict[int, asyncio.Task[None]] = {}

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
            await self._send(ctx, "You are not connected to a voice channel!")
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

    async def cog_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        if isinstance(error, commands.MissingRequiredArgument):
            await self._send(
                ctx, f"Missing {error.param.name}; see !help {ctx.command}."
            )
        elif isinstance(error, commands.BadArgument):
            await self._send(ctx, f"Invalid argument: {error}")
        elif isinstance(error, commands.NoPrivateMessage):
            await self._send(ctx, str(error))
        else:
            _LOG_PLAYBACK.error("music command failed", exc_info=error)
            await self._send(ctx, "Music command failed; try again.")

    def _queue_for(self, ctx: commands.Context) -> GuildQueue:
        if ctx.guild is None:
            raise commands.CommandError("Music commands require a server context.")
        self._announce_channels[ctx.guild.id] = ctx.channel
        return self._queues.for_guild(ctx.guild.id)

    async def _announce_skip(
        self, guild_id: int, track: TrackInfo | None, exc: Exception
    ) -> None:
        channel = self._announce_channels.get(guild_id)
        if channel is None or track is None:
            return
        try:
            await self._send(
                channel, f"Skipped **{track.title}** — could not stream it: {exc}"
            )
        except Exception:
            _LOG_PLAYBACK.exception("failed to announce skipped track")

    async def _start_next(
        self, voice_client: discord.VoiceClient, queue: GuildQueue, generation: int
    ) -> TrackInfo | None:
        nxt = queue.advance()
        if nxt is None:
            return None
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
        self._cancel_idle(guild_id)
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
            await self._run_start(voice, queue)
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

    # -- commands ---------------------------------------------------------

    @commands.command(name="play")
    async def play(self, ctx: commands.Context, *, url: str) -> None:
        """Enqueues a URL/search; starts playback if the bot is idle.

        Playlist URLs (``list=...`` or ``/playlist?...``) enqueue up to
        100 videos from the playlist.

        Example: ``!play https://youtu.be/dQw4w9WgXcQ``
        """
        if not await self._ensure_voice(ctx):
            return
        async with ctx.typing():
            infos = await self._probe_input(ctx, url, many=True)
            if infos is not None:
                await self._send(ctx, await self._enqueue_play(ctx, infos))

    async def _probe_input(
        self, ctx: commands.Context, url: str, *, many: bool
    ) -> list[TrackInfo] | None:
        try:
            if many:
                return await self._source.probe_many(
                    url, loop=self.bot.loop, requested_by=str(ctx.author)
                )
            info = await self._source.probe(
                url, loop=self.bot.loop, requested_by=str(ctx.author)
            )
            return [info]
        except Exception as exc:
            await self._send(ctx, f"Could not load track: {exc}")
            return None

    async def _enqueue_play(self, ctx: commands.Context, infos: list[TrackInfo]) -> str:
        guild_id = ctx.guild.id
        async with self._lock_for(guild_id):
            queue = self._queue_for(ctx)
            voice = ctx.voice_client
            if voice is None or not voice.is_connected():
                return "Voice connection ended; retry !play."
            idle = not (voice.is_playing() or voice.is_paused())
            first_position = len(queue.pending) + 1
            for info in infos:
                queue.enqueue(info)
            if idle and guild_id not in self._loading:
                self._loading[guild_id] = queue
                self._cancel_idle(guild_id)
            else:
                self._prefetch_next(guild_id, queue)
                return self._queued_response(infos, first_position)
        return await self._start_enqueued(voice, queue, len(infos))

    async def _start_enqueued(
        self, voice: discord.VoiceClient, queue: GuildQueue, count: int
    ) -> str:
        generation = self._generations.get(voice.guild.id, 0)
        track = await self._run_start(voice, queue)
        if track is None:
            if (
                generation != self._generations.get(voice.guild.id, 0)
                or self._queues.for_guild(voice.guild.id) is not queue
            ):
                return "Playback was stopped."
            if not voice.is_connected() and queue.pending:
                return "Voice connection interrupted; track remains queued."
            return _UNAVAILABLE
        suffix = f" (+{count - 1} more queued)" if count > 1 else ""
        limit = " (first 100 playlist entries checked)" if count == 100 else ""
        return f"Now playing: **{track.title}**{suffix}{limit}"

    @staticmethod
    def _queued_response(infos: list[TrackInfo], position: int) -> str:
        if len(infos) == 1:
            return f"Queued **{infos[0].title}** (position #{position})"
        message = (
            f"Queued {len(infos)} tracks from playlist "
            f"(starting at position #{position})."
        )
        if len(infos) == 100:
            message += " Only the first 100 playlist entries were checked."
        return message

    @commands.command(name="playnext")
    async def playnext(self, ctx: commands.Context, *, url: str) -> None:
        """Inserts a track at the front of the queue."""
        if not await self._ensure_voice(ctx):
            return
        async with ctx.typing():
            infos = await self._probe_input(ctx, url, many=False)
            if infos is not None:
                await self._send(ctx, await self._enqueue_playnext(ctx, infos[0]))

    async def _enqueue_playnext(self, ctx: commands.Context, info: TrackInfo) -> str:
        guild_id = ctx.guild.id
        async with self._lock_for(guild_id):
            queue = self._queue_for(ctx)
            voice = ctx.voice_client
            if voice is None or not voice.is_connected():
                return "Voice connection ended; retry !playnext."
            queue.enqueue_front(info)
            if voice.is_playing() or voice.is_paused() or guild_id in self._loading:
                self._prefetch_next(guild_id, queue)
                return f"Up next: **{info.title}**"
            self._loading[guild_id] = queue
            self._cancel_idle(guild_id)
        generation = self._generations.get(guild_id, 0)
        track = await self._run_start(voice, queue)
        return self._playnext_response(voice, queue, generation, track)

    def _playnext_response(
        self,
        voice: discord.VoiceClient,
        queue: GuildQueue,
        generation: int,
        track: TrackInfo | None,
    ) -> str:
        guild_id = voice.guild.id
        if (
            generation != self._generations.get(guild_id, 0)
            or self._queues.for_guild(guild_id) is not queue
        ):
            return "Playback was stopped."
        if track is None and not voice.is_connected() and queue.pending:
            return "Voice connection interrupted; track remains queued."
        return f"Now playing: **{track.title}**" if track else _UNAVAILABLE

    @commands.command(name="stop")
    async def stop(self, ctx: commands.Context) -> None:
        """Clears the queue and disconnects from voice."""
        voice = ctx.voice_client
        if voice is None:
            await self._send(ctx, "I am not connected to a voice channel.")
            return
        self._generations[ctx.guild.id] = self._generations.get(ctx.guild.id, 0) + 1
        self._cancel_empty_disconnect(ctx.guild.id)
        self._cancel_voice_removal(ctx.guild.id)
        self._cancel_prefetch(ctx.guild.id)
        self._cancel_idle(ctx.guild.id)
        self._loading.pop(ctx.guild.id, None)
        queue = self._queues.for_guild(ctx.guild.id)
        queue.current = None
        queue.clear_pending()
        self._queues.drop(ctx.guild.id)
        await voice.disconnect()
        await self._send(ctx, "Stopped and disconnected.")


async def setup(bot: commands.Bot) -> None:
    from bot import _read_idle_disconnect_seconds

    await bot.add_cog(
        Music(
            bot,
            TrackSource.with_defaults(),
            GuildQueueRegistry(),
            idle_disconnect_seconds=_read_idle_disconnect_seconds(),
        )
    )
