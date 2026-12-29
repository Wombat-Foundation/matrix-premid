# -*- coding: utf-8 -*-
"""
Created on Sun Mar 29 00:33:45 2026

@author: shane
Unit tests for the project.
"""

# pylint: disable=missing-docstring,line-too-long

import pytest

from matrix_premid.__main__ import (
    GLOBAL_PROVIDERS,
    SEP_STR,
    PlaybackTracker,
    _get_best_mpris_activity,
    parse_mpris_data,
)


def test_get_best_mpris_activity_idle():
    assert _get_best_mpris_activity([]) == ("", "")
    assert _get_best_mpris_activity(["", "   "]) == ("", "")
    assert _get_best_mpris_activity(["Invalid Line"]) == ("", "")


def test_parse_mpris_data_playing_song_with_artist():
    raw = f"Playing{SEP_STR}Sea Of Feelings{SEP_STR}LIONE{SEP_STR}firefox"
    activity, title = parse_mpris_data(raw)
    assert activity == "Listening to: Sea Of Feelings - LIONE"
    assert title == "Sea Of Feelings"


def test_parse_mpris_data_playing_youtube_music_suffix():
    url = "https://music.youtube.com/watch?v=123"
    content = f"Sea Of Feelings - YouTube Music{SEP_STR}{SEP_STR}firefox{SEP_STR}"
    raw = f"Playing{SEP_STR}{content}{url}"
    activity, title = parse_mpris_data(raw, "YouTube Music", url)
    assert activity == "Listening to: Sea Of Feelings | YouTube Music"
    assert title == "Sea Of Feelings"


def test_parse_mpris_data_paused_song():

    raw = f"Paused{SEP_STR}Sea Of Feelings{SEP_STR}LIONE{SEP_STR}firefox"
    activity, title = parse_mpris_data(raw)
    assert activity == "Paused: Sea Of Feelings - LIONE"
    assert title == "Sea Of Feelings"


def test_parse_mpris_data_html_entities():
    raw = f"Playing{SEP_STR}Princess Chelsea &amp; Friends{SEP_STR}Princess Chelsea{SEP_STR}firefox"  # noqa: E501
    activity, title = parse_mpris_data(raw)
    assert activity == "Listening to: Princess Chelsea & Friends - Princess Chelsea"
    assert title == "Princess Chelsea & Friends"


def test_parse_mpris_data_youtube_url_detection():
    # Test that even without "YouTube" in title, URL detects it
    url = "https://www.youtube.com/watch?v=abc"
    raw = (
        f"Playing{SEP_STR}Cool Video{SEP_STR}Cool Channel{SEP_STR}firefox{SEP_STR}{url}"
    )
    activity, title = parse_mpris_data(raw, url=url)
    assert activity == "Watching: Cool Video - Cool Channel | YouTube"
    assert title == "Cool Video"


def test_get_best_mpris_activity_prevents_poisoning():
    # YouTube Music is Paused, YouTube is Playing
    # In the old code, both would be identified as "YouTube Music"
    url_yt = "https://youtube.com/watch?v=1"
    url_ym = "https://music.youtube.com/watch?v=2"
    lines = [
        f"Playing{SEP_STR}Cool Video - YouTube{SEP_STR}{SEP_STR}firefox{SEP_STR}{url_yt}",
        f"Paused{SEP_STR}Some Song{SEP_STR}Artist{SEP_STR}firefox{SEP_STR}{url_ym}",
    ]
    activity, title = _get_best_mpris_activity(lines)
    assert activity == "Watching: Cool Video | YouTube"
    assert title == "Cool Video"


def test_get_best_mpris_activity_prioritizes_paused_over_idle():
    url = "https://music.youtube.com/watch?v=3"
    lines = [
        f"Playing{SEP_STR}YouTube Music{SEP_STR}{SEP_STR}firefox{SEP_STR}{url}",
        (
            f"Paused{SEP_STR}Awesome Song{SEP_STR}Awesome Artist"
            f"{SEP_STR}plasma-integration{SEP_STR}"
        ),  # noqa: E501
    ]
    activity, title = _get_best_mpris_activity(lines)
    # The new behavior properly boosts Paused songs over empty Idle
    assert activity == "Paused: Awesome Song - Awesome Artist | YouTube Music"
    assert title == "Awesome Song"


def test_get_best_mpris_activity_picks_highest_quality():
    lines = [
        f"Playing{SEP_STR}YouTube Music{SEP_STR}{SEP_STR}firefox{SEP_STR}",
        f"Playing{SEP_STR}Awesome Song{SEP_STR}Awesome Artist{SEP_STR}firefox{SEP_STR}",
        f"Playing{SEP_STR}Basic Song Without Artist{SEP_STR}{SEP_STR}firefox{SEP_STR}",
    ]
    activity, title = _get_best_mpris_activity(lines)
    # The Awesome Song has an artist, giving it quality=20
    assert "Awesome Song" in activity
    assert "Awesome Artist" in activity
    assert title == "Awesome Song"


def test_get_best_mpris_activity_inherits_youtube_music_across_players():
    """Test that rich players without YT Music inherit the tag from other tabs."""
    lines = [
        f"Playing{SEP_STR}Eyes on Fire (Zeds Dead remix) | YouTube Music{SEP_STR}{SEP_STR}firefox{SEP_STR}",  # noqa: E501
        f"Playing{SEP_STR}Eyes on Fire (Zeds Dead remix){SEP_STR}Blue Foundation{SEP_STR}plasma-browser-integration{SEP_STR}",  # noqa: E501
    ]
    activity, title = _get_best_mpris_activity(lines)
    assert activity == (
        "Listening to: Eyes on Fire (Zeds Dead remix) - Blue Foundation | YouTube Music"  # noqa: E501
    )
    assert title == "Eyes on Fire (Zeds Dead remix)"


def test_parse_mpris_data_youtube():
    url = "https://youtube.com/watch?v=v"
    raw = f"Playing{SEP_STR}Some Video{SEP_STR}{SEP_STR}firefox{SEP_STR}{url}"
    act, title = parse_mpris_data(raw, "YouTube", url=url)
    assert act == "Watching: Some Video | YouTube"
    assert title == "Some Video"


def test_parse_mpris_data_netflix_url_detection():
    url = "https://www.netflix.com/watch/123"
    raw = f"Playing{SEP_STR}Stranger Things{SEP_STR}{SEP_STR}firefox{SEP_STR}{url}"
    activity, title = parse_mpris_data(raw, url=url)
    assert activity == "Watching: Stranger Things | Netflix"
    assert title == "Stranger Things"


def test_parse_mpris_data_twitch_url_detection():
    url = "https://www.twitch.tv/some_streamer"
    raw = f"Playing{SEP_STR}Some Stream{SEP_STR}{SEP_STR}firefox{SEP_STR}{url}"
    activity, title = parse_mpris_data(raw, url=url)
    assert activity == "Watching: Some Stream | Twitch"
    assert title == "Some Stream"


def test_parse_mpris_data_netflix():
    raw = f"Playing{SEP_STR}Stranger Things{SEP_STR}{SEP_STR}firefox"
    act, title = parse_mpris_data(raw, "Netflix")
    assert act == "Watching: Stranger Things | Netflix"
    assert title == "Stranger Things"


def test_parse_mpris_data_array_artist():
    raw = f"Playing{SEP_STR}Song Title{SEP_STR}['Artist 1', 'Artist 2']{SEP_STR}firefox"
    act, title = parse_mpris_data(raw)
    assert act == "Listening to: Song Title - Artist 1, Artist 2"
    assert title == "Song Title"


def test_parse_mpris_data_with_timestamp():
    # 36 seconds / 5 minutes 44 seconds
    pos = str(36 * 1_000_000)
    length = str((5 * 60 + 44) * 1_000_000)
    raw = (
        f"Playing{SEP_STR}Song Title{SEP_STR}Artist{SEP_STR}player"
        f"{SEP_STR}url{SEP_STR}{pos}{SEP_STR}{length}"
    )
    activity, _ = parse_mpris_data(raw)
    assert activity == "Listening to: Song Title - Artist [0:36 / 5:44]"


def test_parse_mpris_data_with_position_only():
    # 1 minute 23 seconds, no length (e.g. live stream)
    pos = str(83 * 1_000_000)
    raw = (
        f"Playing{SEP_STR}Live Stream{SEP_STR}Broadcaster{SEP_STR}player"
        f"{SEP_STR}url{SEP_STR}{pos}"
    )
    activity, _ = parse_mpris_data(raw)
    assert activity == "Listening to: Live Stream - Broadcaster [1:23]"


def test_parse_mpris_data_with_hours():
    # 1 hour 2 minutes 3 seconds / 2 hours
    pos = str((1 * 3600 + 2 * 60 + 3) * 1_000_000)
    length = str(2 * 3600 * 1_000_000)
    raw = (
        f"Playing{SEP_STR}Long Podcast{SEP_STR}Host{SEP_STR}player"
        f"{SEP_STR}url{SEP_STR}{pos}{SEP_STR}{length}"
    )
    activity, _ = parse_mpris_data(raw)
    assert activity == "Listening to: Long Podcast - Host [1:02:03 / 2:00:00]"


def test_parse_mpris_data_with_timestamp_and_provider():
    pos = str(36 * 1_000_000)
    length = str((5 * 60 + 44) * 1_000_000)
    raw = (
        f"Playing{SEP_STR}Song Title{SEP_STR}Artist{SEP_STR}spotify"
        f"{SEP_STR}https://open.spotify.com/track/123{SEP_STR}{pos}{SEP_STR}{length}"
    )
    # The provider "Spotify" is detected from url or raw playerName
    activity, _ = parse_mpris_data(raw, global_provider="Spotify")
    assert activity == "Listening to: Song Title - Artist [0:36 / 5:44] | Spotify"


def test_parse_mpris_data_invalid_timestamp():
    raw = (
        f"Playing{SEP_STR}Song{SEP_STR}Artist{SEP_STR}player{SEP_STR}url"
        f"{SEP_STR}invalid{SEP_STR}data"
    )
    activity, _ = parse_mpris_data(raw)
    assert activity == "Listening to: Song - Artist"


def test_get_best_mpris_activity_quality_scoring():
    """Test that time and artist presence correctly calculate quality score."""
    lines = [
        f"Paused{SEP_STR}Song{SEP_STR}Artist{SEP_STR}firefox{SEP_STR}",
        f"Playing{SEP_STR}Song{SEP_STR}Artist{SEP_STR}firefox"
        f"{SEP_STR}url{SEP_STR}1000000{SEP_STR}5000000",
        f"Playing{SEP_STR}Song{SEP_STR}{SEP_STR}firefox{SEP_STR}",
        f"Unknown{SEP_STR}Song{SEP_STR}{SEP_STR}firefox{SEP_STR}",
    ]
    activity, title = _get_best_mpris_activity(lines)
    assert title == "Song"
    assert "Artist" in activity
    assert "[0:01 / 0:05]" in activity


NETFLIX_URL = "https://www.netflix.com/watch/1"


@pytest.fixture(name="disable")
def fixture_disable():
    """Disable providers by name, restoring the defaults afterwards."""
    yield lambda *names: GLOBAL_PROVIDERS.load({n: {"enabled": False} for n in names})
    GLOBAL_PROVIDERS.load({})


def player_line(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    title, player="firefox", url="", status="Playing", artist="", time=("", "")
):
    times = [str(seconds * 1_000_000) if seconds else "" for seconds in time]
    return SEP_STR.join([status, title, artist, player, url, *times])


@pytest.mark.parametrize(
    "provider,line",
    [
        ("Netflix", player_line("Private", url=NETFLIX_URL)),
        ("Netflix", player_line("Private", url=NETFLIX_URL, status="Paused")),
        ("Netflix", player_line("Private - Netflix")),
        ("Netflix", player_line("YouTube: Private", url=NETFLIX_URL)),
        ("Spotify", player_line("Private", player="spotify")),
        ("Plex", player_line("Private", player="plex")),
        ("Plex", player_line("Private", player="Plexamp")),
        ("YouTube Music", player_line("Private", url="https://music.youtube.com/")),
    ],
)
def test_disabled_provider_is_suppressed(disable, provider, line):
    assert "Private" in _get_best_mpris_activity([line])[0]
    disable(provider)
    assert _get_best_mpris_activity([line]) == ("", "")


def test_disabled_provider_with_custom_regex_is_suppressed_by_url(disable):
    disable()
    GLOBAL_PROVIDERS.load({"Netflix": {"enabled": False, "regex": "my-player"}})
    lines = [player_line("Private", url=NETFLIX_URL)]
    assert _get_best_mpris_activity(lines) == ("", "")


@pytest.mark.parametrize("copy_title", ["Tom & Private", "Tom &amp; Private"])
def test_disabled_provider_is_suppressed_in_other_players(disable, copy_title):
    """The copy without a URL must not reveal the title."""
    disable("Netflix")
    lines = [
        player_line(copy_title),
        player_line("Tom & Private", "plasma-browser-integration", NETFLIX_URL),
    ]
    assert _get_best_mpris_activity(lines) == ("", "")
    assert _get_best_mpris_activity(lines[::-1]) == ("", "")


def test_disabled_provider_keeps_unrelated_media(disable):
    disable("Netflix")
    lines = [
        player_line("Private", url=NETFLIX_URL, status="Paused"),
        player_line("Song", player="vlc"),
    ]
    assert _get_best_mpris_activity(lines) == ("Listening to: Song", "Song")


def test_disabling_youtube_keeps_youtube_music(disable):
    disable("YouTube")
    music = player_line("Song", url="https://music.youtube.com/watch?v=1")
    video = player_line("Private", url="https://www.youtube.com/watch?v=1")
    assert _get_best_mpris_activity([music])[0] == "Listening to: Song | YouTube Music"
    assert _get_best_mpris_activity([video]) == ("", "")


def test_complex_is_not_plex(disable):
    lines = [player_line("Complex", player="vlc")]
    expected = ("Listening to: Complex", "Complex")
    assert _get_best_mpris_activity(lines) == expected
    disable("Plex")
    assert _get_best_mpris_activity(lines) == expected


def test_untitled_media_does_not_inherit_a_provider():
    lines = [
        player_line("", player="vlc", artist="Someone"),
        player_line("Film", url=NETFLIX_URL, status="Paused"),
        player_line("Track", player="spotify", status="Paused"),
    ]
    assert _get_best_mpris_activity(lines) == ("Listening to: Someone", "")


@pytest.mark.parametrize("suffix", ["", " | {provider}"])
def test_priority_does_not_depend_on_the_template(disable, suffix):
    disable()  # Restores the defaults afterwards
    custom = {"regex": "myapp", "priority": 150, "template": "{prefix} {title}"}
    custom["template"] += suffix
    GLOBAL_PROVIDERS.load({"Mine": custom})
    lines = [player_line("Track", "spotify"), player_line("Preferred", "myapp")]
    assert _get_best_mpris_activity(lines)[1] == "Preferred"
    assert _get_best_mpris_activity(lines[::-1])[1] == "Preferred"


VIDEO = "Listening to: Talk - Speaker [1:45:15 / 1:45:32]"


def video_line(position=6315, status="Playing"):
    return player_line(
        "Talk", "chromium", artist="Speaker", status=status, time=(position, 6332)
    )


PHONE = [  # KDE Connect lists both of these while nothing plays on the phone
    player_line("", "kdeconnect", status="Paused", time=(80, 0)),
    player_line("Track", "kdeconnect", status="Paused", artist="Band", time=(80, 149)),
]


@pytest.mark.parametrize("status", ["Playing", "Paused"])
def test_player_with_only_a_position_is_ignored(status):
    line = player_line("", "kdeconnect", status=status, time=(80, 0))
    assert _get_best_mpris_activity([line]) == ("", "")


@pytest.mark.parametrize(
    "left_over", [[], PHONE, PHONE[::-1], [video_line(6332, "Paused"), *PHONE]]
)
def test_finished_media_keeps_its_last_status(left_over):
    """An empty activity leaves the published status unchanged."""
    tracker = PlaybackTracker()
    assert tracker.poll([*PHONE, video_line()], 100) == (VIDEO, "Talk")
    assert tracker.poll(left_over, 123) == ("", "")
    assert tracker.poll(left_over, 9999) == ("", "")
    new = tracker.poll([*left_over, player_line("Next")], 10024)
    assert new == ("Listening to: Next", "Next")


@pytest.mark.parametrize("left_over", [[], PHONE])
def test_media_closed_before_its_end_becomes_idle(left_over):
    tracker = PlaybackTracker()
    tracker.poll([video_line(60)], 100)
    assert tracker.poll(left_over, 125) == ("Idle", "")


def test_closed_media_stays_idle_after_it_would_have_ended():
    """Idle must be seen several times in a row before the status is cleared."""
    tracker = PlaybackTracker()
    closed = player_line("Song", time=(70, 100))
    tracker.poll([closed], 100)
    assert [tracker.poll([], now)[0] for now in (105, 110, 115, 200)] == ["Idle"] * 4
    tracker.poll([closed], 205)
    assert tracker.poll([], 235) == ("", ""), "media can end normally afterwards"


def test_only_the_shown_media_can_be_paused():
    tracker = PlaybackTracker()
    tracker.poll([*PHONE, video_line(60)], 100)
    paused = tracker.poll([*PHONE, video_line(61, "Paused")], 125)
    assert paused == ("Paused: Talk - Speaker [1:01 / 1:45:32]", "Talk")
    assert tracker.poll(PHONE, 9999) == ("Idle", "")


def test_finished_media_is_cleared_when_its_provider_is_disabled(disable):
    tracker = PlaybackTracker()
    tracker.poll([player_line("Film", url=NETFLIX_URL, time=(90, 100))], 100)
    assert tracker.poll([], 125) == ("", "")
    disable("Netflix")
    assert tracker.poll([], 150) == ("Idle", "")


@pytest.mark.parametrize("length", [70, 600])
def test_pausing_the_next_track_of_the_same_player_shows(length):
    """The next track can start and be paused between two polls."""
    tracker = PlaybackTracker()
    tracker.poll([*PHONE, player_line("First", "spotify", time=(60, length))], 100)
    second = player_line("Second", "spotify", status="Paused", time=(9, 200))
    paused = tracker.poll([*PHONE, second], 125)
    assert paused == ("Paused: Second [0:09 / 3:20] | Spotify", "Second")


def test_incomplete_lines_do_not_stop_polling():
    lines = [f"Playing{SEP_STR}Two", f"lines{SEP_STR}Band{SEP_STR}spotify"]
    tracker = PlaybackTracker()
    assert tracker.poll(lines, 100) == ("Listening to: Two | Spotify", "Two")
    assert tracker.poll([f"Paused{SEP_STR}Two"], 125) == ("Paused: Two", "Two")
