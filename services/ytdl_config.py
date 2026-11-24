"""yt-dlp option sets and environment-backed configuration."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import cast

YtdlOption = str | bool | dict[str, dict[str, list[str]]] | logging.Logger

# Stream extractors are tried in this order; ``None`` means yt-dlp's default
# client selection. web_music served 20/20 URLs on the VPS (2026-09-19) but
# only knows the YouTube Music catalogue — everything else comes back
# "Video unavailable" and falls through to the default (web_embedded), which
# knows every video but loses the 403 lottery about half the time.
_STREAM_CLIENT_CASCADE: tuple[str | None, ...] = ("web_music", None)


_YTDL_OPTS: dict[str, YtdlOption] = {
    "format": "bestaudio/best",
    "restrictfilenames": True,
    "noplaylist": True,
    "ignoreerrors": False,
    "logtostderr": False,
    "quiet": True,
    "no_warnings": True,
    "default_search": "auto",
    "source_address": "0.0.0.0",  # ipv6 routes are flaky from some hosts
    "playlist_items": "1",
}


# Playlist enumeration uses extract_flat so we don't pay the per-video
# extraction cost for 100-item playlists; each track's stream URL is
# resolved lazily at playback time by ``build_audio``.
_PLAYLIST_YTDL_OPTS: dict[str, YtdlOption] = {
    **_YTDL_OPTS,
    "noplaylist": False,
    "extract_flat": "in_playlist",
    "ignoreerrors": True,  # skip private/deleted videos instead of aborting
    "playlist_items": "1-100",
}


# YouTube answers datacenter IPs (e.g. the VPS) with "Sign in to confirm
# you're not a bot" for every player_client; the only reliable workaround
# is a Netscape cookies.txt from a logged-in account. Optional so local
# runs on residential IPs keep working without one.
_COOKIES_FILE_ENV = "YTDL_COOKIES_FILE"
_DEFAULT_COOKIES_FILE = "cookies.txt"

# Even with cookies, web_embedded stream URLs need a GVS PO Token or the CDN
# refuses ~half of them with 403. The bgutil-ytdlp-pot-provider plugin
# (requirements.txt) fetches tokens from its companion server, whose URL
# comes from this env var (docker-compose.yml). Optional: local runs on a
# residential IP work without it.
_POT_PROVIDER_URL_ENV = "YTDL_POT_PROVIDER_URL"


def cookie_ytdl_opts(path: str | None = None) -> dict[str, str]:
    """Return ``{"cookiefile": path}`` when a non-empty cookies file exists.

    Example::

        opts = {**_YTDL_OPTS, **cookie_ytdl_opts()}
    """
    resolved = path or os.environ.get(_COOKIES_FILE_ENV, _DEFAULT_COOKIES_FILE)
    cookie_path = Path(resolved)
    if not cookie_path.is_file() or cookie_path.stat().st_size == 0:
        return {}
    return {"cookiefile": str(cookie_path)}


def pot_provider_ytdl_opts(url: str | None = None) -> dict[str, YtdlOption]:
    """Return yt-dlp ``extractor_args`` pointing the bgutil plugin at ``url``.

    Empty when no provider URL is configured, so the plugin (if installed)
    falls back to its own default and plain installs are unaffected.

    Example::

        opts = {**_YTDL_OPTS, **pot_provider_ytdl_opts("http://bgutil:4416")}
    """
    resolved = url or os.environ.get(_POT_PROVIDER_URL_ENV, "")
    if not resolved:
        return {}
    return {"extractor_args": _pot_extractor_args(resolved)}


def _pot_extractor_args(url: str) -> dict[str, dict[str, list[str]]]:
    # yt-dlp's Python API takes extractor-arg values as lists of strings.
    # fetch_pot=always is essential: web_embedded has no GVS PO Token policy
    # in yt-dlp, so the default "auto" never asks the provider for one and
    # the 403s continue even with the sidecar running (verified on the VPS).
    return {
        "youtube": {"fetch_pot": ["always"]},
        "youtubepot-bgutilhttp": {"base_url": [url]},
    }


def player_client_ytdl_opts(
    base: dict[str, YtdlOption], client: str | None
) -> dict[str, YtdlOption]:
    """Return ``base`` with ``youtube:player_client`` pinned to ``client``.

    ``None`` returns ``base`` untouched (yt-dlp picks its default clients).
    Deep-merges into any existing ``extractor_args`` so the PO Token
    provider settings survive.

    Example::

        opts = player_client_ytdl_opts({**_YTDL_OPTS, **cookies}, "web_music")
    """
    if client is None:
        return base
    extractor_args = cast(
        dict[str, dict[str, list[str]]], base.get("extractor_args", {})
    ).copy()
    youtube_args = {**extractor_args.get("youtube", {}), "player_client": [client]}
    return {**base, "extractor_args": {**extractor_args, "youtube": youtube_args}}
