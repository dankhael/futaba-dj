"""Pure music card and playback position tests."""

import discord

from services.playback_clock import PlaybackClock
from services.track_embeds import (
    MUSIC_COLOR,
    added_track,
    error,
    format_duration,
    now_playing,
    playlist_added,
    queue_page,
    status,
    total_duration,
    track_started,
    wait_seconds,
)
from services.track_types import TrackInfo


def track(title: str, seconds: int) -> TrackInfo:
    return TrackInfo(
        title,
        title,
        seconds,
        f"https://example.com/{title}",
        "alice",
        "https://example.com/avatar",
    )


def test_duration_format_and_unknown_total() -> None:
    assert format_duration(125) == "2:05"
    assert format_duration(3661) == "1:01:01"
    assert total_duration([track("a", 60), track("b", 65)]) == "2:05"
    assert total_duration([track("live", 0)]) == "unknown"


def test_wait_includes_remaining_current_and_preceding_tracks() -> None:
    assert wait_seconds(track("current", 200), 45, [track("next", 60)]) == 215
    assert wait_seconds(track("live", 0), 0, []) is None
    assert wait_seconds(track("current", 200), 45, [track("live", 0)]) is None


def test_added_track_has_positions_link_eta_and_requester() -> None:
    card = added_track(track("song", 125), 2, 3, 215)
    assert card.title == "Added Track"
    assert "https://example.com/song" in card.description
    assert [field.value for field in card.fields] == ["2:05", "3:35", "#2", "#3"]
    assert card.footer.text == "Requested by alice"
    assert card.footer.icon_url == "https://example.com/avatar"
    assert card.color == MUSIC_COLOR


def test_now_playing_progress_and_live() -> None:
    card = now_playing(track("song", 120), 60)
    assert card.fields[0].name == "Progress"
    assert "1:00 / 2:00" in card.fields[0].value
    assert "LIVE" in now_playing(track("live", 0), 60).fields[0].value


def test_track_started_shows_duration_without_progress() -> None:
    card = track_started(track("song", 125))
    assert card.title == "Now Playing"
    assert [(field.name, field.value) for field in card.fields] == [
        ("Duration", "2:05")
    ]
    assert track_started(track("live", 0)).fields[0].value == "unknown"


def test_playlist_and_queue_pages_show_totals() -> None:
    tracks = [track(f"song{i}", 60) for i in range(21)]
    playlist = playlist_added(tracks, 3)
    queue = queue_page(track("current", 120), tracks, 2)
    assert [field.value for field in playlist.fields] == ["21", "21:00", "#3"]
    assert "song20" in queue.description
    assert "song0" not in queue.description
    assert queue.footer.text == "Page 2/2 · 21 upcoming"


def test_status_and_errors_use_distinct_colors() -> None:
    assert status("Skipped").color == MUSIC_COLOR
    assert error("bad").color == discord.Color.red()


def test_playback_clock_excludes_pauses() -> None:
    clock = PlaybackClock(100)
    clock.pause(110)
    assert clock.elapsed(150) == 10
    clock.resume(150)
    assert clock.elapsed(165) == 25
