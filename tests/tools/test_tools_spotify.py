# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from jasper.local_sources.spotify_accounts import Account
from jasper.local_sources.spotify_router import (
    ACCOUNT_OK,
    ACCOUNT_REVOKED,
    AccountClient,
    AccountStatus,
    BuildResult,
    Router,
)
from jasper.tools import spotify
from jasper.tools.registry import ToolRegistry, dispatch_tool
from jasper.tools.spotify import format_name_list, make_spotify_tools, spotify_error
from jasper.tools.transport import make_transport_tools
from tests._spotify_tool_fakes import (
    FakeAccountClient,
    FakeRenderer,
    FakeRouter,
    FakeSpotify,
)

SETUP_URL = "https://jts.local/spotify"
NOT_UNDERSTOOD = {"error": spotify._NOT_UNDERSTOOD}


def _call(router, tool: str, *args, renderer=None, setup_url: str = SETUP_URL, **kwargs) -> dict:
    tools = {made.__name__: made for made in make_spotify_tools(
        router, renderer or FakeRenderer(), "JTS", setup_url=setup_url)}
    return asyncio.run(tools[tool](*args, **kwargs))


def _speaker(*, linked: bool = True, playlists=None, releases=(), **state) -> tuple[FakeRouter, FakeSpotify]:
    """One account, whose device list holds the speaker once it is linked."""
    sp = FakeSpotify(
        devices={"devices": [{"id": "renderer-id", "name": "JTS jasper"}] if linked else []},
        **state).with_releases(list(releases))
    return FakeRouter(active_account=FakeAccountClient("jasper", sp, playlists=playlists)), sp


def _found(**names) -> dict:
    """``search_results`` with one top hit for each kind."""
    return {kind: (f"spotify:{kind}:top", name) for kind, name in names.items()}


def _saved(*names: str) -> list[tuple[str, str]]:
    return [(f"spotify:playlist:{name}", name) for name in names]


DISCOVER = {"spotify:playlist:pinned": "Discover Weekly"}


@pytest.mark.parametrize(("query", "asked", "box", "kind", "playing", "uri"), [
    # An explicit kind plays the top hit of that kind.
    ("Matt and Kim", {"kind": "artist"}, {"search_results": _found(artist="Matt and Kim")}, "artist",
     "Matt and Kim", "spotify:artist:top"),
    ("Grace", {"kind": "album"}, {"search_results": _found(album="Grace")}, "album", "Grace", "spotify:album:top"),
    ("Clocks by Coldplay", {"kind": "track"}, {"search_results": _found(track="Clocks")}, "track", "Clocks",
     "spotify:track:top"),
    # A misrouted recency query lands on an unrelated track: refuse it.
    ("new song by Rainbow Kitten Surprise", {"kind": "track"},
     {"search_results": _found(track="Headshots (4r da Locals)")}, None, None, None),

    # kind=auto: the best score over every kind wins, and a close score goes to
    # the artist, not to a song that carries the band's name.
    ("Sufjan Stevens", {}, {"search_results": _found(
        artist="Sufjan Stevens", track="Cardigan", album="Carrie & Lowell")}, "artist", "Sufjan Stevens",
     "spotify:artist:top"),
    ("Matt and Kim", {}, {"search_results": _found(artist="Matt and Kim", track="Matt and Kim")}, "artist",
     "Matt and Kim", "spotify:artist:top"),
    ("All of the Lights", {}, {"search_results": _found(track="All of the Lights")}, "track", "All of the Lights",
     "spotify:track:top"),
    ("Jasperine Jams", {}, {"library": _saved("Jaspany Jams")}, "playlist", "Jaspany Jams",
     "spotify:playlist:Jaspany Jams"),
    ("Discover Weekly", {}, {"playlists": DISCOVER}, "playlist", "Discover Weekly", "spotify:playlist:pinned"),
    ("qwerty asdf", {}, {"search_results": _found(artist="Some Random Artist", track="Random Song"),
                         "library": _saved("Workout Mix")}, None, None, None),

    # kind=playlist: the household's own playlists, tolerant of mishears.
    ("Jasperine Jams", {"kind": "playlist"}, {"library": _saved("Jaspany Jams", "Workout Mix")}, "playlist",
     "Jaspany Jams", "spotify:playlist:Jaspany Jams"),
    ("Jaspany Jamz", {"kind": "playlist", "shuffle": True}, {"library": _saved("Jaspany Jamz")}, "playlist",
     "Jaspany Jamz", "spotify:playlist:Jaspany Jamz"),
    # Below the threshold, but far clear of the runner-up.
    ("Jazz Knee Jams", {"kind": "playlist"}, {"library": _saved("Jaspany Jams", "Cardio Mix", "Reading Music")},
     "playlist", "Jaspany Jams", "spotify:playlist:Jaspany Jams"),
    ("random gibberish xyz", {"kind": "playlist"},
     {"library": _saved("Jasper's A Jams", "Jasper's B Jams", "Jasper's C Jams")}, None, None, None),
    ("Some Nonexistent Playlist", {"kind": "playlist"}, {"library": _saved("Workout Mix")}, None, None, None),
    # Never a stranger's public playlist.
    ("Today's Top Hits", {"kind": "playlist"}, {"search_results": _found(playlist="Today's Top Hits")},
     None, None, None),
    # Spotify hides Discover Weekly from the API, so the web UI pins its URI; a
    # pinned URI beats the user's own copy of the same name.
    ("Discover Weekly", {"kind": "playlist"}, {"library": _saved("Workout Mix"), "playlists": DISCOVER}, "playlist",
     "Discover Weekly", "spotify:playlist:pinned"),
    ("Discover Weekly", {"kind": "playlist"}, {"library": _saved("Discover Weekly"), "playlists": DISCOVER},
     "playlist", "Discover Weekly", "spotify:playlist:pinned"),
    ("Discover Weekend", {"kind": "playlist"},
     {"playlists": {**DISCOVER, "spotify:playlist:rr": "Release Radar"}}, "playlist", "Discover Weekly",
     "spotify:playlist:pinned"),
])
def test_play_starts_what_the_query_names_or_asks_again(query, asked, box, kind, playing, uri):
    router, sp = _speaker(**box)

    result = _call(router, "spotify_play", query, **asked)

    if uri is None:
        assert result == NOT_UNDERSTOOD
        sp.start_playback.assert_not_called()
        return
    shuffle = asked.get("shuffle", False)
    confirm = result.pop("confirm")
    assert result == {"ok": True, "playing": playing, "kind": kind, "account": "jasper", "shuffle": shuffle}
    assert playing in confirm
    assert ("Shuffling" in confirm) is shuffle
    # A track plays by itself; everything else in the order its context stores.
    target = {"uris": [uri]} if kind == "track" else {"context_uri": uri}
    sp.start_playback.assert_called_once_with(device_id="renderer-id", **target)
    assert getattr(sp, "last_shuffle_state", None) is (shuffle if kind == "playlist" else None)


@pytest.mark.parametrize(("kind", "query", "searched"), [
    # Field-qualified, so that a song which carries a band's name cannot
    # outrank the band.
    ("artist", "Matt and Kim", 'artist:"Matt and Kim"'),
    ("album", "Grace", 'album:"Grace"'),
    # A `track:` filter would zero-result an "X by Y" query.
    ("track", "Daylight by Matt and Kim", "Daylight by Matt and Kim"),
    # A stray double quote breaks the field-query syntax.
    ("artist", 'Foo "Bar"', 'artist:"Foo Bar"'),
])
def test_search_query_qualification(kind, query, searched):
    router, sp = _speaker()
    _call(router, "spotify_play", query, kind=kind)
    assert sp.last_search_q == searched


@pytest.mark.parametrize(("playing_on", "target"), [("sender-id", "sender-id"), (None, "renderer-id")])
def test_play_over_airplay_moves_the_senders_own_playback(playing_on, target):
    """A title match names the account that streams over AirPlay: change the
    track on its phone. With no device id (mid-handoff), play on the speaker."""
    router, sp = _speaker(
        playback={"is_playing": True, "device": {"id": playing_on} if playing_on else {}},
        search_results=_found(artist="Kanye West"))
    router._transport_match = router._active_account

    with patch.object(spotify, "airplay_client_name", AsyncMock(return_value="Jasper's iPhone")), \
            patch.object(spotify, "airplay_now_playing", AsyncMock(return_value={"title": "Hey Jude"})), \
            patch.object(router, "active", wraps=router.active) as active:
        result = _call(router, "spotify_play", "Kanye West", kind="artist",
                       renderer=FakeRenderer(renderers={"aplactive": True}))

    assert (result["ok"], result["account"], active.called) == (True, "jasper", playing_on is None)
    sp.start_playback.assert_called_once_with(device_id=target, context_uri="spotify:artist:top")


@pytest.mark.parametrize("tool", ["spotify_play", "spotify_play_latest_by_artist", "spotify_queue"])
def test_a_tool_that_cannot_play_says_what_to_do_before_it_searches(tool):
    router, sp = _speaker(linked=False, search_results=_found(artist="X", track="X"))
    assert "JTS" in _call(router, tool, "X")["error"]
    assert sp.last_search_q is None

    unset, no_url = _call(FakeRouter(), tool, "X")["error"], _call(FakeRouter(), tool, "X", setup_url="")["error"]
    assert SETUP_URL in unset and unset.startswith(no_url.rstrip(".")) and "signed" not in no_url

    # Signed out is another action than never set up, and names whose account.
    for names, spoken in ((["jasper"], "jasper"), (["jasper", "brittany"], "jasper and brittany"),
                          ([], "your spotify account")):
        error = _call(FakeRouter(empty_reason="revoked", revoked_names=names), tool, "X")["error"]
        assert f"signed {spoken} out" in error and SETUP_URL in error


class _SpotifyFault(Exception):
    def __init__(self, reason=None):
        super().__init__("http status: 403 https://api.spotify.com/v1/me/player")
        self.reason = reason


@pytest.mark.parametrize("reason", [None, "PREMIUM_REQUIRED"])
@pytest.mark.parametrize(("tool", "args", "failing"), [
    ("spotify_play", {"query": "X"}, "devices"),
    ("spotify_play", {"query": "X"}, "search"),
    ("spotify_play", {"query": "X", "kind": "playlist"}, "search"),
    ("spotify_play", {"query": "X", "kind": "artist"}, "start_playback"),
    ("spotify_play_latest_by_artist", {"artist": "X"}, "artist_albums"),
    ("spotify_queue", {"query": "X"}, "add_to_queue"),
    ("next_track", {}, "next_track"),
])
def test_a_spotify_fault_is_spoken_as_a_spotify_fault(tool, args, failing, reason):
    fault, renderer = _SpotifyFault(reason), FakeRenderer(selected_source="spotify")
    router, sp = _speaker(search_results=_found(artist="X", track="X"))
    setattr(sp, failing, MagicMock(side_effect=fault))
    registry = ToolRegistry()
    for made in (*make_spotify_tools(router, renderer, "JTS"), *make_transport_tools(renderer, router)):
        registry.register(made)

    result = asyncio.run(dispatch_tool(registry, tool, args))

    assert result == spotify_error(fault)
    assert "api.spotify.com" not in result["error"]


def test_a_signed_out_account_has_its_own_answer():
    revoked = Exception("error: invalid_grant, error_description: Refresh token revoked")
    faults = (_SpotifyFault(), _SpotifyFault("PREMIUM_REQUIRED"), revoked)
    assert len({spotify_error(fault)["error"] for fault in faults}) == 3


def test_format_name_list_pluralization():
    assert [format_name_list(names) for names in ([], ["Jasper"], ["jasper", "brittany"], ["a", "b", "c"],
                                                  ["a", "b", "c", "d"])] == [
        "", "jasper", "jasper and brittany", "a, b, and c", "a, b, c, and d"]


def test_revoked_then_relinked_recovers_without_daemon_restart():
    """The recovery path over the real ``Router``: one still-revoked rebuild,
    then the re-link lands between two commands, past the rebuild cooldown."""
    healthy = AccountClient(account=Account(name="jasper"), sp=_speaker(search_results=_found(artist="Beyonce"))[1])
    revoked = [AccountStatus(name="jasper", state=ACCOUNT_REVOKED)]
    rebuilds = iter([
        BuildResult(clients={}, statuses=revoked, default_name="jasper"),
        BuildResult(clients={"jasper": healthy}, statuses=[AccountStatus(name="jasper", state=ACCOUNT_OK)],
                    default_name="jasper"),
    ])
    router = Router(clients={}, default_name="jasper", statuses=revoked, rebuild_fn=lambda: next(rebuilds))

    with patch("jasper.local_sources.spotify_router._now", side_effect=[1000.0, 1031.0]):
        assert "signed jasper out" in _call(router, "spotify_play", "Beyonce")["error"]
        assert _call(router, "spotify_play", "Beyonce")["ok"] is True

    assert router.clients == {"jasper": healthy}
    assert router.statuses[0].state == ACCOUNT_OK


def test_queue_adds_the_top_track_to_the_speaker():
    router, sp = _speaker(search_results=_found(track="Daylight"))
    assert _call(router, "spotify_queue", "Daylight") == {"ok": True, "queued": "Daylight", "account": "jasper"}
    sp.add_to_queue.assert_called_once_with("spotify:track:top", device_id="renderer-id")

    router, sp = _speaker()
    assert set(_call(router, "spotify_queue", "Missing Song")) == {"error"}
    sp.add_to_queue.assert_not_called()


def _release(name: str, date: str, album_type: str = "album") -> dict:
    return {"uri": f"spotify:album:{name}", "name": name, "album_type": album_type, "release_date": date,
            "release_date_precision": {4: "year", 7: "month", 10: "day"}[len(date)]}


@pytest.mark.parametrize(("releases", "newest"), [
    ([_release("LP", "2024-09-13"), _release("Song", "2026-05-21", "single")], 1),
    ([_release("LP", "2026-03-01"), _release("Song", "2025-12-01", "single")], 0),
    # A short date counts from the start of its period.
    ([_release("Year", "2026"), _release("Day", "2026-04-15", "single")], 1),
    ([_release("Month", "2026-05"), _release("Day", "2026-04-15", "single")], 0),
    # Ten a page at most (the fake refuses more, as the API does), in no
    # documented order: read every page.
    ([*(_release(f"Old {day}", f"2022-01-{day:02d}") for day in range(1, 15)), _release("New", "2026-05-21")], 14),
], ids=["single", "album", "year-precision", "month-precision", "second-page"])
def test_latest_plays_the_newest_release_of_the_artist(releases, newest):
    router, sp = _speaker(search_results=_found(artist="The Band"), releases=releases)

    result = _call(router, "spotify_play_latest_by_artist", "The Bande")

    want = releases[newest]
    confirm = result.pop("confirm")
    assert result == {"ok": True, "playing": want["name"], "artist": "The Band", "kind": want["album_type"],
                      "release_date": want["release_date"], "account": "jasper"}
    assert want["name"] in confirm and f"newest {want['album_type']}" in confirm and "The Band" in confirm
    sp.start_playback.assert_called_once_with(device_id="renderer-id", context_uri=want["uri"])
    # A feature on somebody else's album is not this artist's release.
    assert (sp.last_search_q, sp.last_artist_albums_include_groups) == ('artist:"The Bande"', "single,album")


def test_latest_starts_nothing_without_an_artist_or_a_release():
    unknown, sp = _speaker()
    assert _call(unknown, "spotify_play_latest_by_artist", "Nonexistent Band") == NOT_UNDERSTOOD
    sp.start_playback.assert_not_called()

    silent, sp = _speaker(search_results=_found(artist="Silent Artist"))
    result = _call(silent, "spotify_play_latest_by_artist", "Silent Artist")
    assert result != NOT_UNDERSTOOD and "Silent Artist" in result["error"]
    sp.start_playback.assert_not_called()
