"""Monotonic playback position excluding pauses."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class PlaybackClock:
    started_at: float
    paused_at: float | None = None
    paused_total: float = 0

    def pause(self, now: float) -> None:
        if self.paused_at is None:
            self.paused_at = now

    def resume(self, now: float) -> None:
        if self.paused_at is not None:
            self.paused_total += max(0, now - self.paused_at)
            self.paused_at = None

    def elapsed(self, now: float) -> int:
        endpoint = self.paused_at if self.paused_at is not None else now
        return max(0, int(endpoint - self.started_at - self.paused_total))
