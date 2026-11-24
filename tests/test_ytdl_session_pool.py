"""Cookie persistence regressions across concurrent yt-dlp sessions."""

from __future__ import annotations

import concurrent.futures
import logging
import os
import threading

import yt_dlp

from services.ytdl_session_pool import YtdlSessionPool


def _write_cookie(path, value: str) -> None:
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        f".youtube.com\tTRUE\t/\tFALSE\t0\tSID\t{value}\n"
    )


def _read_cookie(path) -> str:
    return path.read_text().strip().split("\t")[-1]


def test_stale_concurrent_session_does_not_overwrite_rotated_cookie(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "cookies.txt"
    _write_cookie(path, "old")
    both_started = threading.Barrier(2, timeout=2)
    release_stale = threading.Event()

    def extract(session, query: str, *, download: bool) -> dict[str, str]:
        cookie = next(iter(session.cookiejar))
        if query == "rotate":
            cookie.value = "new"
        both_started.wait()
        if query == "stale":
            assert release_stale.wait(2)
        return {"url": query}

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    pool = YtdlSessionPool(logging.getLogger("test.cookies"))
    template = yt_dlp.YoutubeDL({"cookiefile": str(path), "quiet": True})
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
        rotated = workers.submit(pool.extract, template, "rotate")
        stale = workers.submit(pool.extract, template, "stale")
        assert rotated.result(timeout=3) == {"url": "rotate"}
        release_stale.set()
        assert stale.result(timeout=3) == {"url": "stale"}
    assert _read_cookie(path) == "new"
    pool.close()


def test_external_cookie_replacement_is_loaded_on_next_checkout(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "cookies.txt"
    _write_cookie(path, "old")

    def extract(session, query: str, *, download: bool) -> dict[str, str]:
        return {"cookie": next(iter(session.cookiejar)).value}

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    pool = YtdlSessionPool(logging.getLogger("test.cookies"))
    template = yt_dlp.YoutubeDL({"cookiefile": str(path), "quiet": True})
    assert pool.extract(template, "first") == {"cookie": "old"}
    replacement = tmp_path / "replacement.txt"
    _write_cookie(replacement, "external")
    os.replace(replacement, path)

    assert pool.extract(template, "second") == {"cookie": "external"}
    assert _read_cookie(path) == "external"
    pool.close()


def test_inflight_extraction_cannot_save_after_pool_close(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "cookies.txt"
    _write_cookie(path, "old")
    started = threading.Event()
    release = threading.Event()

    def extract(session, query: str, *, download: bool) -> dict[str, str]:
        next(iter(session.cookiejar)).value = "rotated"
        started.set()
        assert release.wait(2)
        return {"url": query}

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    pool = YtdlSessionPool(logging.getLogger("test.cookies"))
    template = yt_dlp.YoutubeDL({"cookiefile": str(path), "quiet": True})
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(pool.extract, template, "wait")
        assert started.wait(2)
        pool.close()
        release.set()
        assert pending.result(timeout=3) == {"url": "wait"}
    assert _read_cookie(path) == "old"


def test_external_replacement_during_extraction_wins(tmp_path, monkeypatch) -> None:
    path = tmp_path / "cookies.txt"
    _write_cookie(path, "old")
    started = threading.Event()
    release = threading.Event()

    def extract(session, query: str, *, download: bool) -> dict[str, str]:
        next(iter(session.cookiejar)).value = "rotated"
        started.set()
        assert release.wait(2)
        return {"url": query}

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    pool = YtdlSessionPool(logging.getLogger("test.cookies"))
    template = yt_dlp.YoutubeDL({"cookiefile": str(path), "quiet": True})
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(pool.extract, template, "wait")
        assert started.wait(2)
        replacement = tmp_path / "replacement.txt"
        _write_cookie(replacement, "external")
        os.replace(replacement, path)
        release.set()
        assert pending.result(timeout=3) == {"url": "wait"}
    assert _read_cookie(path) == "external"
    pool.close()
