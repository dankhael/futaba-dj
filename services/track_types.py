"""Track metadata and resolved stream values."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict


@dataclass(frozen=True)
class TrackInfo:
    """Lightweight metadata used by the queue and display layer."""

    query: str  # canonical page URL used for playback
    title: str
    duration_seconds: int
    webpage_url: str
    requested_by: str
    requester_avatar_url: str = ""


class YtdlInfo(TypedDict, total=False):
    title: str
    duration: int
    webpage_url: str
    url: str
    http_headers: dict[str, str]
    entries: list[YtdlInfo | None]


@dataclass(frozen=True)
class ResolvedStream:
    url: str
    headers: dict[str, str]
