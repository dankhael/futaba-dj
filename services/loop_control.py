"""Loop mode transitions for a guild queue."""

from __future__ import annotations

from services.guild_queue import GuildQueue, LoopMode

_LOOP_CYCLE: dict[LoopMode, LoopMode] = {
    LoopMode.OFF: LoopMode.TRACK,
    LoopMode.TRACK: LoopMode.QUEUE,
    LoopMode.QUEUE: LoopMode.OFF,
}


def _resolve_loop_mode(current: LoopMode, requested: str) -> LoopMode:
    requested = requested.lower()
    if requested == "toggle":
        return _LOOP_CYCLE[current]
    try:
        return LoopMode(requested)
    except ValueError as exc:
        raise ValueError(
            f"unknown loop mode {requested!r}; expected off/track/queue/toggle"
        ) from exc


def _break_track_loop_on_failure(queue: GuildQueue) -> None:
    # ``advance()`` under LoopMode.TRACK hands back the same track forever;
    # if that track can't stream, retrying it would never end. Drop to OFF
    # so the queue moves on instead of spinning.
    if queue.loop_mode is LoopMode.TRACK:
        queue.loop_mode = LoopMode.OFF
