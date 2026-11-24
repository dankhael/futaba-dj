"""Pure mapping and URL selection for extracted track metadata."""

from __future__ import annotations

from typing import cast
from urllib.parse import parse_qs, urlencode, urlsplit

from services.track_types import TrackInfo, YtdlInfo


def _playlist_tracks(data: object, query: str, requested_by: str) -> list[TrackInfo]:
    entries = _playlist_entries(data, query)
    infos = [
        info
        for entry in entries
        if (info := _entry_to_track_info(entry, requested_by)) is not None
    ]
    if not infos:
        raise RuntimeError(
            f"yt-dlp playlist {query!r} had {len(entries)} entries but "
            f"none yielded a playable URL"
        )
    return infos


def _playlist_entries(data: object, query: str) -> list[YtdlInfo | None]:
    if not isinstance(data, dict):
        raise RuntimeError(
            f"yt-dlp returned {type(data).__name__} for {query!r}; expected dict"
        )
    entries = cast(YtdlInfo, data).get("entries")
    if not entries:
        raise RuntimeError(
            f"yt-dlp playlist {query!r} contained no entries; expected >=1"
        )
    return entries


def _first_entry(data: object, query: str) -> YtdlInfo:
    if not isinstance(data, dict):
        raise RuntimeError(
            f"yt-dlp returned {type(data).__name__} for {query!r}; expected dict"
        )
    info = cast(YtdlInfo, data)
    if "entries" not in info:
        return info
    entries = info["entries"]
    if not entries:
        raise RuntimeError(
            f"yt-dlp playlist {query!r} contained no entries; expected >=1"
        )
    first = next((entry for entry in entries if isinstance(entry, dict)), None)
    if first is None:
        raise RuntimeError(f"yt-dlp playlist {query!r} contained no playable entries")
    return first


def _from_requested_video(query: str, infos: list[TrackInfo]) -> list[TrackInfo]:
    requested = _requested_video_id(query)
    if not requested:
        return infos
    for index, info in enumerate(infos):
        video_url = urlsplit(info.webpage_url)
        video_id = parse_qs(video_url.query).get("v", [None])[0]
        if requested in (video_id, video_url.path.rsplit("/", 1)[-1]):
            return infos[index:]
    raise RuntimeError(
        f"requested video {requested!r} was not found among "
        "the first 100 playlist entries"
    )


def _requested_video_id(query: str) -> str | None:
    url = urlsplit(query)
    video_id = parse_qs(url.query).get("v", [None])[0]
    if video_id:
        return video_id
    if url.hostname == "youtu.be":
        return url.path.strip("/") or None
    return None


def _selected_video_url(query: str) -> str | None:
    video_id = _requested_video_id(query)
    if video_id is None:
        return None
    url = urlsplit(query)
    if url.hostname == "youtu.be":
        return f"https://www.youtube.com/watch?v={video_id}"
    return url._replace(query=urlencode({"v": video_id})).geturl()


def _stream_url_from(data: YtdlInfo, query: str) -> str:
    stream_url = data.get("url")
    if not stream_url:
        raise RuntimeError(
            f"yt-dlp returned no streamable URL for {query!r}; "
            f"expected dict with non-empty 'url' key, got keys={list(data)}"
        )
    return str(stream_url)


def _is_playlist_query(query: str) -> bool:
    """Heuristic: does this look like a YouTube playlist URL?

    Matches both ``/playlist?list=...`` and watch URLs that carry a
    ``list=`` param (``youtu.be/ID?list=...``). Bare search strings
    and single-video URLs go through the single-track path.
    """
    lower = query.lower()
    return "list=" in lower or "/playlist" in lower


def _is_external_url(query: str) -> bool:
    host = urlsplit(query).hostname or ""
    return bool(host) and not (
        host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")
    )


def _entry_to_track_info(entry: YtdlInfo | None, requested_by: str) -> TrackInfo | None:
    """Map one ``extract_flat`` playlist entry to a TrackInfo.

    Returns ``None`` for entries yt-dlp couldn't resolve (private,
    deleted, region-blocked) so the caller can skip them silently.
    """
    if not isinstance(entry, dict):
        return None
    url = entry.get("webpage_url") or entry.get("url")
    if not url:
        return None
    return TrackInfo(
        query=url,
        title=entry.get("title") or url,
        duration_seconds=int(entry.get("duration") or 0),
        webpage_url=entry.get("webpage_url") or url,
        requested_by=requested_by,
    )
