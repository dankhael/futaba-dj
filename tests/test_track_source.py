"""Tests for the yt-dlp adapter.

Only the metadata-extraction layer (``probe``) is exercised here —
``build_audio`` would spawn FFmpeg, which is out of scope for unit tests.
External I/O is replaced with a named ``FakeYoutubeDL`` per CLAUDE.md.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
from typing import Any, ClassVar

import discord
import pytest

from services.track_source import (
    MonitoredAudio,
    StreamRejectedError,
    TrackInfo,
    TrackSource,
    cookie_ytdl_opts,
    evict_cached_po_tokens,
    player_client_ytdl_opts,
    pot_provider_ytdl_opts,
)
from services.ytdl_config import _PLAYLIST_YTDL_OPTS, _YTDL_OPTS


class FakeYoutubeDL:
    """Stand-in for ``yt_dlp.YoutubeDL`` that returns a canned payload.

    Records each call so tests can assert on dispatch behaviour. If the
    payload is an Exception, it is raised — used to verify error mapping.
    """

    def __init__(self, payload: Any) -> None:
        self._payload = payload
        self.calls: list[tuple[str, bool]] = []

    def extract_info(self, query: str, *, download: bool = True) -> Any:
        self.calls.append((query, download))
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class ThreadCapturingYoutubeDL:
    """Records the thread ``extract_info`` runs on."""

    def __init__(self) -> None:
        self.thread: threading.Thread | None = None

    def extract_info(self, query: str, *, download: bool = True) -> dict[str, Any]:
        self.thread = threading.current_thread()
        return {"title": "t", "url": "stream://x", "webpage_url": "https://x"}


@pytest.fixture
def loop():
    new_loop = asyncio.new_event_loop()
    try:
        yield new_loop
    finally:
        new_loop.close()


def _await(loop: asyncio.AbstractEventLoop, coro: Any) -> Any:
    return loop.run_until_complete(coro)


# -- happy-path metadata mapping --------------------------------------------


def test_probe_maps_yt_dlp_payload_to_track_info(loop) -> None:
    fake = FakeYoutubeDL(
        {
            "title": "Song",
            "duration": 215,
            "webpage_url": "https://watch/abc",
            "url": "stream://abc",
        }
    )
    src = TrackSource(fake)  # type: ignore[arg-type]

    info = _await(loop, src.probe("query-string", loop=loop, requested_by="alice"))

    assert info == TrackInfo(
        query="https://watch/abc",
        title="Song",
        duration_seconds=215,
        webpage_url="https://watch/abc",
        requested_by="alice",
    )


def test_probe_calls_extract_info_with_download_false(loop) -> None:
    fake = FakeYoutubeDL({"title": "t", "url": "u"})
    _await(loop, TrackSource(fake).probe("q", loop=loop))  # type: ignore[arg-type]
    assert fake.calls == [("q", False)]


def test_probe_falls_back_to_query_when_title_missing(loop) -> None:
    fake = FakeYoutubeDL({"url": "stream://x"})
    info = _await(loop, TrackSource(fake).probe("https://example/audio", loop=loop))  # type: ignore[arg-type]
    assert info.title == "https://example/audio"


def test_probe_zero_duration_when_field_missing(loop) -> None:
    fake = FakeYoutubeDL({"title": "live", "url": "u"})
    info = _await(loop, TrackSource(fake).probe("q", loop=loop))  # type: ignore[arg-type]
    assert info.duration_seconds == 0


# -- playlist normalization --------------------------------------------------


def test_probe_takes_first_entry_when_payload_is_a_playlist(loop) -> None:
    fake = FakeYoutubeDL(
        {
            "entries": [
                {"title": "Track 1", "url": "s1"},
                {"title": "Track 2", "url": "s2"},
            ],
        }
    )
    info = _await(loop, TrackSource(fake).probe("playlist-url", loop=loop))  # type: ignore[arg-type]
    assert info.title == "Track 1"


def test_probe_raises_on_empty_playlist_with_query_in_message(loop) -> None:
    fake = FakeYoutubeDL({"entries": []})
    with pytest.raises(RuntimeError, match=r"'empty-list' contained no entries"):
        _await(loop, TrackSource(fake).probe("empty-list", loop=loop))  # type: ignore[arg-type]


def test_probe_skips_unavailable_first_playlist_entry(loop) -> None:
    fake = FakeYoutubeDL({"entries": [None, {"title": "working", "url": "stream"}]})

    info = _await(loop, TrackSource(fake).probe("playlist", loop=loop))  # type: ignore[arg-type]

    assert info.title == "working"


# -- error mapping -----------------------------------------------------------


def test_probe_raises_when_extract_info_returns_non_dict(loop) -> None:
    fake = FakeYoutubeDL(payload=None)
    with pytest.raises(RuntimeError, match="expected dict"):
        _await(loop, TrackSource(fake).probe("q", loop=loop))  # type: ignore[arg-type]


def test_probe_propagates_yt_dlp_exceptions(loop) -> None:
    fake = FakeYoutubeDL(payload=ValueError("yt-dlp blew up"))
    with pytest.raises(ValueError, match="yt-dlp blew up"):
        _await(loop, TrackSource(fake).probe("q", loop=loop))  # type: ignore[arg-type]


# -- probe_many: playlist enumeration ---------------------------------------


def test_probe_many_single_url_returns_one_track(loop) -> None:
    fake = FakeYoutubeDL({"title": "Solo", "url": "stream://s", "duration": 100})
    src = TrackSource(fake)  # type: ignore[arg-type]

    infos = _await(loop, src.probe_many("https://youtu.be/abc", loop=loop))

    assert len(infos) == 1
    assert infos[0].title == "Solo"
    # Single-track path goes through the regular extractor, not the playlist one.
    assert fake.calls == [("https://youtu.be/abc", False)]


def test_probe_many_search_query_uses_single_track_path(loop) -> None:
    fake = FakeYoutubeDL({"title": "found", "url": "u"})
    src = TrackSource(fake)  # type: ignore[arg-type]

    infos = _await(loop, src.probe_many("never gonna give you up", loop=loop))

    assert len(infos) == 1
    assert infos[0].title == "found"


def test_probe_many_playlist_url_enumerates_all_entries(loop) -> None:
    track_fake = FakeYoutubeDL({"title": "single", "url": "u"})
    playlist_fake = FakeYoutubeDL(
        {
            "entries": [
                {
                    "title": "T1",
                    "url": "https://youtu.be/v1",
                    "webpage_url": "https://youtu.be/v1",
                    "duration": 60,
                },
                {
                    "title": "T2",
                    "url": "https://youtu.be/v2",
                    "webpage_url": "https://youtu.be/v2",
                    "duration": 90,
                },
                {
                    "title": "T3",
                    "url": "https://youtu.be/v3",
                    "webpage_url": "https://youtu.be/v3",
                    "duration": 120,
                },
            ],
        }
    )
    src = TrackSource(track_fake, playlist_fake)  # type: ignore[arg-type]

    infos = _await(
        loop,
        src.probe_many(
            "https://youtube.com/playlist?list=PLxyz",
            loop=loop,
            requested_by="bob",
        ),
    )

    assert [i.title for i in infos] == ["T1", "T2", "T3"]
    assert [i.duration_seconds for i in infos] == [60, 90, 120]
    assert all(i.requested_by == "bob" for i in infos)
    # Each entry's query is its own video URL so build_audio later resolves
    # the right stream — not the playlist URL.
    assert [i.query for i in infos] == [
        "https://youtu.be/v1",
        "https://youtu.be/v2",
        "https://youtu.be/v3",
    ]
    # Single-track extractor must not have been touched for a playlist URL.
    assert track_fake.calls == []


def test_playlist_entry_prefers_canonical_page_over_bare_video_id(loop) -> None:
    playlist = FakeYoutubeDL(
        {
            "entries": [
                {
                    "title": "Song",
                    "url": "abc",
                    "webpage_url": "https://youtube.com/watch?v=abc",
                }
            ]
        }
    )
    source = TrackSource(playlist, playlist_ytdl=playlist)  # type: ignore[arg-type]

    infos = _await(
        loop, source.probe_many("https://youtube.com/playlist?list=x", loop=loop)
    )

    assert infos[0].query == "https://youtube.com/watch?v=abc"


def test_probe_many_skips_unresolved_playlist_entries(loop) -> None:
    """Private/deleted videos surface as ``None`` entries with extract_flat;
    those should be silently skipped, not abort the whole playlist.
    """
    playlist_fake = FakeYoutubeDL(
        {
            "entries": [
                None,
                {"title": "ok", "url": "https://youtu.be/ok"},
                {"title": "no-url"},  # missing both url + webpage_url
            ],
        }
    )
    src = TrackSource(FakeYoutubeDL({}), playlist_fake)  # type: ignore[arg-type]

    infos = _await(
        loop, src.probe_many("https://www.youtube.com/playlist?list=X", loop=loop)
    )

    assert [i.title for i in infos] == ["ok"]


def test_probe_many_raises_when_playlist_has_no_playable_entries(loop) -> None:
    playlist_fake = FakeYoutubeDL({"entries": [None, {"title": "no-url"}]})
    src = TrackSource(FakeYoutubeDL({}), playlist_fake)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="none yielded a playable URL"):
        _await(loop, src.probe_many("https://youtube.com/playlist?list=X", loop=loop))


def test_probe_many_raises_on_empty_playlist(loop) -> None:
    playlist_fake = FakeYoutubeDL({"entries": []})
    src = TrackSource(FakeYoutubeDL({}), playlist_fake)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="contained no entries"):
        _await(loop, src.probe_many("https://youtube.com/playlist?list=X", loop=loop))


def test_probe_many_detects_list_param_on_watch_url(loop) -> None:
    """A short URL keeps its selected video when the playlist lacks it."""
    track_fake = FakeYoutubeDL({"title": "would-be-single", "url": "u"})
    playlist_fake = FakeYoutubeDL(
        {"entries": [{"title": "from-list", "url": "https://youtu.be/x"}]}
    )
    src = TrackSource(track_fake, playlist_fake)  # type: ignore[arg-type]

    infos = _await(loop, src.probe_many("https://youtu.be/abc?list=PLxyz", loop=loop))

    assert [i.title for i in infos] == ["would-be-single"]
    assert track_fake.calls == [("https://www.youtube.com/watch?v=abc", False)]


def test_short_playlist_starts_at_selected_video(loop) -> None:
    playlist = FakeYoutubeDL(
        {
            "entries": [
                {"title": "first", "url": "https://youtu.be/a"},
                {"title": "selected", "url": "https://youtu.be/b"},
            ]
        }
    )
    source = TrackSource(playlist, playlist_ytdl=playlist)  # type: ignore[arg-type]

    infos = _await(loop, source.probe_many("https://youtu.be/b?list=PLx", loop=loop))

    assert [info.title for info in infos] == ["selected"]


def test_watch_video_survives_unavailable_playlist(loop) -> None:
    video = FakeYoutubeDL({"title": "selected", "url": "stream://x"})
    playlist = FakeYoutubeDL(ValueError("private list"))
    source = TrackSource(video, playlist_ytdl=playlist)  # type: ignore[arg-type]

    infos = _await(
        loop, source.probe_many("https://youtube.com/watch?v=b&list=WL", loop=loop)
    )

    assert [info.title for info in infos] == ["selected"]
    assert video.calls == [("https://youtube.com/watch?v=b", False)]


# -- threading invariant -----------------------------------------------------


def test_probe_runs_extract_info_off_the_event_loop_thread(loop) -> None:
    """``yt_dlp.extract_info`` is synchronous; running it on the asyncio
    thread would stall Discord heartbeats. This pins the run_in_executor
    contract so a future refactor can't quietly regress it.
    """
    capture = ThreadCapturingYoutubeDL()
    main_thread = threading.current_thread()

    _await(loop, TrackSource(capture).probe("q", loop=loop))  # type: ignore[arg-type]

    assert capture.thread is not None
    assert capture.thread is not main_thread


def test_cookie_save_error_does_not_discard_successful_extraction(monkeypatch) -> None:
    import services.track_source as module
    from services.ytdl_session_pool import YtdlSessionPool

    class Session:
        def __init__(self, params: dict[str, str]) -> None:
            self.params = params

        def extract_info(self, query: str, *, download: bool) -> dict[str, str]:
            return {"url": query}

        def save_cookies(self) -> None:
            raise PermissionError("read-only cookies")

        def close(self) -> None:
            pass

    monkeypatch.setattr(module.yt_dlp, "YoutubeDL", Session)
    pool = YtdlSessionPool(logging.getLogger("test.cookies"))

    assert pool.extract(Session({"cookiefile": "cookies.txt"}), "q") == {"url": "q"}
    pool.close()


def test_cookie_extractions_can_overlap(monkeypatch) -> None:
    import services.track_source as module
    from services.ytdl_session_pool import YtdlSessionPool

    barrier = threading.Barrier(2, timeout=1)

    class Session:
        def __init__(self, params: dict[str, str]) -> None:
            self.params = params

        def extract_info(self, query: str, *, download: bool) -> dict[str, str]:
            barrier.wait()
            return {"url": query}

        def close(self) -> None:
            pass

        def save_cookies(self) -> None:
            pass

    monkeypatch.setattr(module.yt_dlp, "YoutubeDL", Session)
    extractor = Session({"cookiefile": "cookies.txt"})
    pool = YtdlSessionPool(logging.getLogger("test.cookies"))

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
        a = workers.submit(pool.extract, extractor, "a")
        b = workers.submit(pool.extract, extractor, "b")
        assert a.result() == {"url": "a"}
        assert b.result() == {"url": "b"}
    pool.close()


# --- cookie_ytdl_opts --------------------------------------------------------


def test_cookie_opts_empty_when_file_missing(tmp_path) -> None:
    assert cookie_ytdl_opts(str(tmp_path / "nope.txt")) == {}


def test_cookie_opts_empty_when_file_is_blank(tmp_path) -> None:
    # The repo ships an empty cookies.txt placeholder; yt-dlp would choke
    # on a zero-byte Netscape file, so treat it as "no cookies".
    blank = tmp_path / "cookies.txt"
    blank.write_text("")
    assert cookie_ytdl_opts(str(blank)) == {}


def test_cookie_opts_points_at_non_empty_file(tmp_path) -> None:
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    assert cookie_ytdl_opts(str(cookies)) == {"cookiefile": str(cookies)}


def test_cookie_opts_reads_path_from_env(tmp_path, monkeypatch) -> None:
    cookies = tmp_path / "from-env.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setenv("YTDL_COOKIES_FILE", str(cookies))
    assert cookie_ytdl_opts() == {"cookiefile": str(cookies)}


# -- resolve_stream_url: 403 preflight + retry -------------------------------


class FakeStreamStatusProbe:
    """Scripted ``StreamStatusProbe``: returns statuses in order, records calls."""

    def __init__(self, statuses: list[int]) -> None:
        self._statuses = list(statuses)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str]) -> int:
        self.calls.append((url, dict(headers)))
        return self._statuses.pop(0)


class CountingYoutubeDL:
    """Returns a distinct stream URL per ``extract_info`` call."""

    def __init__(self) -> None:
        self.calls = 0

    def extract_info(self, query: str, *, download: bool = True) -> dict[str, Any]:
        self.calls += 1
        return {
            "title": "t",
            "url": f"stream://{self.calls}",
            "http_headers": {"User-Agent": "UA"},
        }


def test_resolve_returns_first_url_when_preflight_accepts(loop) -> None:
    ytdl = CountingYoutubeDL()
    probe = FakeStreamStatusProbe([206])
    src = TrackSource(ytdl, stream_status=probe)  # type: ignore[arg-type]

    url = _await(loop, src.resolve_stream_url("q", loop=loop))

    assert url == "stream://1"
    assert ytdl.calls == 1


def test_resolve_re_extracts_until_a_url_is_accepted(loop) -> None:
    """A 403'd URL stays 403; only a *fresh* extraction gets a new verdict."""
    ytdl = CountingYoutubeDL()
    probe = FakeStreamStatusProbe([403, 403, 206])
    src = TrackSource(ytdl, stream_status=probe)  # type: ignore[arg-type]

    url = _await(loop, src.resolve_stream_url("q", loop=loop))

    assert url == "stream://3"
    assert [u for u, _ in probe.calls] == ["stream://1", "stream://2", "stream://3"]


def test_resolve_passes_extractor_http_headers_to_probe(loop) -> None:
    probe = FakeStreamStatusProbe([206])
    src = TrackSource(CountingYoutubeDL(), stream_status=probe)  # type: ignore[arg-type]

    _await(loop, src.resolve_stream_url("q", loop=loop))

    assert probe.calls[0][1] == {"User-Agent": "UA"}


def test_resolve_raises_after_exhausting_attempts(loop) -> None:
    ytdl = CountingYoutubeDL()
    probe = FakeStreamStatusProbe([403, 403, 403])
    src = TrackSource(ytdl, stream_status=probe)  # type: ignore[arg-type]

    with pytest.raises(StreamRejectedError, match=r"'q' was rejected .* 3 attempts"):
        _await(loop, src.resolve_stream_url("q", loop=loop))
    assert ytdl.calls == 3


def test_resolve_retries_on_server_error(loop) -> None:
    ytdl = CountingYoutubeDL()
    probe = FakeStreamStatusProbe([503, 206])
    src = TrackSource(ytdl, stream_status=probe)  # type: ignore[arg-type]

    assert _await(loop, src.resolve_stream_url("q", loop=loop)) == "stream://2"
    assert ytdl.calls == 2


def test_resolve_backs_off_after_rate_limit(loop, monkeypatch) -> None:
    import services.track_source as module

    delays: list[float] = []

    async def record_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(module.asyncio, "sleep", record_sleep)
    source = TrackSource(
        CountingYoutubeDL(), stream_status=FakeStreamStatusProbe([429, 429, 206])
    )  # type: ignore[arg-type]

    assert _await(loop, source.resolve_stream_url("q", loop=loop)) == "stream://3"
    assert delays == [1.0, 2.0]


def test_old_prefetch_is_revalidated_and_reused(loop) -> None:
    import time

    from services.track_source import ResolvedStream

    ytdl = CountingYoutubeDL()
    source = TrackSource(ytdl, stream_status=FakeStreamStatusProbe([206]))  # type: ignore[arg-type]
    source._prepared["q"] = (
        time.monotonic() - 301,
        ResolvedStream("stream://cached", {}),
    )

    stream = _await(loop, source._stream_for_playback("q", loop=loop))

    assert stream.url == "stream://cached"
    assert ytdl.calls == 0


def test_rejected_prefetch_falls_back_to_fresh_resolution(loop) -> None:
    import time

    from services.track_source import ResolvedStream

    ytdl = CountingYoutubeDL()
    source = TrackSource(ytdl, stream_status=FakeStreamStatusProbe([403, 206]))  # type: ignore[arg-type]
    source._prepared["q"] = (time.monotonic(), ResolvedStream("stream://old", {}))

    stream = _await(loop, source._stream_for_playback("q", loop=loop))

    assert stream.url == "stream://1"
    assert ytdl.calls == 1


def test_prefetch_cancel_keeps_other_guilds_subscription(loop) -> None:
    source = TrackSource(CountingYoutubeDL())  # type: ignore[arg-type]
    source.prefetch("q", loop=loop, guild_id=1)
    source.prefetch("q", loop=loop, guild_id=2)
    task = source._inflight["q"]

    source.cancel_prefetch("q", guild_id=1)
    assert not task.cancelled()

    source.cancel_prefetch("q", guild_id=2)
    _await(loop, asyncio.sleep(0))
    assert task.cancelled()


def test_failed_prefetch_is_not_retried_on_every_queue_edit(loop) -> None:
    fake = FakeYoutubeDL(RuntimeError("unavailable"))
    source = TrackSource(fake)  # type: ignore[arg-type]
    source.prefetch("q", loop=loop, guild_id=1)
    _await(loop, asyncio.sleep(0.02))

    for _ in range(5):
        source.prefetch("q", loop=loop, guild_id=1)
    _await(loop, asyncio.sleep(0.02))

    assert fake.calls == [("q", False)]
    source.close()


def test_cancelled_extractions_keep_slot_until_worker_finishes() -> None:
    async def scenario() -> None:
        source = TrackSource(CountingYoutubeDL())  # type: ignore[arg-type]
        release = threading.Event()
        active = 0
        maximum = 0
        started = 0

        def slow_extract() -> int:
            nonlocal active, maximum, started
            active += 1
            started += 1
            maximum = max(maximum, active)
            assert release.wait(2)
            active -= 1
            return started

        loop = asyncio.get_running_loop()
        tasks = [
            asyncio.create_task(source._blocking(loop, slow_extract)) for _ in range(4)
        ]
        try:
            for _ in range(100):
                if started == 4:
                    break
                await asyncio.sleep(0.001)
            assert started == 4
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            fifth = asyncio.create_task(source._blocking(loop, slow_extract))
            await asyncio.sleep(0.02)
            assert started == 4
            release.set()
            await asyncio.sleep(0.05)
            assert started == 5, (started, active, maximum)
            await asyncio.wait_for(fifth, 1)
            assert maximum == 4
        finally:
            release.set()
            source.close()

    asyncio.run(scenario())


def test_resolve_raises_when_payload_has_no_url(loop) -> None:
    fake = FakeYoutubeDL({"title": "no-url"})
    src = TrackSource(fake, stream_status=FakeStreamStatusProbe([206]))  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="no streamable URL for 'q'"):
        _await(loop, src.resolve_stream_url("q", loop=loop))


def test_resolve_runs_probe_off_the_event_loop_thread(loop) -> None:
    seen: list[threading.Thread] = []

    def probe(url: str, headers: dict[str, str]) -> int:
        seen.append(threading.current_thread())
        return 206

    src = TrackSource(CountingYoutubeDL(), stream_status=probe)  # type: ignore[arg-type]
    _await(loop, src.resolve_stream_url("q", loop=loop))

    assert seen and seen[0] is not threading.current_thread()


# --- pot_provider_ytdl_opts --------------------------------------------------


def test_pot_provider_opts_empty_when_unconfigured(monkeypatch) -> None:
    monkeypatch.delenv("YTDL_POT_PROVIDER_URL", raising=False)
    assert pot_provider_ytdl_opts() == {}


def test_pot_provider_opts_point_plugin_at_url_and_force_fetch() -> None:
    # Without fetch_pot=always yt-dlp never requests a token for web_embedded.
    assert pot_provider_ytdl_opts("http://bgutil:4416") == {
        "extractor_args": {
            "youtube": {"fetch_pot": ["always"]},
            "youtubepot-bgutilhttp": {"base_url": ["http://bgutil:4416"]},
        }
    }


def test_pot_provider_opts_read_url_from_env(monkeypatch) -> None:
    monkeypatch.setenv("YTDL_POT_PROVIDER_URL", "http://env:4416")
    assert pot_provider_ytdl_opts()["extractor_args"]["youtubepot-bgutilhttp"] == {
        "base_url": ["http://env:4416"]
    }


# --- evict_cached_po_tokens ---------------------------------------------------


def test_evict_clears_yt_dlp_global_po_token_cache() -> None:
    from yt_dlp.extractor.youtube.pot._builtin.memory_cache import (
        initialize_global_cache,
    )

    cache, lock, _max_size = initialize_global_cache(25)
    with lock:
        cache["web_embedded:gvs:vid"] = ("token", 2**40)

    evict_cached_po_tokens()

    assert cache == {}


def test_resolve_evicts_po_tokens_between_rejected_attempts(loop, monkeypatch) -> None:
    import services.track_source as track_source_module

    evictions: list[int] = []
    monkeypatch.setattr(
        track_source_module, "evict_cached_po_tokens", lambda: evictions.append(1)
    )
    probe = FakeStreamStatusProbe([403, 403, 206])
    src = TrackSource(CountingYoutubeDL(), stream_status=probe)  # type: ignore[arg-type]

    _await(loop, src.resolve_stream_url("q", loop=loop))

    # One eviction per rejection, none after the accepted URL.
    assert len(evictions) == 2


# -- resolve_stream_url: extractor cascade -----------------------------------


class UnavailableYoutubeDL:
    """Mimics a catalogue-restricted client (web_music) for an ordinary video."""

    def __init__(self) -> None:
        self.calls = 0

    def extract_info(self, query: str, *, download: bool = True) -> dict[str, Any]:
        self.calls += 1
        raise ValueError("Video unavailable. This video is not available")


def test_cascade_uses_first_extractor_when_it_succeeds(loop) -> None:
    first, second = CountingYoutubeDL(), CountingYoutubeDL()
    src = TrackSource(
        FakeYoutubeDL({}),  # type: ignore[arg-type]
        stream_status=FakeStreamStatusProbe([206]),
        stream_ytdls=[first, second],  # type: ignore[list-item]
    )

    _await(loop, src.resolve_stream_url("q", loop=loop))

    assert (first.calls, second.calls) == (1, 0)


def test_cascade_falls_through_when_first_extractor_cannot_resolve(loop) -> None:
    first, second = UnavailableYoutubeDL(), CountingYoutubeDL()
    src = TrackSource(
        FakeYoutubeDL({}),  # type: ignore[arg-type]
        stream_status=FakeStreamStatusProbe([206]),
        stream_ytdls=[first, second],  # type: ignore[list-item]
    )

    url = _await(loop, src.resolve_stream_url("q", loop=loop))

    assert url == "stream://1"
    # One failed extraction is enough to move on — no 403-style retries.
    assert (first.calls, second.calls) == (1, 1)


def test_cascade_falls_through_after_first_extractor_exhausts_403s(loop) -> None:
    first, second = CountingYoutubeDL(), CountingYoutubeDL()
    src = TrackSource(
        FakeYoutubeDL({}),  # type: ignore[arg-type]
        stream_status=FakeStreamStatusProbe([403, 403, 403, 206]),
        stream_ytdls=[first, second],  # type: ignore[list-item]
    )

    _await(loop, src.resolve_stream_url("q", loop=loop))

    assert (first.calls, second.calls) == (3, 1)


def test_cascade_surfaces_last_extractor_error(loop) -> None:
    first, second = UnavailableYoutubeDL(), CountingYoutubeDL()
    src = TrackSource(
        FakeYoutubeDL({}),  # type: ignore[arg-type]
        stream_status=FakeStreamStatusProbe([403, 403, 403]),
        stream_ytdls=[first, second],  # type: ignore[list-item]
    )

    with pytest.raises(StreamRejectedError, match="HTTP 403 on all 3 attempts"):
        _await(loop, src.resolve_stream_url("q", loop=loop))


def test_probe_never_uses_the_stream_cascade(loop) -> None:
    metadata = FakeYoutubeDL({"title": "meta", "url": "u"})
    restricted = UnavailableYoutubeDL()
    src = TrackSource(metadata, stream_ytdls=[restricted])  # type: ignore[arg-type]

    info = _await(loop, src.probe("q", loop=loop))

    assert info.title == "meta"
    assert restricted.calls == 0


def test_external_url_skips_youtube_music_extractor(loop) -> None:
    first, second = UnavailableYoutubeDL(), CountingYoutubeDL()
    source = TrackSource(  # type: ignore[arg-type]
        FakeYoutubeDL({}),
        stream_status=FakeStreamStatusProbe([206]),
        stream_ytdls=[first, second],  # type: ignore[list-item]
    )

    _await(loop, source.resolve_stream_url("https://example.org/audio", loop=loop))

    assert (first.calls, second.calls) == (0, 1)


def test_watch_playlist_starts_at_requested_video(loop) -> None:
    playlist = FakeYoutubeDL(
        {
            "entries": [
                {"title": "A", "url": "https://youtube.com/watch?v=a"},
                {"title": "B", "url": "https://youtube.com/watch?v=b"},
                {"title": "C", "url": "https://youtube.com/watch?v=c"},
            ]
        }
    )
    source = TrackSource(playlist, playlist_ytdl=playlist)  # type: ignore[arg-type]

    infos = _await(
        loop,
        source.probe_many("https://youtube.com/watch?v=b&list=xyz", loop=loop),
    )

    assert [info.title for info in infos] == ["B", "C"]


def test_watch_video_beyond_playlist_cap_still_starts_selected_video(loop) -> None:
    playlist = FakeYoutubeDL(
        {"entries": [{"title": "A", "url": "https://youtube.com/watch?v=a"}]}
    )
    single = FakeYoutubeDL(
        {"title": "Selected", "webpage_url": "https://youtube.com/watch?v=z"}
    )
    source = TrackSource(single, playlist_ytdl=playlist)  # type: ignore[arg-type]

    infos = _await(
        loop,
        source.probe_many("https://youtube.com/watch?v=z&list=xyz", loop=loop),
    )

    assert [info.title for info in infos] == ["Selected"]
    assert single.calls == [("https://youtube.com/watch?v=z", False)]


class FakeAudioSource(discord.AudioSource):
    def __init__(self, url: str, **opts: str) -> None:
        self.url = url
        self.opts = opts
        self._current_error: Exception | None = RuntimeError("ffmpeg failed")

    def read(self) -> bytes:
        return b""

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        pass


class FakeEmptyAudioSource(FakeAudioSource):
    def __init__(self, url: str, **opts: str) -> None:
        super().__init__(url, **opts)
        self._current_error = None


def test_build_audio_passes_headers_and_exposes_error(loop, monkeypatch) -> None:
    monkeypatch.setattr(discord, "FFmpegPCMAudio", FakeAudioSource)
    source = TrackSource(  # type: ignore[arg-type]
        CountingYoutubeDL(), stream_status=FakeStreamStatusProbe([206])
    )

    audio = _await(loop, source.build_audio("q", loop=loop, volume=0.5))

    assert isinstance(audio, MonitoredAudio)
    assert "User-Agent: UA\r\n" in audio.original.opts["before_options"]
    assert str(audio._current_error) == "ffmpeg failed"


def test_prefetch_reuses_one_resolution_at_playback(loop, monkeypatch) -> None:
    monkeypatch.setattr(discord, "FFmpegPCMAudio", FakeAudioSource)
    extractor = CountingYoutubeDL()
    source = TrackSource(  # type: ignore[arg-type]
        extractor, stream_status=FakeStreamStatusProbe([206, 206])
    )
    source.prefetch("q", loop=loop)

    _await(loop, source.build_audio("q", loop=loop, volume=0.5))

    assert extractor.calls == 1


def test_zero_frame_source_reports_failure(loop, monkeypatch) -> None:
    monkeypatch.setattr(discord, "FFmpegPCMAudio", FakeEmptyAudioSource)
    source = TrackSource(  # type: ignore[arg-type]
        CountingYoutubeDL(), stream_status=FakeStreamStatusProbe([206])
    )

    audio = _await(loop, source.build_audio("q", loop=loop, volume=0.5))
    assert audio.read() == b""
    assert str(audio._current_error) == "FFmpeg returned no audio frames"


def test_single_and_playlist_extractors_have_bounded_item_counts() -> None:
    assert _YTDL_OPTS["playlist_items"] == "1"
    assert _PLAYLIST_YTDL_OPTS["playlist_items"] == "1-100"
    assert "nocheckcertificate" not in _YTDL_OPTS


def test_default_extractors_use_python_logger() -> None:
    source = TrackSource.with_defaults()
    try:
        assert isinstance(source._ytdl.params["logger"], logging.Logger)
        assert isinstance(source._playlist_ytdl.params["logger"], logging.Logger)
    finally:
        source.close()


class FakeCookieSession:
    sessions: ClassVar[list[FakeCookieSession]] = []

    def __init__(self, params: dict[str, str]) -> None:
        self.params = params
        self.closed = False
        self.saved = 0
        self.extract_calls = 0
        self.sessions.append(self)

    def __enter__(self) -> FakeCookieSession:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.closed = True

    def close(self) -> None:
        if self.params.get("cookiefile"):
            self.saved += 1
        self.closed = True

    def save_cookies(self) -> None:
        self.saved += 1

    def extract_info(self, query: str, *, download: bool) -> dict[str, str]:
        self.extract_calls += 1
        return {"title": query}


def test_cookie_extraction_closes_session_to_save_rotation(monkeypatch) -> None:
    import services.track_source as source_module
    from services.ytdl_session_pool import YtdlSessionPool

    FakeCookieSession.sessions.clear()
    monkeypatch.setattr(source_module.yt_dlp, "YoutubeDL", FakeCookieSession)
    original = FakeCookieSession({"cookiefile": "cookies.txt"})
    pool = YtdlSessionPool(logging.getLogger("test.cookies"))

    result = pool.extract(original, "song")
    second = pool.extract(original, "another")

    assert result == {"title": "song"}
    assert second == {"title": "another"}
    assert len(FakeCookieSession.sessions) == 2
    assert FakeCookieSession.sessions[-1].extract_calls == 2
    assert FakeCookieSession.sessions[-1].saved == 2
    pool.close()
    assert FakeCookieSession.sessions[-1].closed
    assert FakeCookieSession.sessions[-1].saved == 2


# --- player_client_ytdl_opts -------------------------------------------------


def test_player_client_opts_none_returns_base_unchanged() -> None:
    base = {
        "format": "bestaudio",
        "extractor_args": {"youtube": {"fetch_pot": ["always"]}},
    }
    assert player_client_ytdl_opts(base, None) is base


def test_player_client_opts_deep_merge_keeps_pot_settings() -> None:
    base = {
        "format": "bestaudio",
        "extractor_args": {
            "youtube": {"fetch_pot": ["always"]},
            "youtubepot-bgutilhttp": {"base_url": ["http://bgutil:4416"]},
        },
    }

    opts = player_client_ytdl_opts(base, "web_music")

    assert opts["format"] == "bestaudio"
    assert opts["extractor_args"] == {
        "youtube": {"fetch_pot": ["always"], "player_client": ["web_music"]},
        "youtubepot-bgutilhttp": {"base_url": ["http://bgutil:4416"]},
    }
    # Input must not be mutated: it is shared by every cascade entry.
    assert "player_client" not in base["extractor_args"]["youtube"]
