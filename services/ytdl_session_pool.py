"""Reusable yt-dlp sessions with exclusive checkout per extraction."""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence

import yt_dlp

from services.cookie_store import CookieSnapshot, CookieStore


class YtdlSessionPool:
    """Reuse sessions while keeping each extraction's instance exclusive.

    Example:: ``pool.extract(template, "https://youtu.be/id")``
    """

    def __init__(
        self, logger: logging.Logger, templates: Sequence[yt_dlp.YoutubeDL] = ()
    ) -> None:
        self._logger = logger
        self._templates = list(
            {
                id(item): item
                for item in templates
                if isinstance(item, yt_dlp.YoutubeDL)
            }.values()
        )
        self._available: dict[int, list[yt_dlp.YoutubeDL]] = {}
        self._guard = threading.Lock()
        self._cookie_guard = threading.Lock()
        self._cookies = CookieStore()
        self._closed = False

    def extract(self, template: yt_dlp.YoutubeDL, query: str) -> object:
        if not isinstance(template, yt_dlp.YoutubeDL):
            return template.extract_info(query, download=False)
        session = self._checkout(template)
        try:
            baseline = self._cookies.checkout(session)
            try:
                return session.extract_info(query, download=False)
            finally:
                self._save_cookies(session, baseline)
        finally:
            self._checkin(template, session)

    def _checkout(self, template: yt_dlp.YoutubeDL) -> yt_dlp.YoutubeDL:
        with self._guard:
            if self._closed:
                raise RuntimeError("yt-dlp source is closed; expected an active source")
            available = self._available.get(id(template))
            if available:
                return available.pop()
        return yt_dlp.YoutubeDL(template.params)

    def _save_cookies(
        self, session: yt_dlp.YoutubeDL, baseline: CookieSnapshot | None
    ) -> None:
        if not session.params.get("cookiefile"):
            return
        try:
            with self._cookie_guard:
                if self._closed:
                    return
                self._cookies.save_if_changed(session, baseline)
        except Exception as exc:
            self._logger.warning("yt-dlp cookie save failed: %s", exc)

    def _checkin(self, template: yt_dlp.YoutubeDL, session: yt_dlp.YoutubeDL) -> None:
        with self._guard:
            if not self._closed:
                self._available.setdefault(id(template), []).append(session)
                return
        self._close_session(session)

    def close(self) -> None:
        with self._guard:
            if self._closed:
                return
            self._closed = True
            sessions = [item for pool in self._available.values() for item in pool]
            self._available.clear()
        for session in [*sessions, *self._templates]:
            self._close_session(session)
        self._templates.clear()

    def _close_session(self, session: yt_dlp.YoutubeDL) -> None:
        cookiefile = session.params.get("cookiefile")
        session.params["cookiefile"] = None
        try:
            with self._cookie_guard:
                session.close()
        except Exception as exc:
            self._logger.warning("yt-dlp session close failed: %s", exc)
        finally:
            session.params["cookiefile"] = cookiefile
