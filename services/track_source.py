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
from typing import TypeVar

import discord
import yt_dlp

from services.po_token_cache import evict_cached_po_tokens
from services.stream_preflight import (
    StreamStatusProbe,
    is_stream_rejected,
    urllib_stream_status,
)
from services.track_metadata import (
    _first_entry,
    _from_requested_video,
    _is_external_url,
    _is_playlist_query,
    _playlist_tracks,
    _selected_video_url,
    _stream_url_from,
)
from services.track_types import ResolvedStream, TrackInfo, YtdlInfo
from services.ytdl_config import (
    _PLAYLIST_YTDL_OPTS,
    _STREAM_CLIENT_CASCADE,
    _YTDL_OPTS,
    cookie_ytdl_opts,
    player_client_ytdl_opts,
    pot_provider_ytdl_opts,
)
from services.ytdl_session_pool import YtdlSessionPool

_LOG_EXTRACT = logging.getLogger("futaba.track_source")
_Result = TypeVar("_Result")
_WORKER_SLOTS = threading.BoundedSemaphore(4)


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
_PREPARED_TTL_SECONDS = 6 * 60 * 60
_PREFETCH_FAILURE_TTL_SECONDS = 30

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
        self._sessions = YtdlSessionPool(
            _LOG_EXTRACT, [ytdl, self._playlist_ytdl, *self._stream_ytdls]
        )
        self._init_prefetch_state()

    def _init_prefetch_state(self) -> None:
        self._prepared: dict[str, tuple[float, ResolvedStream]] = {}
        self._prefetch_failures: dict[str, float] = {}
        self._inflight: dict[str, asyncio.Task[ResolvedStream]] = {}
        self._prefetch_users: dict[str, set[int]] = {}
        self._consumers: dict[str, int] = {}

    def close(self) -> None:
        """Release this source after the cog unloads."""
        for task in self._inflight.values():
            task.cancel()
        self._inflight.clear()
        self._prefetch_users.clear()
        self._prepared.clear()
        self._prefetch_failures.clear()
        self._sessions.close()

    def prefetch(
        self, query: str, *, loop: asyncio.AbstractEventLoop, guild_id: int = -1
    ) -> None:
        """Resolve the next stream while the current track is playing."""
        self._prefetch_users.setdefault(query, set()).add(guild_id)
        cached = self._prepared.get(query)
        if cached and time.monotonic() - cached[0] < _PREPARED_TTL_SECONDS:
            return
        failed_at = self._prefetch_failures.get(query)
        if failed_at and time.monotonic() - failed_at < _PREFETCH_FAILURE_TTL_SECONDS:
            return
        if query in self._inflight:
            return
        task = loop.create_task(self._resolve_stream(query, loop=loop))
        self._inflight[query] = task
        task.add_done_callback(lambda finished: self._finish_prefetch(query, finished))

    def cancel_prefetch(self, query: str, *, guild_id: int) -> None:
        users = self._prefetch_users.get(query)
        if users is None:
            return
        users.discard(guild_id)
        if users or self._consumers.get(query, 0):
            return
        self._prefetch_users.pop(query, None)
        self._prepared.pop(query, None)
        task = self._inflight.pop(query, None)
        if task is not None:
            task.cancel()

    def _finish_prefetch(self, query: str, task: asyncio.Task[ResolvedStream]) -> None:
        if self._inflight.get(query) is task:
            self._inflight.pop(query, None)
        if task.cancelled():
            return
        try:
            stream = task.result()
        except Exception as exc:
            self._prefetch_failures[query] = time.monotonic()
            _LOG_EXTRACT.warning("prefetch failed query=%r error=%s", query, exc)
            return
        self._prefetch_failures.pop(query, None)
        if query not in self._prefetch_users:
            return
        if len(self._prepared) >= 128:
            self._prepared.pop(next(iter(self._prepared)))
        self._prepared[query] = (time.monotonic(), stream)

    async def _stream_for_playback(
        self, query: str, *, loop: asyncio.AbstractEventLoop
    ) -> ResolvedStream:
        cached = self._prepared.pop(query, None)
        if cached and await self._prefetched_stream_works(cached[1], loop):
            return cached[1]
        task = self._inflight.get(query)
        if task is not None:
            stream = await self._await_prefetch(query, task, loop)
            if stream is not None:
                return stream
        return await self._resolve_stream(query, loop=loop)

    async def _await_prefetch(
        self,
        query: str,
        task: asyncio.Task[ResolvedStream],
        loop: asyncio.AbstractEventLoop,
    ) -> ResolvedStream | None:
        self._consumers[query] = self._consumers.get(query, 0) + 1
        try:
            stream = await task
            self._prepared.pop(query, None)
            if await self._prefetched_stream_works(stream, loop):
                return stream
        except Exception as exc:
            _LOG_EXTRACT.warning("prefetch unusable query=%r error=%s", query, exc)
        finally:
            self._release_prefetch_consumer(query)
        return None

    def _release_prefetch_consumer(self, query: str) -> None:
        self._consumers[query] -= 1
        if self._consumers[query] == 0:
            self._consumers.pop(query)
            if not self._prefetch_users.get(query):
                self._prefetch_users.pop(query, None)

    async def _prefetched_stream_works(
        self, stream: ResolvedStream, loop: asyncio.AbstractEventLoop
    ) -> bool:
        try:
            status = await self._blocking(
                loop, self._stream_status, stream.url, stream.headers
            )
            return not is_stream_rejected(status)
        except Exception as exc:
            _LOG_EXTRACT.warning("prefetch validation failed: %s", exc)
            return False

    async def _blocking(
        self,
        loop: asyncio.AbstractEventLoop,
        func: Callable[..., _Result],
        *args: object,
    ) -> _Result:
        cancelled = threading.Event()
        worker = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            return await loop.run_in_executor(
                worker, self._run_limited, cancelled, func, args
            )
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            worker.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _run_limited(
        cancelled: threading.Event,
        func: Callable[..., _Result],
        args: tuple[object, ...],
    ) -> _Result:
        # The permit belongs to the thread, so cancellation cannot release it
        # while an extraction still runs. Queued cancellations skip the call.
        with _WORKER_SLOTS:
            if cancelled.is_set():
                raise concurrent.futures.CancelledError()
            return func(*args)

    @classmethod
    def with_defaults(cls) -> TrackSource:
        extra = {**cookie_ytdl_opts(), **pot_provider_ytdl_opts()}
        track_opts = {**_YTDL_OPTS, **extra, "logger": _LOG_EXTRACT}
        return cls(
            yt_dlp.YoutubeDL(track_opts),
            yt_dlp.YoutubeDL({**_PLAYLIST_YTDL_OPTS, **extra, "logger": _LOG_EXTRACT}),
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
        """Return up to 100 tracks; e.g. ``await source.probe_many(url, loop=loop)``."""
        if not _is_playlist_query(query):
            return [await self.probe(query, loop=loop, requested_by=requested_by)]
        try:
            infos = await self._playlist_infos(query, loop, requested_by)
            return _from_requested_video(query, infos)
        except Exception as exc:
            _LOG_EXTRACT.warning("playlist probe failed query=%r error=%s", query, exc)
            selected = _selected_video_url(query)
            if selected is None:
                raise
            return [await self.probe(selected, loop=loop, requested_by=requested_by)]

    async def _playlist_infos(
        self, query: str, loop: asyncio.AbstractEventLoop, requested_by: str
    ) -> list[TrackInfo]:
        data = await self._blocking(
            loop, self._sessions.extract, self._playlist_ytdl, query
        )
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
            if status == 429 and attempt < _MAX_STREAM_ATTEMPTS:
                await asyncio.sleep(float(attempt))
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
        data = await self._blocking(loop, self._sessions.extract, extractor, query)
        return _first_entry(data, query)
