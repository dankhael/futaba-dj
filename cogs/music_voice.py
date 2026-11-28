"""Voice reconnect and empty-channel lifecycle for the Music cog."""

from __future__ import annotations

import asyncio
import logging

import discord
from discord.ext import commands

_LOG_PLAYBACK = logging.getLogger("futaba.playback")
_EMPTY_VOICE_GRACE_SECONDS = 10
_VOICE_REMOVAL_GRACE_SECONDS = 3
_VOICE_REMOVAL_CHECKS = 10


class MusicVoiceEvents:
    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if self.bot.user is not None and member.id == self.bot.user.id:
            self._on_bot_voice_change(member, before, after)
            return
        self._on_listener_voice_change(member)

    def _on_bot_voice_change(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild_id = member.guild.id
        if before.channel is not None and after.channel is None:
            if member.guild.voice_client is None:
                self._drop_voice_queue(guild_id)
            else:
                self._cancel_idle(guild_id)
                self._watch_voice_removal(member.guild)
        elif after.channel is not None:
            self._cancel_voice_removal(guild_id)
            self._cancel_idle(guild_id)
            self._resume_pending(member.guild)
            if member.guild.voice_client is not None:
                self._arm_idle(member.guild.voice_client)

    def _drop_voice_queue(self, guild_id: int) -> None:
        self._cancel_idle(guild_id)
        self._playback_clocks.pop(guild_id, None)
        self._loading_tracks.pop(guild_id, None)
        self._generations[guild_id] = self._generations.get(guild_id, 0) + 1
        self._loading.pop(guild_id, None)
        self._cancel_prefetch(guild_id)
        self._queues.drop(guild_id)

    def _watch_voice_removal(self, guild: discord.Guild) -> None:
        self._cancel_voice_removal(guild.id)
        task = self.bot.loop.create_task(
            self._drop_if_voice_removed(guild, guild.voice_client)
        )
        self._voice_removal_tasks[guild.id] = task
        task.add_done_callback(lambda done: self._voice_removal_done(guild.id, done))

    async def _drop_if_voice_removed(
        self, guild: discord.Guild, original: discord.VoiceClient | None
    ) -> None:
        for _ in range(_VOICE_REMOVAL_CHECKS):
            await asyncio.sleep(_VOICE_REMOVAL_GRACE_SECONDS)
            if guild.voice_client is None:
                self._drop_voice_queue(guild.id)
                return
            if guild.voice_client is not original:
                return

    def _cancel_voice_removal(self, guild_id: int) -> None:
        task = self._voice_removal_tasks.pop(guild_id, None)
        if task is not None:
            task.cancel()

    def _voice_removal_done(self, guild_id: int, task: asyncio.Task[None]) -> None:
        if self._voice_removal_tasks.get(guild_id) is task:
            self._voice_removal_tasks.pop(guild_id, None)
        self._log_reconnect_error(task)

    def _resume_pending(self, guild: discord.Guild) -> None:
        voice = guild.voice_client
        queue = self._queues.for_guild(guild.id)
        if (
            voice is not None
            and not voice.is_playing()
            and not voice.is_paused()
            and guild.id not in self._loading
            and (queue.current is not None or queue.pending)
        ):
            task = self.bot.loop.create_task(self._advance_after_finish(voice, queue))
            task.add_done_callback(self._log_reconnect_error)

    def _on_listener_voice_change(self, member: discord.Member) -> None:
        guild_id = member.guild.id
        voice = member.guild.voice_client
        if voice is None or voice.channel is None:
            return
        if any(not listener.bot for listener in voice.channel.members):
            self._cancel_empty_disconnect(guild_id)
            return
        if guild_id not in self._empty_voice_tasks:
            task = self.bot.loop.create_task(self._disconnect_if_empty(voice))
            self._empty_voice_tasks[guild_id] = task
            task.add_done_callback(
                lambda done: self._empty_disconnect_done(guild_id, done)
            )

    def _cancel_empty_disconnect(self, guild_id: int) -> None:
        task = self._empty_voice_tasks.pop(guild_id, None)
        if task is not None:
            task.cancel()

    @staticmethod
    def _log_reconnect_error(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            _LOG_PLAYBACK.error(
                "voice reconnect advance failed", exc_info=task.exception()
            )

    def _empty_disconnect_done(self, guild_id: int, task: asyncio.Task[None]) -> None:
        if self._empty_voice_tasks.get(guild_id) is task:
            self._empty_voice_tasks.pop(guild_id, None)
        if not task.cancelled() and task.exception() is not None:
            _LOG_PLAYBACK.error("empty voice cleanup failed", exc_info=task.exception())

    async def _disconnect_if_empty(self, voice: discord.VoiceClient) -> None:
        await asyncio.sleep(_EMPTY_VOICE_GRACE_SECONDS)
        guild_id = voice.guild.id
        if voice.guild.voice_client is not voice or voice.channel is None:
            return
        if any(not listener.bot for listener in voice.channel.members):
            return
        channel = self._announce_channels.get(guild_id)
        if channel is not None:
            try:
                await self._send(channel, "Leaving the empty voice channel.")
            except Exception:
                _LOG_PLAYBACK.exception("failed to announce empty voice channel")
        self._cancel_voice_removal(guild_id)
        self._cancel_idle(guild_id)
        self._playback_clocks.pop(guild_id, None)
        self._generations[guild_id] = self._generations.get(guild_id, 0) + 1
        self._loading.pop(guild_id, None)
        self._cancel_prefetch(guild_id)
        self._queues.drop(guild_id)
        await voice.disconnect()
