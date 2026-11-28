# futaba_dj

A Discord music bot that streams audio from YouTube (and any other [yt-dlp](https://github.com/yt-dlp/yt-dlp)–supported source) into a voice channel, with a per-guild queue, loop modes, and the usual playback controls.

## Commands

All commands use the `!` prefix.

For a YouTube `watch?v=...&list=...` or `youtu.be/ID?list=...` link,
playback starts at the selected video. If it lies beyond the first 100
playlist entries, or the playlist is unavailable, only that video is queued.

| Command | Aliases | Description |
| --- | --- | --- |
| `!help [command\|category]` | | Opens interactive category pages or shows command details. |
| `!join` | | Joins the voice channel of the caller. |
| `!play <url>` | | Streams a URL or search query. Enqueues up to 100 playlist entries. |
| `!playnext <url>` | | Inserts a track at the front of the queue (plays next). |
| `!skip` | `!next` | Skips the current track; the queue advances automatically. |
| `!pause` | | Pauses playback. |
| `!resume` | | Resumes a paused track. |
| `!stop` | | Stops playback and clears the queue; voice leaves after the idle timeout. |
| `!leave` | | Clears playback and leaves voice immediately. |
| `!queue [page]` | `!q` | Shows the current track and 20 upcoming entries per page. |
| `!nowplaying` | `!np` | Shows the currently-playing track. |
| `!remove <n\|last>` | `!rm` | Removes a queued track by 1-based position, or `last`. |
| `!clear` | | Clears pending tracks (current keeps playing). |
| `!shuffle` | | Shuffles the pending queue. |
| `!loop [off\|track\|queue\|toggle]` | | Sets loop mode. Bare `!loop` cycles modes. |
| `!volume <0..200>` | `!vol` | Sets playback volume in percent. Persists across queued tracks. |

`!help` opens category pages with navigation buttons. Select a command to
see its details privately; `!help <command>` posts details in the channel.

The bot leaves voice after 15 minutes without playback. Paused time counts
as idle time because the bot occupies voice without producing audio; resuming
cancels the timer. Set `IDLE_DISCONNECT_SECONDS` to a positive number to change
the timeout. `!stop` starts the same timer; `!leave` disconnects immediately.

Music replies use embeds. Added Track shows the track link, duration, queue
position and estimated start time; live tracks or unknown durations show
`unknown` for the estimate. Now Playing shows elapsed playback time and a
progress bar. Queue pages show 20 upcoming tracks and their total duration.

## Requirements

- Python 3.10+
- [FFmpeg](https://ffmpeg.org/) on `PATH`
- [Deno](https://deno.com/) on `PATH` for YouTube signature challenges (included in the Docker image)
- A Discord bot token with the **Message Content** privileged intent enabled in the [Discord developer portal](https://discord.com/developers/applications)

## Running locally

```bash
pip install -r requirements.txt
export DISCORD_TOKEN=your-token-here   # Windows (cmd): set DISCORD_TOKEN=...
python bot.py
```

A `.env` file at the repo root with `DISCORD_TOKEN=...` is also picked up automatically (via `python-dotenv`).

## Running with Docker

```bash
cp .env.example .env   # set DISCORD_TOKEN
docker compose build bot
docker compose up -d
docker compose logs -f
```

The image is based on `python:3.12-slim` and includes FFmpeg and Deno 2.9.8.
`requirements.lock` pins runtime packages, including davey 0.1.6, while
`yt-dlp` and `yt-dlp-ejs` track YouTube. The Dockerfile installs the lock.

To refresh only those two package versions, run `scripts/refresh-ytdlp.sh`.
It rebuilds without cache, runs a YouTube extraction smoke test in the new
image, then replaces the bot only if the test succeeds. A weekly cron entry
can call it from this directory; review the logs before relying on it.
The script keeps the prior image as `futaba_dj:previous` and removes only
dangling images labeled for this project. To roll back after a refresh:

```bash
docker tag futaba_dj:previous futaba_dj:stable
docker compose up -d --no-build --force-recreate bot
```

The script is provided but no cron job is installed.
It requires the latest PyPI yt-dlp version during build, so incompatible
fixed dependencies fail the build instead of silently installing an older
yt-dlp. Update the affected pin in `requirements.lock` and retry in that case.
The smoke test uses a temporary copy of `cookie-data/cookies.txt` and the
bgutil PO Token provider, so that cookie file must exist on the VPS.
Ordinary `docker compose build bot` uses the cache and does not refresh
yt-dlp. To update yt-dlp, use the script; a manual `--no-cache` build without
`YTDLP_VERSION` can silently resolve an older compatible yt-dlp.

Example weekly crontab entry (replace the repo path; install manually after
reviewing the smoke test on the host):

```cron
0 4 * * 1 cd /path/to/futaba_dj && ./scripts/refresh-ytdlp.sh >> refresh-ytdlp.log 2>&1
```

To update fixed packages, change their exact versions in
`requirements.lock`, test a clean Docker build, and update the Deno tag in
`Dockerfile` when updating Deno. Keep the provider plugin version equal to
the sidecar tag in `docker-compose.yml`.

### YouTube cookies (required on VPS / datacenter IPs)

YouTube answers datacenter IPs with `Sign in to confirm you're not a bot`
for every yt-dlp player client. The workaround is a logged-in session
exported as a Netscape `cookies.txt` inside `cookie-data/` next to
`docker-compose.yml` (mounted at `/app/cookie-data/cookies.txt`).

1. Use a **throwaway Google account** — YouTube may flag the account.
2. In an **incognito window**, log in to youtube.com, then export cookies
   with the "Get cookies.txt LOCALLY" extension (Chrome/Firefox).
3. Close the incognito window *without* logging out (logging out
   invalidates the exported session).
4. Create `cookie-data/` on the VPS, then copy the export to a temporary
   name there and rename it to `cookies.txt`. For an existing deployment,
   move the old root-level `cookies.txt` into `cookie-data/` before starting
   the updated Compose service. The rename keeps readers from seeing a
   partially uploaded file. A restart is not needed after replacement.

```bash
# On the VPS, once when upgrading from the old file mount:
mkdir -p cookie-data
mv cookies.txt cookie-data/cookies.txt

# For each later rotation, upload under a temporary name, then rename on the VPS:
scp cookies.txt vps:/root/futaba_dj/cookie-data/cookies.new
ssh vps 'mv /root/futaba_dj/cookie-data/cookies.new /root/futaba_dj/cookie-data/cookies.txt'
```

An empty or missing `cookies.txt` is ignored, so local runs on a
residential IP keep working without one. The bot reuses exclusive yt-dlp
sessions, reloads externally replaced cookies, and saves rotations only
when the cookie jar changes. Saves replace the file atomically.

### PO Token provider (fixes silent 403 skips)

Even with cookies, the stream URLs YouTube hands out on a datacenter IP
require a **GVS PO Token**; without one the CDN refuses roughly half of
them with `HTTP 403` — the bot says "Now playing" but FFmpeg dies before
the first frame. `docker-compose.yml` therefore runs a
[`bgutil-ytdlp-pot-provider`](https://github.com/Brainicism/bgutil-ytdlp-pot-provider)
sidecar and points yt-dlp at it via `YTDL_POT_PROVIDER_URL`. Nothing to
configure; run `docker compose build --no-cache bot` then `docker compose up -d`.

Keep the image tag in `docker-compose.yml` and the plugin version in
`requirements.txt` identical — mismatched versions fail silently.

As a second line of defence the bot pre-flights every resolved URL with
a 1-byte ranged GET. Stream URLs are resolved through a client cascade:
`web_music` first (served 100% of URLs in testing, but only knows the
YouTube Music catalogue), then yt-dlp's default `web_embedded` (knows every
video, but even with a PO Token roughly half its URLs are refused), each
re-extracted up to 3 times on 403. Tracks that still cannot stream are
reported in the text channel instead of being skipped silently.

To check the provider is wired up:

```bash
docker compose exec bot yt-dlp -v --cookies /app/cookie-data/cookies.txt \
  --extractor-args "youtube:fetch_pot=always" \
  --extractor-args "youtubepot-bgutilhttp:base_url=http://bgutil-provider:4416" \
  -g https://www.youtube.com/watch?v=dQw4w9WgXcQ 2>&1 | grep "\[pot"
# expect: "Retrieved a gvs PO Token for web_embedded client" — if only the
# "PO Token Providers: bgutil:http-2.0.0" line shows up, no token is being
# fetched (that is what fetch_pot=always fixes)
```

## Development

Install runtime + dev dependencies (pytest, black, ruff):

```bash
pip install -r requirements-dev.txt
```

Common commands:

```bash
python -m pytest          # run the test suite
python -m ruff check .    # lint
python -m black .         # format (use --check for CI)
```

Tooling config lives in [`pyproject.toml`](pyproject.toml).

## Project layout

```
bot.py                       # entry point: intents, env, loads cogs, runs the client
cogs/
  help_command.py            # custom help routing and argument resolution
  help_view.py               # interactive navigation and command selection
  music.py                   # Music cog playback and queue progression
  music_commands.py          # queue and simple playback commands
  music_voice.py             # reconnect and empty voice channel lifecycle
  music_idle.py              # idle voice timeout
  music_play.py              # play and stop commands
services/
  help_catalog.py            # ordered help categories and command grouping
  help_embeds.py             # help page, detail, and menu builders
  track_source.py            # yt-dlp + FFmpeg adapter
  track_metadata.py          # playlist metadata and URL selection
  track_types.py             # TrackInfo and resolved stream values
  ytdl_config.py             # yt-dlp options and environment configuration
  ytdl_session_pool.py       # reusable exclusive yt-dlp sessions
  cookie_store.py            # atomic cookie reload and save
  loop_control.py            # loop mode transitions
  po_token_cache.py          # PO Token retry cache invalidation
  guild_queue.py             # pure-data per-guild queue (GuildQueue, LoopMode, registry)
  playback_clock.py          # playback position excluding pauses
  track_embeds.py            # pure music embed builders
tests/
  test_guild_queue.py        # queue state tests
  test_music_playback.py     # concurrent playback regression tests
  test_stream_preflight.py   # HTTP stream checks
  test_track_source.py       # yt-dlp adapter tests
```

`services/guild_queue.py` deliberately has no `discord` or `yt_dlp` imports so the queue is unit-testable without the voice stack.

## How it works

`TrackSource` is the project's owned wrapper around yt-dlp + FFmpeg. It resolves metadata when a track is queued and pre-resolves the next stream while the current track plays:

1. **`probe(query)`** — runs yt-dlp's blocking `extract_info` inside `loop.run_in_executor` (so the asyncio event loop keeps servicing Discord heartbeats) and returns a `TrackInfo` for queue display.
2. **`prefetch(query)`** — checks the next stream URL ahead of playback and keeps it for up to six hours.
3. **`build_audio(query)`** — rechecks a prefetched URL before playback, resolves a fresh one if it was refused, then hands it to `discord.FFmpegPCMAudio` wrapped in a `PCMVolumeTransformer`. Streaming only — nothing is downloaded to disk.

The FFmpeg invocation includes `-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5` because yt-dlp's resolved URLs frequently drop mid-stream.

When a track ends, `voice_client.play(after=...)` fires its callback on a discord.py audio thread (not the asyncio loop), so the cog hops back to the loop with `asyncio.run_coroutine_threadsafe` and starts the next track. Failed tracks are skipped in a loop (not recursion) so a streak of broken entries can't blow the stack.
