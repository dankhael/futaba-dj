"""yt-dlp + FFmpeg adapter owned by this project.

The rest of the bot only knows about ``TrackInfo`` (metadata) and
``discord.PCMVolumeTransformer`` (audio). Swapping the underlying
extractor would only touch this module.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import shlex
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypedDict, TypeVar, cast
from urllib.parse import parse_qs, urlencode, urlsplit

import discord
import yt_dlp

from services.po_token_cache import evict_cached_po_tokens
from services.stream_preflight import (
    StreamStatusProbe,
    is_stream_rejected,
    urllib_stream_status,
)
from services.ytdl_config import (
    _PLAYLIST_YTDL_OPTS,
    _STREAM_CLIENT_CASCADE,
    _YTDL_OPTS,
    cookie_ytdl_opts,
    player_client_ytdl_opts,
    pot_provider_ytdl_opts,
)

_LOG_EXTRACT = logging.getLogger("futaba.track_source")
_COOKIE_LOCK = threading.Lock()
_Result = TypeVar("_Result")


@dataclass(frozen=True)
class TrackInfo:
    """Lightweight metadata used by the queue and display layer."""

    query: str  # canonical page URL used for playback
    title: str
    duration_seconds: int
    webpage_url: str
    requested_by: str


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


class MonitoredAudio(discord.PCMVolumeTransformer):
    """Expose FFmpeg process errors through discord.py's audio player."""

    def __init__(self, original: discord.AudioSource, volume: float) -> None:
        super().__init__(original, volume=volume)
        self._frames = 0
        self._empty_error: Exception | None = None

    def read(self) -> bytes:
        frame = super().read()
        if frame:
            self._frames += 1
        elif self._frames == 0:
            self._empty_error = RuntimeError("FFmpeg returned no audio frames")
        return frame

    @property
    def _current_error(self) -> Exception | None:
        return getattr(self.original, "_current_error", None) or self._empty_error


# yt-dlp prints noisy bug-report banners on extraction errors; silence them.
yt_dlp.utils.bug_reports_message = lambda *args, **kwargs: ""


class StreamRejectedError(RuntimeError):
    """Every resolved URL for a query was refused by the CDN.

    Raised by ``TrackSource.resolve_stream_url`` when preflight rejects
    the stream; callers treat it like any other unplayable track.
    """

    def __init__(self, query: str, attempts: int, status: int) -> None:
        super().__init__(
            f"stream for {query!r} was rejected with HTTP {status} on all "
            f"{attempts} attempts; expected a URL the CDN serves at least once"
        )
        self.query = query
        self.attempts = attempts


# Measured on the VPS: ~50% of web_embedded URLs are refused, independently
# per extraction (even with a PO Token), so 3 draws per extractor leave
# ~12% for tracks that only web_embedded can serve.
_MAX_STREAM_ATTEMPTS = 3
_PREPARED_TTL_SECONDS = 300

# These reconnect flags exist because yt-dlp's resolved URLs frequently
# drop mid-stream — keep them when editing the FFmpeg invocation.
_FFMPEG_OPTS: dict[str, str] = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}


class TrackSource:
    """Metadata, prefetch, and playback stream resolver.

    1. ``probe`` extracts metadata for queue display without touching FFmpeg.
    2. ``prefetch`` resolves the next URL while the current track plays.
    3. ``build_audio`` uses a recent prefetch or resolves a fresh URL, then
       constructs the Discord audio source. YouTube signed URLs expire.

    Example::

        source = TrackSource.with_defaults()
        info = await source.probe("https://youtu.be/...", loop=loop)
        audio = await source.build_audio(info.query, loop=loop)
    """

    def __init__(
        self,
        ytdl: yt_dlp.YoutubeDL,
        playlist_ytdl: yt_dlp.YoutubeDL | None = None,
        stream_status: StreamStatusProbe = urllib_stream_status,
        stream_ytdls: Sequence[yt_dlp.YoutubeDL] | None = None,
    ) -> None:
        self._ytdl = ytdl
        # Fall back to the single-track extractor when no playlist
        # variant is supplied — keeps existing tests/callers working.
        self._playlist_ytdl = playlist_ytdl if playlist_ytdl is not None else ytdl
        self._stream_status = stream_status
        # Ordered cascade used only for stream URLs; metadata (``probe``)
        # stays on ``ytdl`` because a catalogue-restricted client would
        # report ordinary videos as unavailable.
        self._stream_ytdls = list(stream_ytdls) if stream_ytdls else [ytdl]
        self._slots = asyncio.Semaphore(4)
        self._prepared: dict[str, tuple[float, ResolvedStream]] = {}
        self._inflight: dict[str, asyncio.Task[ResolvedStream]] = {}

    def close(self) -> None:
        """Release this source after the cog unloads."""
        for task in self._inflight.values():
            task.cancel()
        self._inflight.clear()

    def prefetch(self, query: str, *, loop: asyncio.AbstractEventLoop) -> None:
        """Resolve the next stream while the current track is playing."""
        cached = self._prepared.get(query)
        if cached and time.monotonic() - cached[0] < _PREPARED_TTL_SECONDS:
            return
        if query in self._inflight:
            return
        task = loop.create_task(self._resolve_stream(query, loop=loop))
        self._inflight[query] = task
        task.add_done_callback(lambda finished: self._finish_prefetch(query, finished))

    def _finish_prefetch(self, query: str, task: asyncio.Task[ResolvedStream]) -> None:
        self._inflight.pop(query, None)
        if task.cancelled():
            return
        try:
            stream = task.result()
        except Exception as exc:
            _LOG_EXTRACT.warning("prefetch failed query=%r error=%s", query, exc)
            return
        if len(self._prepared) >= 128:
            self._prepared.pop(next(iter(self._prepared)))
        self._prepared[query] = (time.monotonic(), stream)

    async def _stream_for_playback(
        self, query: str, *, loop: asyncio.AbstractEventLoop
    ) -> ResolvedStream:
        cached = self._prepared.pop(query, None)
        if cached and time.monotonic() - cached[0] < _PREPARED_TTL_SECONDS:
            return cached[1]
        task = self._inflight.get(query)
        if task is not None:
            stream = await task
            self._prepared.pop(query, None)
            return stream
        return await self._resolve_stream(query, loop=loop)

    async def _blocking(
        self,
        loop: asyncio.AbstractEventLoop,
        func: Callable[..., _Result],
        *args: object,
    ) -> _Result:
        async with self._slots:
            worker = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                return await loop.run_in_executor(worker, func, *args)
            finally:
                worker.shutdown(wait=False, cancel_futures=True)

    @classmethod
    def with_defaults(cls) -> TrackSource:
        extra = {**cookie_ytdl_opts(), **pot_provider_ytdl_opts()}
        track_opts = {**_YTDL_OPTS, **extra}
        return cls(
            yt_dlp.YoutubeDL(track_opts),
            yt_dlp.YoutubeDL({**_PLAYLIST_YTDL_OPTS, **extra}),
            stream_ytdls=[
                yt_dlp.YoutubeDL(player_client_ytdl_opts(track_opts, client))
                for client in _STREAM_CLIENT_CASCADE
            ],
        )

    async def probe(
        self,
        query: str,
        *,
        loop: asyncio.AbstractEventLoop,
        requested_by: str = "",
    ) -> TrackInfo:
        data = await self._extract(query, loop=loop)
        return TrackInfo(
            query=data.get("webpage_url") or query,
            title=data.get("title") or query,
            duration_seconds=int(data.get("duration") or 0),
            webpage_url=data.get("webpage_url") or query,
            requested_by=requested_by,
        )

    async def probe_many(
        self,
        query: str,
        *,
        loop: asyncio.AbstractEventLoop,
        requested_by: str = "",
    ) -> list[TrackInfo]:
        """Return one track or up to 100 flat playlist entries.

        Example:: ``await source.probe_many(url, loop=loop)``
        """
        if not _is_playlist_query(query):
            return [await self.probe(query, loop=loop, requested_by=requested_by)]
        infos = await self._playlist_infos(query, loop, requested_by)
        try:
            return _from_requested_video(query, infos)
        except RuntimeError:
            return await self._selected_watch_video(query, loop, requested_by)

    async def _selected_watch_video(
        self, query: str, loop: asyncio.AbstractEventLoop, requested_by: str
    ) -> list[TrackInfo]:
        video_id = parse_qs(urlsplit(query).query)["v"][0]
        selected = urlsplit(query)._replace(query=urlencode({"v": video_id})).geturl()
        return [await self.probe(selected, loop=loop, requested_by=requested_by)]

    async def _playlist_infos(
        self, query: str, loop: asyncio.AbstractEventLoop, requested_by: str
    ) -> list[TrackInfo]:
        data = await self._blocking(loop, _extract_sync, self._playlist_ytdl, query)
        return _playlist_tracks(data, query, requested_by)

    async def resolve_stream_url(
        self, query: str, *, loop: asyncio.AbstractEventLoop
    ) -> str:
        """Resolve a direct stream URL the CDN is confirmed to serve.

        Walks the extractor cascade; within each extractor every attempt
        re-extracts (a fresh URL gets a fresh verdict) and pre-flights it
        (see ``services.stream_preflight``). An extractor that cannot
        resolve the video at all hands over to the next one immediately.

        Example::

            url = await source.resolve_stream_url("https://youtu.be/x", loop=loop)
        """
        return (await self._resolve_stream(query, loop=loop)).url

    async def _resolve_stream(
        self, query: str, *, loop: asyncio.AbstractEventLoop
    ) -> ResolvedStream:
        *fallbacks, last = self._stream_ytdls
        if _is_external_url(query):
            return await self._resolve_with(last, query, loop=loop)
        for ytdl in fallbacks:
            try:
                return await self._resolve_with(ytdl, query, loop=loop)
            except Exception as exc:
                _LOG_EXTRACT.warning("extractor gave up query=%r error=%s", query, exc)
        # The last extractor's error is the one worth showing: it is the
        # general-purpose client, so its verdict applies to any video.
        return await self._resolve_with(last, query, loop=loop)

    async def _resolve_with(
        self, ytdl: yt_dlp.YoutubeDL, query: str, *, loop: asyncio.AbstractEventLoop
    ) -> ResolvedStream:
        for attempt in range(1, _MAX_STREAM_ATTEMPTS + 1):
            stream, status = await self._stream_attempt(ytdl, query, loop)
            if not is_stream_rejected(status):
                return stream
            _LOG_EXTRACT.warning(
                "stream rejected query=%r status=%s attempt=%s/%s",
                query,
                status,
                attempt,
                _MAX_STREAM_ATTEMPTS,
            )
            if status == 404:
                break
            evict_cached_po_tokens()
        raise StreamRejectedError(query, attempt, status)

    async def _stream_attempt(
        self, ytdl: yt_dlp.YoutubeDL, query: str, loop: asyncio.AbstractEventLoop
    ) -> tuple[ResolvedStream, int]:
        data = await self._extract(query, loop=loop, ytdl=ytdl)
        stream_url = _stream_url_from(data, query)
        headers = data.get("http_headers") or {}
        status = await self._blocking(loop, self._stream_status, stream_url, headers)
        return ResolvedStream(stream_url, headers), status

    async def build_audio(
        self,
        query: str,
        *,
        loop: asyncio.AbstractEventLoop,
        volume: float,
    ) -> discord.PCMVolumeTransformer:
        stream = await self._stream_for_playback(query, loop=loop)
        opts = {**_FFMPEG_OPTS}
        if stream.headers:
            header_lines = "".join(
                f"{key}: {value}\r\n"
                for key, value in stream.headers.items()
                if "\r" not in key + value and "\n" not in key + value
            )
            opts["before_options"] += f" -headers {shlex.quote(header_lines)}"
        ffmpeg_audio = discord.FFmpegPCMAudio(stream.url, **opts)
        return MonitoredAudio(ffmpeg_audio, volume=volume)

    async def _extract(
        self,
        query: str,
        *,
        loop: asyncio.AbstractEventLoop,
        ytdl: yt_dlp.YoutubeDL | None = None,
    ) -> YtdlInfo:
        extractor = ytdl if ytdl is not None else self._ytdl
        # Keep yt-dlp's blocking work off the event loop and its DNS executor.
        data = await self._blocking(loop, _extract_sync, extractor, query)
        return _first_entry(data, query)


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


def _extract_sync(extractor: yt_dlp.YoutubeDL, query: str) -> object:
    """Extract with an isolated session; serialize cookie read/write cycles."""
    if not isinstance(extractor, yt_dlp.YoutubeDL):
        return extractor.extract_info(query, download=False)
    if extractor.params.get("cookiefile"):
        with _COOKIE_LOCK, yt_dlp.YoutubeDL(extractor.params) as session:
            return session.extract_info(query, download=False)
    with yt_dlp.YoutubeDL(extractor.params) as session:
        return session.extract_info(query, download=False)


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
    requested = parse_qs(urlsplit(query).query).get("v", [None])[0]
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
