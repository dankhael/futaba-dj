#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

# Require the current PyPI release so pip cannot silently fall back to an
# older yt-dlp when a pinned transitive dependency becomes incompatible.
latest_version="${YTDLP_VERSION:-$(python3 -c 'import json, urllib.request; print(json.load(urllib.request.urlopen("https://pypi.org/pypi/yt-dlp/json", timeout=15))["info"]["version"])')}"
candidate_image="futaba_dj:candidate-$$"
override_file="$(mktemp /tmp/futaba-compose.XXXXXX.yml)"
trap 'docker image rm "$candidate_image" >/dev/null 2>&1 || true; rm -f "$override_file"' EXIT
printf 'services:\n  bot:\n    image: %s\n' "$candidate_image" > "$override_file"

docker compose -f docker-compose.yml -f "$override_file" build --no-cache \
  --build-arg "YTDLP_VERSION=$latest_version" bot
docker compose -f docker-compose.yml -f "$override_file" run --rm bot sh -ec '
  smoke_cookie="$(mktemp /tmp/futaba-cookies.XXXXXX)"
  trap '\''rm -f "$smoke_cookie"'\'' EXIT
  cp /app/cookie-data/cookies.txt "$smoke_cookie"
  yt-dlp --simulate --get-url --cookies "$smoke_cookie" \
    --extractor-args "youtube:fetch_pot=always" \
    --extractor-args "youtubepot-bgutilhttp:base_url=http://bgutil-provider:4416" \
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
'
if docker image inspect futaba_dj:stable >/dev/null 2>&1; then
  docker tag futaba_dj:stable futaba_dj:previous
fi
docker tag "$candidate_image" futaba_dj:stable
docker compose up -d --no-build --force-recreate bot
docker image prune -f --filter "label=org.futaba_dj.image=bot"
