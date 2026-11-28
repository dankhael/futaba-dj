"""Simple music commands inherited by the playback cog."""

from __future__ import annotations

import discord
from discord.ext import commands

from services.guild_queue import LoopMode
from services.loop_control import _resolve_loop_mode
from services.track_embeds import error, now_playing, queue_page, status


class MusicCommandExtras:
    @staticmethod
    async def _send(
        target: commands.Context | discord.abc.Messageable,
        message: str | discord.Embed,
    ) -> None:
        if isinstance(message, discord.Embed):
            await target.send(embed=message)
            return
        if message.startswith(
            (
                "Could not",
                "Cannot",
                "Invalid",
                "Missing",
                "Music command failed",
                "Volume must",
                "Nothing",
                "You are not",
                "I am not",
                "Voice connection",
                "Playback was stopped",
                "unknown loop",
            )
        ):
            await target.send(embed=error(message))
            return
        await target.send(message[:1999] + "…" if len(message) > 2000 else message)

    @commands.command(name="join")
    async def join(self, ctx: commands.Context) -> None:
        """Joins the voice channel of the command caller."""
        if ctx.author.voice is None:
            await self._send(ctx, "You are not connected to a voice channel!")
            return
        channel = ctx.author.voice.channel
        if ctx.voice_client is not None:
            if ctx.voice_client.channel == channel:
                await self._send(ctx, f"Already in {channel}")
                return
            await ctx.voice_client.move_to(channel)
        else:
            await channel.connect()
        if ctx.guild.voice_client is not None:
            self._arm_idle(ctx.guild.voice_client)
        await self._send(ctx, f"Joined {channel}")

    @commands.command(name="skip", aliases=["next"])
    async def skip(self, ctx: commands.Context) -> None:
        """Stops the current track; queue advances automatically."""
        voice = ctx.voice_client
        if voice is None:
            await self._send(ctx, "Nothing is playing.")
            return
        if not (voice.is_playing() or voice.is_paused()):
            if ctx.guild.id in self._loading:
                await self._skip_loading(ctx)
                return
            await self._send(ctx, "Nothing is playing.")
            return
        # `stop()` triggers the `after=` callback, which advances the queue.
        # Suppress one-shot loop so skip actually moves on.
        queue = self._queue_for(ctx)
        skipped = queue.current
        if queue.loop_mode is LoopMode.TRACK:
            queue.current = None
        voice.stop()
        await self._send(ctx, status("Skipped", skipped.title if skipped else ""))

    async def _skip_loading(self, ctx: commands.Context) -> None:
        queue = self._queue_for(ctx)
        if queue.current is not None:
            queue.current = None
        elif queue.pending:
            queue.pending.popleft()
        self._prefetch_next(ctx.guild.id, queue)
        await self._send(ctx, status("Skipped"))

    @commands.command(name="pause")
    async def pause(self, ctx: commands.Context) -> None:
        voice = ctx.voice_client
        if voice is None or not voice.is_playing():
            await self._send(ctx, "Nothing is playing.")
            return
        voice.pause()
        clock = self._playback_clocks.get(ctx.guild.id)
        if clock is not None:
            clock.pause(self._monotonic())
        self._arm_idle(voice)
        await self._send(ctx, "Paused.")

    @commands.command(name="resume")
    async def resume(self, ctx: commands.Context) -> None:
        voice = ctx.voice_client
        if voice is None or not voice.is_paused():
            await self._send(ctx, "Nothing is paused.")
            return
        voice.resume()
        clock = self._playback_clocks.get(ctx.guild.id)
        if clock is not None:
            clock.resume(self._monotonic())
        self._cancel_idle(ctx.guild.id)
        await self._send(ctx, "Resumed.")

    @commands.command(name="queue", aliases=["q"])
    async def show_queue(self, ctx: commands.Context, page: int = 1) -> None:
        queue = self._queue_for(ctx)
        await self._send(ctx, queue_page(queue.current, queue.upcoming(), page))

    @commands.command(name="nowplaying", aliases=["np"])
    async def nowplaying(self, ctx: commands.Context) -> None:
        queue = self._queue_for(ctx)
        if queue.current is None:
            await self._send(ctx, "Nothing is playing.")
            return
        await self._send(ctx, now_playing(queue.current, self._elapsed(ctx.guild.id)))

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
            await self._send(ctx, f"Cannot remove: {exc}")
            return
        self._prefetch_next(ctx.guild.id, queue)
        await self._send(ctx, status("Removed", removed.title))

    @commands.command(name="clear")
    async def clear(self, ctx: commands.Context) -> None:
        """Clears pending tracks; current track keeps playing."""
        queue = self._queue_for(ctx)
        cleared = queue.clear_pending()
        self._prefetch_next(ctx.guild.id, queue)
        await self._send(ctx, f"Cleared {cleared} track(s) from the queue.")

    @commands.command(name="shuffle")
    async def shuffle(self, ctx: commands.Context) -> None:
        queue = self._queue_for(ctx)
        queue.shuffle()
        self._prefetch_next(ctx.guild.id, queue)
        await self._send(ctx, "Queue shuffled.")

    @commands.command(name="loop")
    async def loop(self, ctx: commands.Context, mode: str = "toggle") -> None:
        """Sets loop mode. Modes: off, track, queue, toggle (cycles)."""
        queue = self._queue_for(ctx)
        try:
            queue.loop_mode = _resolve_loop_mode(queue.loop_mode, mode)
        except ValueError as exc:
            await self._send(ctx, str(exc))
            return
        self._prefetch_next(ctx.guild.id, queue)
        await self._send(ctx, status("Loop mode", queue.loop_mode.value))

    @commands.command(name="volume", aliases=["vol"])
    async def volume(self, ctx: commands.Context, level: int) -> None:
        """Sets playback volume in percent (0..200)."""
        if level < 0 or level > 200:
            await self._send(ctx, f"Volume must be 0..200; got {level}")
            return
        queue = self._queue_for(ctx)
        queue.set_volume(level / 100)
        voice = ctx.voice_client
        if voice is not None and isinstance(voice.source, discord.PCMVolumeTransformer):
            voice.source.volume = queue.volume
        await self._send(ctx, status("Volume", f"{level}%"))
