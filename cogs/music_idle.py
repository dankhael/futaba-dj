"""Idle voice disconnect lifecycle for the Music cog."""

from __future__ import annotations

import asyncio
import logging

import discord

_LOG_IDLE = logging.getLogger("futaba.idle")


class MusicIdle:
    def _cancel_idle(self, guild_id: int) -> None:
        task = self._idle_tasks.pop(guild_id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _arm_idle(self, voice: discord.VoiceClient) -> None:
        guild_id = voice.guild.id
        if not voice.is_connected():
            return
        if guild_id in self._idle_tasks or guild_id in self._loading:
            return
        if voice.is_playing() and not voice.is_paused():
            return
        task = self.bot.loop.create_task(self._disconnect_if_idle(voice))
        self._idle_tasks[guild_id] = task
        task.add_done_callback(lambda done: self._idle_done(guild_id, done))

    def _idle_done(self, guild_id: int, task: asyncio.Task[None]) -> None:
        if self._idle_tasks.get(guild_id) is task:
            self._idle_tasks.pop(guild_id, None)
        if not task.cancelled() and task.exception() is not None:
            _LOG_IDLE.error("idle disconnect failed", exc_info=task.exception())

    async def _disconnect_if_idle(self, voice: discord.VoiceClient) -> None:
        await self._idle_sleep(self._idle_disconnect_seconds)
        guild_id = voice.guild.id
        async with self._lock_for(guild_id):
            if not voice.is_connected() or voice.guild.voice_client is not voice:
                return
            if guild_id in self._loading:
                return
            if voice.is_playing() and not voice.is_paused():
                return
            self._cancel_empty_disconnect(guild_id)
            self._cancel_voice_removal(guild_id)
            self._drop_voice_queue(guild_id)
            await voice.disconnect()
        channel = self._announce_channels.get(guild_id)
        if channel is not None:
            await self._send(channel, "Leaving voice after inactivity.")
