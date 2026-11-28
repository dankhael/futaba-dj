"""Pure Discord embed builders for music replies."""

from __future__ import annotations

from collections.abc import Sequence

import discord

from services.guild_queue import LoopMode
from services.track_types import TrackInfo

MUSIC_COLOR = discord.Color.blurple()
ERROR_COLOR = discord.Color.red()
_MAX_TITLE = 256


def format_duration(seconds: int) -> str:
    """Format duration; e.g. ``format_duration(125) == '2:05'``."""
    if seconds < 0:
        return "unknown"
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def total_duration(tracks: Sequence[TrackInfo]) -> str:
    """Sum known durations; e.g. a live track yields ``unknown``."""
    if any(track.duration_seconds <= 0 for track in tracks):
        return "unknown"
    return format_duration(sum(track.duration_seconds for track in tracks))


def wait_seconds(
    current: TrackInfo | None,
    elapsed: int,
    preceding: Sequence[TrackInfo],
) -> int | None:
    """Compute queue ETA; e.g. an unknown duration returns ``None``."""
    if current is not None and current.duration_seconds <= 0:
        return None
    if any(track.duration_seconds <= 0 for track in preceding):
        return None
    remaining = max(0, current.duration_seconds - elapsed) if current else 0
    return remaining + sum(track.duration_seconds for track in preceding)


def _track_embed(label: str, track: TrackInfo) -> discord.Embed:
    url = (
        track.webpage_url
        if track.webpage_url.startswith(("https://", "http://"))
        else None
    )
    embed = discord.Embed(title=label, color=MUSIC_COLOR)
    embed.description = (
        f"[{discord.utils.escape_markdown(track.title[:200])}]({url})"
        if url
        else track.title[:200]
    )
    if track.requested_by:
        embed.set_footer(
            text=f"Requested by {track.requested_by[:150]}",
            icon_url=track.requester_avatar_url or None,
        )
    return embed


def added_track(
    track: TrackInfo,
    upcoming_position: int,
    queue_position: int,
    eta_seconds: int | None,
) -> discord.Embed:
    """Build an Added Track card; e.g. ``added_track(track, 1, 2, 60)``."""
    embed = _track_embed("Added Track", track)
    duration = (
        format_duration(track.duration_seconds) if track.duration_seconds else "unknown"
    )
    eta = format_duration(eta_seconds) if eta_seconds is not None else "unknown"
    embed.add_field(name="Duration", value=duration)
    embed.add_field(name="Starts in", value=eta)
    embed.add_field(name="Upcoming", value=f"#{upcoming_position}")
    embed.add_field(name="Queue position", value=f"#{queue_position}")
    return embed


def now_playing(track: TrackInfo, elapsed: int) -> discord.Embed:
    """Build a Now Playing card; e.g. ``now_playing(track, 42)``."""
    embed = _track_embed("Now Playing", track)
    if track.duration_seconds <= 0:
        progress = f"{format_duration(elapsed)} / LIVE"
    else:
        filled = min(12, int(12 * elapsed / track.duration_seconds))
        progress = f"{'━' * filled}●{'─' * (12 - filled)}"
        progress += (
            f"  {format_duration(elapsed)} / {format_duration(track.duration_seconds)}"
        )
    embed.add_field(name="Progress", value=progress, inline=False)
    return embed


def track_started(track: TrackInfo) -> discord.Embed:
    """Build a track-start card; e.g. ``track_started(track)``."""
    embed = _track_embed("Now Playing", track)
    duration = (
        format_duration(track.duration_seconds) if track.duration_seconds else "unknown"
    )
    embed.add_field(name="Duration", value=duration)
    return embed


def playlist_added(tracks: Sequence[TrackInfo], first_position: int) -> discord.Embed:
    """Summarize a queued playlist; e.g. ``playlist_added(tracks, 3)``."""
    embed = discord.Embed(title="Playlist Added", color=MUSIC_COLOR)
    embed.add_field(name="Tracks", value=str(len(tracks)))
    embed.add_field(name="Total duration", value=total_duration(tracks))
    embed.add_field(name="Starts at", value=f"#{first_position}")
    if len(tracks) == 100:
        embed.description = "Only the first 100 playlist entries were checked."
    return embed


def queue_page(
    current: TrackInfo | None,
    upcoming: Sequence[TrackInfo],
    page: int = 1,
    loop_mode: LoopMode = LoopMode.OFF,
) -> discord.Embed:
    """Show one queue page; e.g. ``queue_page(current, upcoming, 2)``."""
    pages = max(1, (len(upcoming) + 19) // 20)
    page = max(1, min(page, pages))
    start = (page - 1) * 20
    lines = [
        f"`{i}.` {track.title[:90]}"
        for i, track in enumerate(upcoming[start : start + 20], start + 1)
    ]
    embed = discord.Embed(title="Queue", color=MUSIC_COLOR)
    embed.description = "\n".join(lines) if lines else "Queue is empty."
    if current is not None:
        embed.add_field(name="Now playing", value=current.title[:100], inline=False)
    embed.add_field(name="Upcoming duration", value=total_duration(upcoming))
    embed.add_field(name="Loop", value=loop_mode.value)
    embed.set_footer(text=f"Page {page}/{pages} · {len(upcoming)} upcoming")
    return embed


def status(title: str, detail: str = "") -> discord.Embed:
    """Build a status card; e.g. ``status('Skipped', 'Song')``."""
    return discord.Embed(
        title=title[:_MAX_TITLE], description=detail[:2000], color=MUSIC_COLOR
    )


def error(message: str) -> discord.Embed:
    """Build a red error card; e.g. ``error('Could not load track')``."""
    return discord.Embed(title="Error", description=message[:2000], color=ERROR_COLOR)
