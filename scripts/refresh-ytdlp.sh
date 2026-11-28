#!/usr/bin/env bash
set -euo pipefail

# Require the current PyPI release so pip cannot silently fall back to an
# older yt-dlp when a pinned transitive dependency becomes incompatible.
latest_version="$(python3 -c 'import json, urllib.request; print(json.load(urllib.request.urlopen("https://pypi.org/pypi/yt-dlp/json", timeout=15))["info"]["version"])')"
docker compose build --no-cache --build-arg "YTDLP_VERSION=$latest_version" bot
docker compose run --rm bot yt-dlp --simulate --get-url \
  'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
docker compose up -d bot
