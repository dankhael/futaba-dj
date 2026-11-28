#!/usr/bin/env bash
set -euo pipefail

# Rebuild before replacing the live service. The lock keeps every runtime
# package except yt-dlp and yt-dlp-ejs at the reviewed versions.
docker compose build --no-cache bot
docker compose run --rm bot yt-dlp --simulate --get-url \
  'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
docker compose up -d bot
