# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import functools
import logging
from typing import Any, Literal

from rapidfuzz import fuzz

from .registry import tool
from jasper.local_sources.music_sources import SOURCE_TO_ACTIVE_KEY, Source
from jasper.local_sources.renderer import airplay_now_playing
from jasper.local_sources.spotify_router import (
    ACCOUNT_REVOKED, airplay_client_name, classify_oauth_error,
)
from jasper.local_sources.spotify_routing import resolve_target, stop_renderers

logger = logging.getLogger(__name__)


# Confidence thresholds for spotify_play resolution. Tuned empirically
# against rapidfuzz.fuzz.WRatio:
#   "matt and kim" vs "strfkr"            → 24   (well below)
#   "sufjan stevens" vs "taylor swift"    → 31   (well below)
#   "jasperine jams" vs "jaspany jams"    → 77   (above, mishear-tolerant)
#   exact match (any)                      → 100
_PLAY_THRESHOLD = 75
# Looser gate for the explicit kind="track" path, in the empty band between
# unrelated (~24-31) and mishear-tolerant matches (~77+): it rejects only
# egregious mismatches, e.g. a misrouted "new song by <artist>" query.
_TRACK_PLAY_THRESHOLD = 55
# Very loose: voice-to-text on user-coined playlist names is brutal ("Jaspany
# Jams" -> "Jazz Knee Jams"), and the candidate pool is the personal library.
_PLAYLIST_THRESHOLD = 55
# A top library match this many points above #2 is a clear winner even below the
# threshold, if it clears the floor. The floor stops a single-playlist library
# from matching every unrelated query.
_PLAYLIST_BEST_BY_FAR_GAP = 15
_PLAYLIST_BEST_BY_FAR_FLOOR = 35
# Within this score gap, the preference order decides instead of the score.
_TIEBREAK_GAP = 5

_TIEBREAK_ORDER = ("artist", "playlist", "track", "album")

_NOT_UNDERSTOOD = (
    "Sorry, I didn't understand. Please try again — did you mean an "
    "artist, a song, or a playlist?"
)

SPOTIFY_PLAY_LLM_DESCRIPTION = (
    "Search Spotify and start playback for the active account. Call for "
    "music requests like 'play X' or 'shuffle X'. Set kind only from explicit "
    "phrasing; leave kind='auto' for bare play requests. For playlists, remove "
    "the word 'playlist' from query. Set shuffle=true only when explicitly "
    "asked. Speak confirm or error verbatim, skip the preamble, and if nothing "
    "matches confidently the user must re-issue the wake word and command."
)


def format_name_list(names: "list[str]") -> str:
    """English list join for spoken output: 'jasper and brittany', 'a, b, and
    c'."""
    lowered = [n.lower() for n in names]
    if not lowered:
        return ""
    if len(lowered) == 1:
        return lowered[0]
    if len(lowered) == 2:
        return f"{lowered[0]} and {lowered[1]}"
    return ", ".join(lowered[:-1]) + f", and {lowered[-1]}"


def _playlist_score(query: str, name: str) -> int:
    """Fuzzy score (0-100) for a playlist name against the spoken query.

    `fuzz.ratio`, not the alternatives:

    - `WRatio` includes `partial_ratio`, which scores 'discover weekly' vs
      'covers' at ~83, because 'covers' looks like a substring of 'discover'.
      Here it is 47, below threshold.
    - `token_set_ratio` / `token_sort_ratio` miss character-level mishears:
      'jazz bunny jams' vs 'jaspany jamz' scores only 44 there, but 59 here.
    """
    return int(fuzz.ratio(query.lower(), name.lower()))


async def _user_library_ranked(
    sp, query: str, configured: "dict[str, str] | None" = None,
) -> "list[tuple[str, str, int]]":
    """(uri, name, score) of every playlist, high to low. The pool is
    `configured` (the uri->name map set in the web UI) plus the account's
    library; configured entries win score ties (stable sort)."""
    ranked: list[tuple[str, str, int]] = []
    seen_uris: set[str] = set()

    if configured:
        for uri, name in configured.items():
            if not (uri and name):
                continue
            ranked.append((uri, name, _playlist_score(query, name)))
            seen_uris.add(uri)

    try:
        playlists = await asyncio.to_thread(sp.current_user_playlists, limit=50)
    except Exception as e:  # noqa: BLE001
        logger.warning("user playlists fetch failed: %s", e)
        playlists = None
    items = ((playlists or {}).get("items") or []) if playlists else []
    for p in items:
        if not p:
            continue
        name = p.get("name") or ""
        uri = p.get("uri") or ""
        if not (name and uri) or uri in seen_uris:
            continue
        ranked.append((uri, name, _playlist_score(query, name)))
        seen_uris.add(uri)

    ranked.sort(key=lambda r: -r[2])
    return ranked


async def _spotify_owned_playlist_match(
    sp, query: str
) -> "tuple[str, str, int] | None":
    """Best catalog playlist owned by Spotify itself (Discover Weekly, Release
    Radar, Daily Mix N, curated playlists), or None. Strangers' playlists that
    share keywords with the query are filtered out."""
    results = await asyncio.to_thread(sp.search, q=query, type="playlist", limit=10)
    items = ((results or {}).get("playlists") or {}).get("items") or []
    if not items:
        logger.info(
            "spotify_play: spotify-owned fallback for query=%r → "
            "search returned 0 playlists",
            query,
        )
        return None
    candidates: list[tuple[str, str, int, str]] = []  # (uri, name, score, owner_id)
    for p in items:
        if not p:
            continue
        owner_id = ((p.get("owner") or {}).get("id") or "").lower()
        name = p.get("name") or ""
        uri = p.get("uri") or ""
        if not (name and uri):
            continue
        score = _playlist_score(query, name)
        candidates.append((uri, name, score, owner_id))
    logger.info(
        "spotify_play: spotify-owned fallback for query=%r → "
        "search top 5: %s",
        query, [(name, owner, score) for _, name, score, owner in candidates[:5]],
    )
    best: tuple[str, str, int] | None = None
    for uri, name, score, owner_id in candidates:
        if owner_id != "spotify":
            continue
        if best is None or score > best[2]:
            best = (uri, name, score)
    return best


async def _user_library_match(
    sp, query: str, configured: "dict[str, str] | None" = None,
) -> "tuple[str, str, int] | None":
    """Top entry of `_user_library_ranked`, or None."""
    ranked = await _user_library_ranked(sp, query, configured=configured)
    return ranked[0] if ranked else None


async def _resolve_query(
    sp, query: str, kind: str,
    configured_playlists: "dict[str, str] | None" = None,
) -> "tuple[str, str, str] | None":
    """Resolve a 'play X' query to (uri, resolved_kind, display_name), or None
    when no candidate clears the confidence bar. An unknown kind resolves as
    "auto"."""
    if kind == "playlist":
        return await _resolve_playlist(sp, query, configured_playlists)
    if kind in ("artist", "album"):
        return await _resolve_named(sp, query, kind)
    if kind == "track":
        return await _resolve_track(sp, query)
    return await _resolve_auto(sp, query, configured_playlists)


async def _search(sp, q: str, type_: str):
    """The top-hit search for one type."""
    return await asyncio.to_thread(sp.search, q=q, type=type_, limit=1)


def _field_query(kind: str, text: str) -> str:
    """`kind:"text"`, so the search matches the entity NAME, not the
    contents of its discography; a stray quote would end the field early."""
    return f'{kind}:"{text.replace(chr(34), "")}"'


def _top_hit(results, kind: str) -> "dict | None":
    """The first `kind` item of a search response, or None."""
    items = ((results or {}).get(f"{kind}s") or {}).get("items") or [None]
    return items[0] or None


async def _resolve_playlist(
    sp, query: str, configured_playlists: "dict[str, str] | None",
) -> "tuple[str, str, str] | None":
    """Fuzzy-match the user's own playlists (loose threshold, tolerant of
    voice-to-text mishears), then Spotify-owned catalog playlists."""
    # The model sometimes leaves the word "playlist" in the query, which tips
    # fuzz.ratio toward OTHER names that contain it: "covers playlist" scores
    # ('untitled playlist', 62) > ('Covers', 57). Only TRAILING occurrences are
    # stripped, so "Playlist Best of 2026" still matches.
    playlist_q = query.strip()
    lower = playlist_q.lower()
    for suffix in (" playlists", " playlist"):
        if lower.endswith(suffix):
            playlist_q = playlist_q[: -len(suffix)].rstrip()
            break

    # The Spotify-owned search below does not return the real Discover Weekly /
    # Release Radar / Daily Mix N for newly-issued credentials, so the
    # configured map is the only reliable path for those. There is deliberately
    # NO fallback to public playlist search: 'Jaspany Jams' would fuzzy-match a
    # stranger's 'Jaslene's Jams'.
    ranked = await _user_library_ranked(sp, playlist_q, configured=configured_playlists)
    if ranked:
        logger.info(
            "spotify_play: library candidates for query=%r → %s",
            query, [(name, score) for _, name, score in ranked[:5]],
        )
        top = ranked[0]
        if top[2] >= _PLAYLIST_THRESHOLD:
            return top[0], "playlist", top[1]
        runner_up_score = ranked[1][2] if len(ranked) > 1 else 0
        if (
            top[2] >= _PLAYLIST_BEST_BY_FAR_FLOOR
            and top[2] - runner_up_score >= _PLAYLIST_BEST_BY_FAR_GAP
        ):
            logger.info(
                "spotify_play: picking %r at score=%d via best-by-far "
                "(gap to #2 = %d)",
                top[1], top[2], top[2] - runner_up_score,
            )
            return top[0], "playlist", top[1]

    spotify_owned = await _spotify_owned_playlist_match(sp, playlist_q)
    if spotify_owned and spotify_owned[2] >= _PLAYLIST_THRESHOLD:
        logger.info(
            "spotify_play: spotify-owned playlist hit %r (score=%d)",
            spotify_owned[1], spotify_owned[2],
        )
        return spotify_owned[0], "playlist", spotify_owned[1]
    return None


async def _resolve_named(sp, query: str, kind: str) -> "tuple[str, str, str] | None":
    top = _top_hit(await _search(sp, _field_query(kind, query), kind), kind)
    if top is None:
        return None
    return top["uri"], kind, top.get("name") or query


async def _resolve_track(sp, query: str) -> "tuple[str, str, str] | None":
    """An unqualified search (preserves "X by Y" phrasing)."""
    top = _top_hit(await _search(sp, query, "track"), "track")
    if top is None:
        return None
    name = top.get("name") or ""
    # Relevance gate: a misrouted query (e.g. a "new song by <artist>" recency
    # request) must refuse rather than play whatever the search returned.
    if name:
        score = int(fuzz.WRatio(query.lower(), name.lower()))
        if score < _TRACK_PLAY_THRESHOLD:
            logger.info(
                "spotify_play: track %r scored %d (< %d) against %r — "
                "refusing rather than playing an unrelated track",
                query, score, _TRACK_PLAY_THRESHOLD, name,
            )
            return None
    return top["uri"], "track", name or query


def _top_candidate(results, type_: str, q_lower: str) -> "tuple[str, str, str, int] | None":
    """(uri, kind, name, score) for one search's top hit, or None."""
    top = _top_hit(results, type_)
    if top is None or not top.get("uri"):
        return None
    name = top.get("name") or ""
    return top["uri"], type_, name, int(fuzz.WRatio(q_lower, name.lower()))


async def _resolve_auto(
    sp, query: str, configured_playlists: "dict[str, str] | None",
) -> "tuple[str, str, str] | None":
    lib_match, searches = await asyncio.gather(
        _user_library_match(sp, query, configured=configured_playlists),
        asyncio.gather(
            _search(sp, _field_query("artist", query), "artist"),
            _search(sp, query, "track"),
            _search(sp, _field_query("album", query), "album"),
            return_exceptions=True,
        ),
    )

    q_lower = query.lower()
    candidates: list[tuple[str, str, str, int]] = []
    faults: list[Exception] = []
    for type_, result in zip(("artist", "track", "album"), searches):
        if isinstance(result, Exception):
            logger.warning("%s search failed: %s", type_, result)
            faults.append(result)
        elif (top := _top_candidate(result, type_, q_lower)) is not None:
            candidates.append(top)
    if lib_match is not None:
        candidates.append((lib_match[0], "playlist", lib_match[1], lib_match[2]))

    candidates.sort(key=lambda c: -c[3])
    top_score = candidates[0][3] if candidates else 0
    if top_score < _PLAY_THRESHOLD:
        logger.info(
            "spotify_play: no candidate above threshold %d for %r — top=%s",
            _PLAY_THRESHOLD, query,
            [(c[1], c[2], c[3]) for c in candidates[:4]],
        )
        if len(faults) == len(searches):
            raise faults[0]
        return None

    close = [c for c in candidates if c[3] >= top_score - _TIEBREAK_GAP]
    close.sort(key=lambda c: _TIEBREAK_ORDER.index(c[1]))
    pick = close[0]
    logger.info(
        "spotify_play: resolved %r → %s %r (score=%d, considered=%s)",
        query, pick[1], pick[2], pick[3],
        [(c[1], c[3]) for c in candidates],
    )
    return pick[0], pick[1], pick[2]


def no_account_msg(router, setup_url: str) -> str:
    """The LLM speaks this verbatim, so it is short, has no jargon and names the
    affected account(s)."""
    reason = router.empty_reason() if router is not None else "no_accounts"
    if reason == "revoked":
        names = router.revoked_account_names() if router is not None else []
        who = format_name_list(names) if names else "your spotify account"
        base = f"spotify signed {who} out."
        if setup_url:
            base += f" tell the user to re-link at {setup_url}."
        return base
    base = "no spotify account is configured."
    if setup_url:
        base += f" tell the user to visit {setup_url} to set one up."
    return base


def _device_not_linked_error(librespot_name: str) -> dict[str, str]:
    """The answer when the account resolved but has no device to play on.

    A pure-zeroconf librespot is invisible to the account's Web API device list
    until someone has tapped the speaker in their Spotify app since the last
    librespot restart. The model reads `error` verbatim."""
    return {
        "error": (
            "Spotify Connect on the speaker isn't linked to your "
            "account yet. Open Spotify, tap the device picker, "
            f"and select {librespot_name} once. Then try again."
        ),
    }


def spotify_error(exc: Exception) -> dict[str, str]:
    """The answer when a Spotify call raised. The traceback goes to the log; the
    model speaks the sentence."""
    logger.warning("Spotify error: %s", exc, exc_info=exc)
    if getattr(exc, "reason", None) == "PREMIUM_REQUIRED":
        return {
            "error": (
                "Spotify only does that with a Premium account. "
                "Link one on the speaker's Spotify page."
            ),
        }
    if classify_oauth_error(exc)[0] == ACCOUNT_REVOKED:
        return {
            "error": (
                "Spotify is signed out. "
                "Link the account again on the speaker's Spotify page."
            ),
        }
    return {"error": "Couldn't reach Spotify just now. Try again in a moment."}


def _speaks_spotify_errors(fn):
    @functools.wraps(fn)
    async def wrapped(*args, **kwargs) -> dict:
        try:
            return await fn(*args, **kwargs)
        except Exception as e:  # noqa: BLE001
            return spotify_error(e)

    return wrapped


async def ensure_clients(router) -> bool:
    """True iff the router has a usable client, after a lazy rebuild that
    Router.refresh_if_empty rate-limits."""
    if router is None:
        return False
    if router.clients:
        return True
    return await router.refresh_if_empty()


async def _resolve_for_play(
    router, renderer, librespot_name: str,
) -> "tuple[Any, str | None, list[str], str, dict[str, str]] | None":
    """Pick the active account and decide where to start_playback: (sp,
    device_id, stop_renderers, account_name, configured_playlists), or None.

    When AirPlay carries Spotify and the title matches an account, target that
    account's current Connect device (the sender's phone): start_playback there
    only changes the track that rides the existing AirPlay stream, so nothing
    needs to stop."""
    if not await ensure_clients(router):
        return None
    renderers = await renderer.active_renderers()
    airplay_active = bool(
        renderers.get(SOURCE_TO_ACTIVE_KEY[Source.AIRPLAY])
    )
    if airplay_active:
        client_name = await airplay_client_name()
        try:
            metadata = await airplay_now_playing()
            title = metadata.get("title", "")
        except (RuntimeError, asyncio.TimeoutError, FileNotFoundError):
            title = ""
        if client_name and title:
            ac = await router.resolve_for_transport(client_name, title)
            if ac is not None:
                playback = await asyncio.to_thread(ac.sp.current_playback)
                device_id = (playback or {}).get("device", {}).get("id")
                if device_id:
                    return (
                        ac.sp, device_id, [], ac.account.name,
                        dict(getattr(ac.account, "playlists", {}) or {}),
                    )
                logger.info(
                    "spotify_play: title-match account=%s but current_playback "
                    "has no device_id; falling through to resolve_target",
                    ac.account.name,
                )
    ac = await router.active(airplay_active=airplay_active)
    if ac is None:
        return None
    resolution = await resolve_target(ac.sp, renderer, librespot_name)
    return (
        ac.sp, resolution.device_id, resolution.stop_renderers, ac.account.name,
        dict(getattr(ac.account, "playlists", {}) or {}),
    )


async def _start_playback(sp, device_id, uri: str, kind: str, shuffle: bool) -> None:
    if kind == "track":
        await asyncio.to_thread(sp.start_playback, device_id=device_id, uris=[uri])
    elif kind == "playlist":
        # The Web API has no sort/order parameter, so "newest first" is not
        # possible.
        try:
            await asyncio.to_thread(sp.shuffle, state=shuffle, device_id=device_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("could not set shuffle=%s: %s", shuffle, e)
        await asyncio.to_thread(sp.start_playback, device_id=device_id, context_uri=uri)
    else:
        # Spotify picks the order (top tracks for artist, track 1 for album).
        await asyncio.to_thread(sp.start_playback, device_id=device_id, context_uri=uri)


def _play_confirm(kind: str, name: str, shuffle: bool) -> str:
    """Spoken verbatim. Names what the resolver actually picked, which may
    differ from what the user expected."""
    if kind == "playlist":
        return (
            f"Shuffling your {name} playlist."
            if shuffle else
            f"Now playing your {name} playlist."
        )
    return {
        "track": f"Playing {name}.",
        "artist": f"Playing top tracks for {name}.",
        "album": f"Playing the album {name}.",
    }.get(kind, f"Playing {name}.")


async def _find_artist(sp, artist: str) -> "tuple[str, str] | None":
    """(id, name) of the top field-qualified artist match, or None."""
    top = _top_hit(await _search(sp, _field_query("artist", artist), "artist"), "artist")
    if top is None or not top.get("id"):
        return None
    return top["id"], top.get("name") or artist


async def _artist_releases(sp, artist_id: str, artist_name: str) -> "list[dict]":
    """The artist's singles and albums.

    The live endpoint returns HTTP 400 'Invalid limit' above 10 per page
    (spotipy's own default of 20 is stale), and the sort order is undocumented,
    so the newest release may not be on the first page. Capped at 100 items."""
    releases: list[dict] = []
    page = await asyncio.to_thread(
        sp.artist_albums, artist_id, include_groups="single,album", limit=10,
    )
    while page:
        releases.extend(page.get("items") or [])
        if not page.get("next") or len(releases) >= 100:
            break
        try:
            page = await asyncio.to_thread(sp.next, page)
        except Exception as e:  # noqa: BLE001
            logger.warning("artist_albums pagination failed for %s: %s", artist_name, e)
            break
    return releases


def _release_date_key(release: dict) -> str:
    """Spotify reports "day" (2026-05-15), "month" (2026-05) or "year" (2026)
    precision; the shorter forms pad to the START of their period."""
    date_str = release.get("release_date") or "0000-01-01"
    precision = release.get("release_date_precision") or "day"
    if precision == "year":
        return f"{date_str}-01-01"
    if precision == "month":
        return f"{date_str}-01"
    return date_str


def _make_spotify_play(router, renderer, librespot_name: str, setup_url: str):
    @tool(labels=("music", "spotify"), llm_description=SPOTIFY_PLAY_LLM_DESCRIPTION)
    @_speaks_spotify_errors
    async def spotify_play(
        query: str,
        kind: Literal["auto", "artist", "track", "album", "playlist"] = "auto",
        shuffle: bool = False,
    ) -> dict:
        """Search Spotify and start playback for the active account.

        Set `kind` from EXPLICIT user phrasing only — when in doubt, leave
        it as "auto" and the server picks the best match across artists,
        tracks, albums, and the user's saved playlists.

          - "auto" (default): bare "play X" with no qualifier — e.g.
            "play Sufjan Stevens", "play All of the Lights", "play Jaspany Jams".
          - "artist": user explicitly said "the artist X", "songs by X",
            "music by X".
          - "track": user explicitly said "the song X", "the track X",
            or "X by Y" (where X is a song title and Y is the artist).
          - "album": user explicitly said "the album X" or "X album".
          - "playlist": user explicitly said the word "playlist" — e.g.
            "play X playlist", "the playlist X", "my X playlist". Pass
            ONLY the playlist name X as `query` — do NOT include the
            word "playlist" itself ("Covers", not "Covers playlist").
            Including "playlist" in the query biases fuzzy matching
            toward any other playlist whose name happens to contain
            that word. The server will fuzzy-match X against the user's
            saved playlists, tolerant of voice-to-text mishears.

        Set `shuffle=true` when the user explicitly asks for shuffled
        playback — "shuffle X", "play X shuffled", "play X on shuffle".
        Default is `shuffle=false`: playlists play in their stored
        order, artists play their top tracks, albums play in album
        order. Shuffle currently only meaningfully changes playlist
        playback; for artists/albums/tracks the flag is accepted but
        has no effect.

        Voice answer style: when the result has a `confirm` field,
        speak that sentence verbatim — DO NOT substitute "Done." or
        "OK." The confirm sentence names what was actually selected,
        which matters most for playlists where voice-to-text
        mishears coined names ("Jaspany Jamz" → "Jazz Knee Jams")
        and the user needs to hear whether the right thing started.
        On error, speak the `error` field verbatim — it tells the
        user what's wrong (no account configured, Spotify Connect
        not linked, query didn't match).

        Skip the preamble before calling this tool. The `confirm`
        field IS the spoken answer — a pre-tool status sentence
        ("Playing X now…") restates it. The music starting is its
        own immediate confirmation.

        Returns an error asking the user to specify when nothing
        matches confidently. The user must re-issue the wake word
        + command — the mic does not stay open for follow-ups.
        """
        resolved = await _resolve_for_play(router, renderer, librespot_name)
        if resolved is None:
            return {"error": no_account_msg(router, setup_url)}
        sp, device_id, stops, account_name, configured_playlists = resolved
        if not device_id:
            return _device_not_linked_error(librespot_name)

        pick = await _resolve_query(
            sp, query, kind, configured_playlists=configured_playlists,
        )
        if pick is None:
            return {"error": _NOT_UNDERSTOOD}
        uri, resolved_kind, name = pick

        if stops:
            await stop_renderers(stops)
        await _start_playback(sp, device_id, uri, resolved_kind, shuffle)
        return {
            "ok": True,
            "playing": name,
            "kind": resolved_kind,
            "account": account_name,
            "shuffle": bool(shuffle),
            "confirm": _play_confirm(resolved_kind, name, shuffle),
        }


    return spotify_play


def _make_spotify_play_latest_by_artist(router, renderer, librespot_name: str, setup_url: str):
    @tool(labels=("music", "spotify"))
    @_speaks_spotify_errors
    async def spotify_play_latest_by_artist(artist: str) -> dict:
        """Find a named artist's most recent release (single or album)
        and start playback.

        Use this when the user asks for "the new", "the newest", "the
        latest", or "their newest" song / single / album / release by a
        named artist — e.g. "play the new Rainbow Kitten Surprise song",
        "play the latest Taylor Swift", "play Beyoncé's newest album".

        For any other "play X" request — naming a specific song, artist,
        album, or playlist without a recency qualifier — call
        `spotify_play` instead. `spotify_play` does catalog search, which
        has no temporal grounding; "new"/"latest"/"newest" in its query
        is a non-load-bearing word and the wrong track comes back.

        Returns the `confirm` field — speak it verbatim so the user
        hears which release was actually selected. On error, speak the
        `error` field verbatim.

        Skip the preamble before calling this tool. The `confirm`
        field IS the spoken answer — a status sentence beforehand
        ("Sure, playing the latest by X…") restates it word-for-
        word. The music starting is its own immediate confirmation;
        a preamble only adds latency.
        """
        resolved = await _resolve_for_play(router, renderer, librespot_name)
        if resolved is None:
            return {"error": no_account_msg(router, setup_url)}
        sp, device_id, stops, account_name, _ = resolved
        if not device_id:
            return _device_not_linked_error(librespot_name)

        found = await _find_artist(sp, artist)
        if found is None:
            return {"error": _NOT_UNDERSTOOD}
        artist_id, artist_name = found
        releases = await _artist_releases(sp, artist_id, artist_name)
        if not releases:
            return {"error": f"couldn't find any releases for {artist_name}."}

        releases.sort(key=_release_date_key, reverse=True)
        newest = releases[0]
        uri = newest.get("uri")
        name = newest.get("name") or artist_name
        # "album" or "single"; include_groups excludes compilations.
        album_type = newest.get("album_type") or "release"
        if not uri:
            return {"error": _NOT_UNDERSTOOD}

        if stops:
            await stop_renderers(stops)
        await asyncio.to_thread(sp.start_playback, device_id=device_id, context_uri=uri)

        confirm = f"Playing {name}, the newest {album_type} from {artist_name}."
        return {
            "ok": True,
            "playing": name,
            "artist": artist_name,
            "kind": album_type,
            "release_date": newest.get("release_date"),
            "account": account_name,
            "confirm": confirm,
        }


    return spotify_play_latest_by_artist


def _make_spotify_queue(router, renderer, librespot_name: str, setup_url: str):
    @tool(labels=("music", "spotify", "queue"))
    @_speaks_spotify_errors
    async def spotify_queue(query: str) -> dict:
        """Search Spotify for a track and add it to the playback
        queue.

        Use when the user wants to add a song to play AFTER the
        current one — "queue up X", "play X next", "add X to the
        queue". For "play X now", call `spotify_play` instead.

        Voice answer style: brief confirmation naming what was
        queued — 'Queued <track>.' On error speak the `error` field
        verbatim.
        """
        resolved = await _resolve_for_play(router, renderer, librespot_name)
        if resolved is None:
            return {"error": no_account_msg(router, setup_url)}
        sp, device_id, _, account_name, _ = resolved
        if not device_id:
            return _device_not_linked_error(librespot_name)
        results = await asyncio.to_thread(sp.search, q=query, type="track", limit=1)
        top = _top_hit(results, "track")
        if top is None:
            return {"error": f"no track found for: {query}"}
        await asyncio.to_thread(sp.add_to_queue, top["uri"], device_id=device_id)
        return {"ok": True, "queued": top.get("name", query), "account": account_name}


    return spotify_queue


def make_spotify_tools(router, renderer, librespot_name: str, setup_url: str = ""):
    # Resolve clients per call so wizard relinks recover without a daemon restart.
    return [
        _make_spotify_play(router, renderer, librespot_name, setup_url),
        _make_spotify_play_latest_by_artist(router, renderer, librespot_name, setup_url),
        _make_spotify_queue(router, renderer, librespot_name, setup_url),
    ]
