"""Play and stop commands inherited by the Music cog."""

from __future__ import annotations

from dataclasses import replace

import discord
from discord.ext import commands

from services.guild_queue import GuildQueue, LoopMode
from services.help_catalog import PLAYBACK, VOICE_SETTINGS
from services.track_embeds import (
    added_track,
    error,
    playlist_added,
    status,
    track_started,
    wait_seconds,
)
from services.track_types import TrackInfo

_UNAVAILABLE = "Could not start any track — every entry was unavailable."


class MusicPlay:
    # -- commands ---------------------------------------------------------

    @commands.command(
        name="play",
        extras={
            "category": PLAYBACK.name,
            "examples": [
                "!play https://youtu.be/dQw4w9WgXcQ",
                "!play never gonna give you up",
            ],
        },
    )
    async def play(self, ctx: commands.Context, *, url: str) -> None:
        """Enqueues a URL/search; starts playback if the bot is idle.

        Playlist URLs (``list=...`` or ``/playlist?...``) enqueue up to
        100 videos from the playlist.

        """
        if not await self._ensure_voice(ctx):
            return
        async with ctx.typing():
            infos = await self._probe_input(ctx, url, many=True)
            if infos is not None:
                for card in await self._enqueue_play(ctx, infos):
                    await self._send(ctx, card)

    async def _probe_input(
        self, ctx: commands.Context, url: str, *, many: bool
    ) -> list[TrackInfo] | None:
        try:
            if many:
                infos = await self._source.probe_many(
                    url, loop=self.bot.loop, requested_by=str(ctx.author)
                )
            else:
                infos = [
                    await self._source.probe(
                        url, loop=self.bot.loop, requested_by=str(ctx.author)
                    )
                ]
            avatar = getattr(getattr(ctx.author, "display_avatar", None), "url", "")
            return [replace(info, requester_avatar_url=str(avatar)) for info in infos]
        except Exception as exc:
            await self._send(ctx, error(f"Could not load track: {exc}"))
            return None

    async def _enqueue_play(
        self, ctx: commands.Context, infos: list[TrackInfo]
    ) -> list[discord.Embed]:
        guild_id = ctx.guild.id
        async with self._lock_for(guild_id):
            queue = self._queue_for(ctx)
            voice = ctx.voice_client
            if voice is None or not voice.is_connected():
                return [error("Voice connection ended; retry !play.")]
            idle = not (voice.is_playing() or voice.is_paused())
            first_position = len(queue.pending) + 1
            for info in infos:
                queue.enqueue(info)
            if idle and guild_id not in self._loading:
                self._loading[guild_id] = queue
                self._cancel_idle(guild_id)
            else:
                self._prefetch_next(guild_id, queue)
                if len(infos) > 1:
                    return [playlist_added(infos, first_position)]
                return [self._queued_card(voice, queue, infos[0])]
        return await self._start_enqueued(voice, queue, infos, first_position)

    def _queued_card(
        self, voice: discord.VoiceClient, queue: GuildQueue, track: TrackInfo
    ) -> discord.Embed:
        upcoming = queue.upcoming()
        position = next(i for i, item in enumerate(upcoming, 1) if item is track)
        playing = voice.is_playing() or voice.is_paused()
        loading = (
            queue.current is not None
            and self._loading_tracks.get(voice.guild.id) is queue.current
        )
        current = queue.current if playing or loading else None
        elapsed = self._elapsed(voice.guild.id) if playing else 0
        eta = (
            None
            if queue.loop_mode is LoopMode.TRACK and current is not None
            else wait_seconds(current, elapsed, upcoming[: position - 1])
        )
        return added_track(track, position, position + int(current is not None), eta)

    async def _start_enqueued(
        self,
        voice: discord.VoiceClient,
        queue: GuildQueue,
        infos: list[TrackInfo],
        first_position: int,
    ) -> list[discord.Embed]:
        generation = self._generations.get(voice.guild.id, 0)
        track = await self._run_start(voice, queue)
        if track is None:
            if (
                generation != self._generations.get(voice.guild.id, 0)
                or self._queues.for_guild(voice.guild.id) is not queue
            ):
                return [error("Playback was stopped.")]
            if not voice.is_connected() and queue.pending:
                return [error("Voice connection interrupted; track remains queued.")]
            return [error(_UNAVAILABLE)]
        cards = [track_started(track)]
        if len(infos) > 1:
            cards.insert(0, playlist_added(infos, first_position))
        return cards

    @commands.command(
        name="playnext",
        extras={
            "category": PLAYBACK.name,
            "examples": ["!playnext never gonna give you up"],
        },
    )
    async def playnext(self, ctx: commands.Context, *, url: str) -> None:
        """Inserts a track at the front of the queue."""
        if not await self._ensure_voice(ctx):
            return
        async with ctx.typing():
            infos = await self._probe_input(ctx, url, many=False)
            if infos is not None:
                await self._send(ctx, await self._enqueue_playnext(ctx, infos[0]))

    async def _enqueue_playnext(
        self, ctx: commands.Context, info: TrackInfo
    ) -> discord.Embed:
        guild_id = ctx.guild.id
        async with self._lock_for(guild_id):
            queue = self._queue_for(ctx)
            voice = ctx.voice_client
            if voice is None or not voice.is_connected():
                return error("Voice connection ended; retry !playnext.")
            queue.enqueue_front(info)
            if voice.is_playing() or voice.is_paused() or guild_id in self._loading:
                self._prefetch_next(guild_id, queue)
                return self._queued_card(voice, queue, info)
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
    ) -> discord.Embed:
        guild_id = voice.guild.id
        if (
            generation != self._generations.get(guild_id, 0)
            or self._queues.for_guild(guild_id) is not queue
        ):
            return error("Playback was stopped.")
        if track is None and not voice.is_connected() and queue.pending:
            return error("Voice connection interrupted; track remains queued.")
        return track_started(track) if track else error(_UNAVAILABLE)

    @commands.command(name="stop", extras={"category": PLAYBACK.name})
    async def stop(self, ctx: commands.Context) -> None:
        """Stop playback and clear the queue; idle timeout leaves voice."""
        voice = ctx.voice_client
        if voice is None:
            await self._send(ctx, error("I am not connected to a voice channel."))
            return
        self._generations[ctx.guild.id] = self._generations.get(ctx.guild.id, 0) + 1
        self._cancel_prefetch(ctx.guild.id)
        self._cancel_idle(ctx.guild.id)
        self._playback_clocks.pop(ctx.guild.id, None)
        self._loading.pop(ctx.guild.id, None)
        self._loading_tracks.pop(ctx.guild.id, None)
        queue = self._queues.for_guild(ctx.guild.id)
        queue.current = None
        queue.clear_pending()
        if voice.is_playing() or voice.is_paused():
            voice.stop()
        self._arm_idle(voice)
        await self._send(ctx, status("Stopped", "Voice will leave after inactivity."))

    @commands.command(name="leave", extras={"category": VOICE_SETTINGS.name})
    async def leave(self, ctx: commands.Context) -> None:
        """Clear playback and leave voice immediately."""
        voice = ctx.voice_client
        if voice is None:
            await self._send(ctx, error("I am not connected to a voice channel."))
            return
        guild_id = ctx.guild.id
        async with self._lock_for(guild_id):
            self._cancel_empty_disconnect(guild_id)
            self._cancel_voice_removal(guild_id)
            self._drop_voice_queue(guild_id)
            await voice.disconnect()
        await self._send(ctx, status("Left voice"))
