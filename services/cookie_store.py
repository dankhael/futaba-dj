"""Atomic cookie persistence for independently leased yt-dlp sessions."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yt_dlp

CookieValues = tuple[tuple[str, str, str, str | None, int | None], ...]


@dataclass(frozen=True)
class CookieSnapshot:
    path: Path
    revision: tuple[int, int, int, int] | None
    values: CookieValues


def _revision(path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def _values(session: yt_dlp.YoutubeDL) -> CookieValues:
    return tuple(
        sorted(
            (cookie.domain, cookie.path, cookie.name, cookie.value, cookie.expires)
            for cookie in session.cookiejar
        )
    )


class CookieStore:
    """Track file revisions so stale workers never replace newer cookies."""

    def __init__(self) -> None:
        self._loaded_revisions: dict[int, tuple[int, int, int, int] | None] = {}

    def checkout(self, session: yt_dlp.YoutubeDL) -> CookieSnapshot | None:
        filename = session.params.get("cookiefile")
        if not filename or not hasattr(session, "cookiejar"):
            return None
        path = Path(filename)
        revision = _revision(path)
        if self._loaded_revisions.get(id(session)) != revision:
            session.cookiejar.clear()
            if revision is not None:
                session.cookiejar.load(str(path))
            self._loaded_revisions[id(session)] = revision
        return CookieSnapshot(path, revision, _values(session))

    def save_if_changed(
        self, session: yt_dlp.YoutubeDL, baseline: CookieSnapshot | None
    ) -> bool:
        if baseline is None:
            session.save_cookies()
            return True
        if _values(session) == baseline.values:
            return False
        if _revision(baseline.path) != baseline.revision:
            return False
        self._save_atomic(session, baseline.path)
        self._loaded_revisions[id(session)] = _revision(baseline.path)
        return True

    @staticmethod
    def _save_atomic(session: yt_dlp.YoutubeDL, path: Path) -> None:
        descriptor, temporary = tempfile.mkstemp(prefix=".cookies-", dir=path.parent)
        os.close(descriptor)
        try:
            session.cookiejar.save(temporary)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
