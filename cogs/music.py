"""Discord-facing music commands. Delegates state to ``services``."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging

import discord
from discord.ext import commands

from services.guild_queue import GuildQueue, GuildQueueRegistry, LoopMode
from services.loop_control import _break_track_loop_on_failure, _resolve_loop_mode
from services.track_source import TrackInfo, TrackSource

_LOG_PLAYBACK = logging.getLogger("futaba.playback")
_UNAVAILABLE = "Could not start any track — every entry was unavailable."


class Music(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        source: TrackSource,
        queues: GuildQueueRegistry,
    ) -> None:
        self.bot = bot
        self._source = source
        self._queues = queues
        # Text channel of the last music command per guild, so auto-advance
        # (which has no ctx) can still report tracks it had to skip.
        self._announce_channels: dict[int, discord.abc.Messageable] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._generations: dict[int, int] = {}

    def _lock_for(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    def cog_unload(self) -> None:
        self._source.close()

    # -- helpers ----------------------------------------------------------

    async def _ensure_voice(self, ctx: commands.Context) -> bool:
        if ctx.voice_client is not None:
            return True
        if ctx.author.voice is None:
            await ctx.send("You are not connected to a voice channel!")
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
            await ctx.send(f"Missing {error.param.name}; see !help {ctx.command}.")
        elif isinstance(error, commands.BadArgument):
            await ctx.send(f"Invalid argument: {error}")
        elif isinstance(error, commands.NoPrivateMessage):
            await ctx.send(str(error))
        else:
            _LOG_PLAYBACK.error("music command failed", exc_info=error)
            await ctx.send("Music command failed; try again.")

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
            await channel.send(
                f"Skipped **{track.title}** — could not stream it: {exc}"
            )
        except Exception:
            _LOG_PLAYBACK.exception("failed to announce skipped track")

    async def _start_next(
        self, voice_client: discord.VoiceClient, queue: GuildQueue
    ) -> TrackInfo | None:
        nxt = queue.advance()
        if nxt is None:
            return None
        generation = self._generations.get(voice_client.guild.id, 0)
        audio = await self._source.build_audio(
            nxt.query, loop=self.bot.loop, volume=queue.volume
        )
        if not self._audio_ready(voice_client, queue, generation, audio):
            return None
        voice_client.play(
            audio,
            after=lambda err: self._on_track_end(voice_client, queue, err),
        )
        self._prefetch_next(queue)
        return nxt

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

    def _prefetch_next(self, queue: GuildQueue) -> None:
        if queue.pending:
            query = queue.pending[0].query
        elif queue.loop_mode in (LoopMode.TRACK, LoopMode.QUEUE) and queue.current:
            query = queue.current.query
        else:
            return
        self._source.prefetch(query, loop=self.bot.loop)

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
        """Start the next track, skipping any that fail to load.

        Returns the track that actually started, or ``None`` when the
        queue is exhausted. Loops (not recurses) so a streak of broken
        tracks — common with playlists containing private/deleted videos —
        can't blow the stack.
        """
        while voice_client.is_connected():
            try:
                return await self._start_next(voice_client, queue)
            except Exception as exc:
                _LOG_PLAYBACK.error("failed to start next track: %s", exc)
                await self._announce_skip(voice_client.guild.id, queue.current, exc)
                queue.current = None
                _break_track_loop_on_failure(queue)
                continue
        return None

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
            if self._queues.for_guild(guild_id) is not queue:
                return
            if voice_client.is_playing() or voice_client.is_paused():
                return
            if err is not None:
                failed = queue.current
                queue.current = None
                await self._announce_skip(guild_id, failed, err)
            if voice_client.is_connected():
                await self._start_next_playable(voice_client, queue)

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

    @commands.command(name="join")
    async def join(self, ctx: commands.Context) -> None:
        """Joins the voice channel of the command caller."""
        if ctx.author.voice is None:
            await ctx.send("You are not connected to a voice channel!")
            return
        channel = ctx.author.voice.channel
        if ctx.voice_client is not None:
            if ctx.voice_client.channel == channel:
                await ctx.send(f"Already in {channel}")
                return
            await ctx.voice_client.move_to(channel)
        else:
            await channel.connect()
        await ctx.send(f"Joined {channel}")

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
                await ctx.send(await self._enqueue_play(ctx, infos))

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
            await ctx.send(f"Could not load track: {exc}")
            return None

    async def _enqueue_play(self, ctx: commands.Context, infos: list[TrackInfo]) -> str:
        async with self._lock_for(ctx.guild.id):
            queue = self._queue_for(ctx)
            voice = ctx.voice_client
            if voice is None or not voice.is_connected():
                return "Voice connection ended; retry !play."
            idle = not (voice.is_playing() or voice.is_paused())
            first_position = len(queue.pending) + 1
            for info in infos:
                queue.enqueue(info)
            if idle:
                return await self._start_enqueued(voice, queue, len(infos))
            self._prefetch_next(queue)
            return self._queued_response(infos, first_position)

    async def _start_enqueued(
        self, voice: discord.VoiceClient, queue: GuildQueue, count: int
    ) -> str:
        generation = self._generations.get(voice.guild.id, 0)
        track = await self._start_next_playable(voice, queue)
        if track is None:
            if generation != self._generations.get(voice.guild.id, 0):
                return "Playback was stopped."
            return _UNAVAILABLE
        suffix = f" (+{count - 1} more queued)" if count > 1 else ""
        return f"Now playing: **{track.title}**{suffix}"

    @staticmethod
    def _queued_response(infos: list[TrackInfo], position: int) -> str:
        if len(infos) == 1:
            return f"Queued **{infos[0].title}** (position #{position})"
        return (
            f"Queued {len(infos)} tracks from playlist "
            f"(starting at position #{position})."
        )

    @commands.command(name="playnext")
    async def playnext(self, ctx: commands.Context, *, url: str) -> None:
        """Inserts a track at the front of the queue."""
        if not await self._ensure_voice(ctx):
            return
        async with ctx.typing():
            infos = await self._probe_input(ctx, url, many=False)
            if infos is not None:
                await ctx.send(await self._enqueue_playnext(ctx, infos[0]))

    async def _enqueue_playnext(self, ctx: commands.Context, info: TrackInfo) -> str:
        async with self._lock_for(ctx.guild.id):
            queue = self._queue_for(ctx)
            voice = ctx.voice_client
            if voice is None or not voice.is_connected():
                return "Voice connection ended; retry !playnext."
            queue.enqueue_front(info)
            if not voice.is_playing() and not voice.is_paused():
                generation = self._generations.get(voice.guild.id, 0)
                track = await self._start_next_playable(voice, queue)
                if generation != self._generations.get(voice.guild.id, 0):
                    return "Playback was stopped."
                return f"Now playing: **{track.title}**" if track else _UNAVAILABLE
            self._prefetch_next(queue)
            return f"Up next: **{info.title}**"

    @commands.command(name="skip", aliases=["next"])
    async def skip(self, ctx: commands.Context) -> None:
        """Stops the current track; queue advances automatically."""
        voice = ctx.voice_client
        if voice is None or not (voice.is_playing() or voice.is_paused()):
            await ctx.send("Nothing is playing.")
            return
        # `stop()` triggers the `after=` callback, which advances the queue.
        # Suppress one-shot loop so skip actually moves on.
        queue = self._queue_for(ctx)
        if queue.loop_mode is LoopMode.TRACK:
            queue.current = None
        voice.stop()
        await ctx.send("Skipped.")

    @commands.command(name="pause")
    async def pause(self, ctx: commands.Context) -> None:
        voice = ctx.voice_client
        if voice is None or not voice.is_playing():
            await ctx.send("Nothing is playing.")
            return
        voice.pause()
        await ctx.send("Paused.")

    @commands.command(name="resume")
    async def resume(self, ctx: commands.Context) -> None:
        voice = ctx.voice_client
        if voice is None or not voice.is_paused():
            await ctx.send("Nothing is paused.")
            return
        voice.resume()
        await ctx.send("Resumed.")

    @commands.command(name="stop")
    async def stop(self, ctx: commands.Context) -> None:
        """Clears the queue and disconnects from voice."""
        voice = ctx.voice_client
        if voice is None:
            await ctx.send("I am not connected to a voice channel.")
            return
        self._generations[ctx.guild.id] = self._generations.get(ctx.guild.id, 0) + 1
        async with self._lock_for(ctx.guild.id):
            queue = self._queues.for_guild(ctx.guild.id)
            queue.current = None
            queue.clear_pending()
            self._queues.drop(ctx.guild.id)
            await voice.disconnect()
        await ctx.send("Stopped and disconnected.")

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild_id = member.guild.id
        if self.bot.user is not None and member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                self._generations[guild_id] = self._generations.get(guild_id, 0) + 1
                self._queues.drop(guild_id)
            return
        voice = member.guild.voice_client
        if voice is None or voice.channel is None:
            return
        if any(not listener.bot for listener in voice.channel.members):
            return
        self._generations[guild_id] = self._generations.get(guild_id, 0) + 1
        self._queues.drop(guild_id)
        await voice.disconnect()

    @commands.command(name="queue", aliases=["q"])
    async def show_queue(self, ctx: commands.Context) -> None:
        queue = self._queue_for(ctx)
        lines: list[str] = []
        if queue.current is not None:
            lines.append(f"**Now:** {queue.current.title}")
        upcoming = queue.upcoming()
        if upcoming:
            lines.append("**Up next:**")
            for i, track in enumerate(upcoming[:20], start=1):
                lines.append(f"`{i}.` {track.title}")
            if len(upcoming) > 20:
                lines.append(f"…and {len(upcoming) - 20} more")
        elif queue.current is None:
            lines.append("_Queue is empty._")
        if queue.loop_mode is not LoopMode.OFF:
            lines.append(f"_Loop mode: {queue.loop_mode.value}_")
        message = "\n".join(lines)
        if len(message) > 2000:
            message = message[:1997] + "…"
        await ctx.send(message)

    @commands.command(name="nowplaying", aliases=["np"])
    async def nowplaying(self, ctx: commands.Context) -> None:
        queue = self._queue_for(ctx)
        if queue.current is None:
            await ctx.send("Nothing is playing.")
            return
        track = queue.current
        duration = (
            f" ({track.duration_seconds // 60}:{track.duration_seconds % 60:02d})"
            if track.duration_seconds > 0
            else ""
        )
        requester = (
            f" — requested by {track.requested_by}" if track.requested_by else ""
        )
        await ctx.send(f"Now playing: **{track.title}**{duration}{requester}"[:2000])

    @commands.command(name="remove", aliases=["rm"])
    async def remove(self, ctx: commands.Context, position: str) -> None:
        """Removes a track. Pass a 1-based position or ``last``."""
        queue = self._queue_for(ctx)
        try:
            if position.lower() == "last":
                removed = queue.remove_last()
            else:
                removed = queue.remove_at(int(position))
        except (ValueError, IndexError) as exc:
            await ctx.send(f"Cannot remove: {exc}")
            return
        await ctx.send(f"Removed **{removed.title}**.")

    @commands.command(name="clear")
    async def clear(self, ctx: commands.Context) -> None:
        """Clears pending tracks; current track keeps playing."""
        queue = self._queue_for(ctx)
        cleared = queue.clear_pending()
        await ctx.send(f"Cleared {cleared} track(s) from the queue.")

    @commands.command(name="shuffle")
    async def shuffle(self, ctx: commands.Context) -> None:
        queue = self._queue_for(ctx)
        queue.shuffle()
        await ctx.send("Queue shuffled.")

    @commands.command(name="loop")
    async def loop(self, ctx: commands.Context, mode: str = "toggle") -> None:
        """Sets loop mode. Modes: off, track, queue, toggle (cycles)."""
        queue = self._queue_for(ctx)
        try:
            queue.loop_mode = _resolve_loop_mode(queue.loop_mode, mode)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        await ctx.send(f"Loop mode: {queue.loop_mode.value}")

    @commands.command(name="volume", aliases=["vol"])
    async def volume(self, ctx: commands.Context, level: int) -> None:
        """Sets playback volume in percent (0..200)."""
        if level < 0 or level > 200:
            await ctx.send(f"Volume must be 0..200; got {level}")
            return
        queue = self._queue_for(ctx)
        queue.set_volume(level / 100)
        voice = ctx.voice_client
        if voice is not None and isinstance(voice.source, discord.PCMVolumeTransformer):
            voice.source.volume = queue.volume
        await ctx.send(f"Volume set to {level}%.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Music(bot, TrackSource.with_defaults(), GuildQueueRegistry()))
