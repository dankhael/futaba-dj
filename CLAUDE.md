# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Run

- Local: `pip install -r requirements.txt`, ensure `ffmpeg` is on PATH, set `DISCORD_TOKEN`, then `python bot.py`.
- Dev extras (tests + lint): `pip install -r requirements-dev.txt`.
- Docker: `docker build -t futaba_dj .` then `docker run -e DISCORD_TOKEN=... futaba_dj`. The image installs ffmpeg via apt.

## Lint / Format / Test

- Tests: `python -m pytest`
- Lint: `python -m ruff check .`
- Format: `python -m black .` (check-only: `python -m black --check .`)
- Tooling config lives in [pyproject.toml](pyproject.toml).

## Architecture

Discord music bot built on `discord.py[voice]` with `commands.Bot` (prefix `!`). Layered into:

- [bot.py](bot.py) — entry point: intents, env, loads cogs, runs the client.
- [cogs/help_command.py](cogs/help_command.py) — help argument resolution and command visibility.
- [cogs/help_view.py](cogs/help_view.py) — category navigation and private command selection.
- [services/help_catalog.py](services/help_catalog.py) — ordered categories and command grouping.
- [services/help_embeds.py](services/help_embeds.py) — help page and command detail embeds.
- [cogs/music.py](cogs/music.py) — `Music` cog playback, voice lifecycle, `play`, `playnext`, and `stop`.
- [cogs/music_commands.py](cogs/music_commands.py) — inherited queue and simple playback commands.
- [cogs/music_voice.py](cogs/music_voice.py) — inherited voice state listener, reconnect handling, and empty-channel grace period.
- [services/track_source.py](services/track_source.py) — `TrackSource`, the yt-dlp + FFmpeg adapter owned by this project. `probe()` gets queue metadata, `prefetch()` resolves the next URL, and `build_audio()` starts FFmpeg from a recent URL or resolves a fresh one.
- [services/track_metadata.py](services/track_metadata.py) and [services/track_types.py](services/track_types.py) — pure track mapping, URL selection, and value types.
- [services/ytdl_config.py](services/ytdl_config.py) — yt-dlp option sets, cookie path, and PO Token provider configuration.
- [services/ytdl_session_pool.py](services/ytdl_session_pool.py) — exclusive reusable yt-dlp sessions; cookie writes are serialized after extraction.
- [services/cookie_store.py](services/cookie_store.py) — detects external cookie replacement and atomically saves rotated cookies only when a session changed them.
- [services/loop_control.py](services/loop_control.py) — loop-mode transitions and failure handling.
- [services/po_token_cache.py](services/po_token_cache.py) — best-effort yt-dlp PO Token cache eviction after CDN refusal.
- [services/guild_queue.py](services/guild_queue.py) — pure-data per-guild `GuildQueue` (loop modes, volume, FIFO + front-jump + remove + shuffle) and a `GuildQueueRegistry` keyed by `guild.id`. No discord/asyncio imports here so the queue is unit-testable in isolation.

Audio pipeline: `TrackSource._extract` runs yt-dlp's blocking `extract_info` in an isolated worker so Discord heartbeats and asyncio DNS work remain responsive. It borrows an exclusive reusable session, then streams the resolved direct URL through `discord.FFmpegPCMAudio` wrapped in `PCMVolumeTransformer`. Streaming only — files are not downloaded.

Auto-advance: `voice_client.play(after=...)` fires its callback on a discord.py audio thread (not the asyncio loop), so the cog hops back via `asyncio.run_coroutine_threadsafe`. Broken tracks are skipped in a loop (not recursion) so a streak of failures cannot blow the stack.

The FFmpeg `before_options` (`-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5`) exist because yt-dlp's resolved URLs frequently drop mid-stream; do not remove them when editing FFmpeg flags. `message_content` is a privileged intent and must be enabled in the Discord developer portal for `!`-prefix commands to fire.

## Code style

- Functions: 4-20 lines. Split if longer.
- Files: under 500 lines. Split by responsibility.
- One thing per function, one responsibility per module (SRP).
- Names: specific and unique. Avoid `data`, `handler`, `Manager`.
  Prefer names that return <5 grep hits in the codebase.
- Types: explicit. No `Any`, no bare `dict`/`Dict`, no untyped functions.
- No code duplication. Extract shared logic into a function/module.
- Early returns over nested ifs. Max 2 levels of indentation.
- Exception messages must include the offending value and expected shape.

## Comments

- Keep your own comments. Don't strip them on refactor — they carry
  intent and provenance.
- Write WHY, not WHAT. Skip `# increment counter` above `i += 1`.
- Docstrings on public functions: intent + one usage example.
- Reference issue numbers / commit SHAs when a line exists because
  of a specific bug or upstream constraint.

## Tests

- Run all tests: `python -m pytest`. A single test file:
  `python -m pytest tests/test_guild_queue.py -v`.
- Pure-data modules (e.g. `services/guild_queue.py`) keep discord/yt-dlp
  out of their imports so their tests don't need the voice stack.
- Every new function gets a test. Bug fixes get a regression test.
- Mock external I/O (Discord API, yt-dlp, FFmpeg, filesystem) with named
  fake classes (e.g. `FakeYoutubeDL`), not inline stubs.
- Tests must be F.I.R.S.T: fast, independent, repeatable,
  self-validating, timely.
- For tests that exercise retry or playback loops, cap fake attempts so a
  regression fails after a fixed number of iterations. `asyncio.wait_for`
  cannot stop a coroutine that never yields to the event loop.
- Run a new loop regression with an external time and memory limit, for
  example `bash -c 'ulimit -v 1048576; timeout -k 2s 10s python -m pytest tests/test_music_playback.py -q'`.
  After an interrupted run, verify the actual pytest PID has exited using a
  host-visible process list; a tool session ending does not prove that its
  child process stopped.

## Dependencies

- Inject dependencies through constructor/parameter, not global/import.
- Wrap third-party libs behind a thin interface owned by this project.

## Structure

- Follow the framework's convention (`discord.py` cogs/commands layout
  if the bot grows beyond a single file).
- Prefer small focused modules over god files.
- Predictable paths: cogs/, services/, tests/, etc.

## Formatting

- Use the language default formatter (`black` for Python). Don't discuss
  style beyond that.
- Lint with `ruff` (config in `pyproject.toml`: pyflakes, pycodestyle,
  isort, bugbear, pyupgrade, simplify, ruff-specific).

## Logging

- Structured JSON when logging for debugging / observability.
- Plain text only for user-facing CLI output.
