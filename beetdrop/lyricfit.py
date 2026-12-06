"""Which lengths of a song synced lyrics exist for, so a grab downloads
the YouTube upload they are timed to.

Synced lyrics are timed to one edit of a song. A YouTube upload of
another edit - the video version with a spoken intro, the radio cut -
gets lyrics that run early or late by the difference throughout, since
the lyric sources accept a length up to eight seconds off; or none, when
lyrics exist only for the other edit. Asking first which lengths lyrics
exist for, and downloading an upload of one of them, avoids both.

Lengths come from LRCLIB's records for the song, and from Apple's catalog
when an Apple token is set (its search says which songs have time-synced
lyrics, and needs no subscription). Best effort throughout: a source
that cannot be asked contributes nothing, and no lengths at all means
nothing is judged.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable, Optional

from . import apple, lyrics
from .matching import base_title, normalize_artist, significant_qualifiers

# How close an upload has to be to a lyrics length to count as that edit:
# LRCLIB's own exact lookup allows about two seconds.
FIT_SECONDS = 2.0
CACHE_SECONDS = 3600
# LRCLIB holds the odd record whose length is junk ("Stan" at 0:01); no
# song with synced lyrics is that short.
MIN_SECONDS = 30

_cache: dict = {}
_cache_lock = threading.Lock()


@dataclass(frozen=True)
class Length:
    seconds: float
    source: str     # "lrclib" | "apple"


def lyric_lengths(artist: str, title: str, apple_token: str = "",
                  storefront: str = "us") -> list:
    """The distinct lengths synced lyrics exist for, shortest first."""
    artist, title = (artist or "").strip(), (title or "").strip()
    if not (artist and title):
        return []
    key = (artist.casefold(), title.casefold(), bool(apple_token), storefront)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return list(hit[1])
    found = _lrclib_lengths(artist, title)
    if apple_token:
        found += _apple_lengths(artist, title, storefront or "us")
    distinct = []
    for length in sorted(found, key=lambda one: one.seconds):
        if length.seconds < MIN_SECONDS:
            continue
        if not distinct or length.seconds - distinct[-1].seconds > 0.5:
            distinct.append(length)
    with _cache_lock:
        _cache[key] = (time.time(), distinct)
    return list(distinct)


def _lrclib_lengths(artist: str, title: str) -> list:
    asks = [(artist, title)]
    simpler = (lyrics._primary_artist(artist), lyrics._simplify_title(title))
    if simpler != (artist, title):
        asks.append(simpler)
    for one_artist, one_title in asks:
        try:
            rows = lyrics._get_json(lyrics.LRCLIB_SEARCH,
                                    {"artist_name": one_artist, "track_name": one_title})
        except Exception:
            return []
        found = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not row.get("duration"):
                continue
            if row.get("instrumental"):
                continue
            if not (row.get("syncedLyrics") or row.get("hasWordSync")):
                continue    # plain text is not timed to any edit
            if lyrics._is_same_track(row, one_artist, one_title):
                found.append(Length(float(row["duration"]), "lrclib"))
        if found:
            return found
    return []


def _apple_lengths(artist: str, title: str, storefront: str) -> list:
    try:
        developer = apple.fetch_developer_token()
        songs = apple.catalog_songs(developer, storefront, artist, title, limit=10)
    except Exception:
        return []
    found = []
    for song in songs:
        if not apple.looks_like_the_track(song, artist, title):
            continue
        if apple.has_synced_lyrics(song) is False:
            continue
        millis = ((song or {}).get("attributes") or {}).get("durationInMillis")
        if millis:
            found.append(Length(millis / 1000.0, "apple"))
    return found


def nearest(duration: Optional[float], lengths: list) -> Optional[Length]:
    if not duration or not lengths:
        return None
    return min(lengths, key=lambda one: abs(one.seconds - duration))


def fits(duration: Optional[float], lengths: list) -> Optional[bool]:
    """Whether this length is one lyrics exist for; None when there is
    nothing to judge by."""
    closest = nearest(duration, lengths)
    if closest is None:
        return None
    return abs(closest.seconds - duration) <= FIT_SECONDS


def _same_song(candidate, result) -> bool:
    """Another upload of the same recording: the same title once
    bracketed extras are set aside, the same artist, and no qualifier -
    live, remix, extended - that one has and the other lacks."""
    if significant_qualifiers(candidate.title) != significant_qualifiers(result.title):
        return False
    title = SequenceMatcher(None, base_title(candidate.title),
                            base_title(result.title)).ratio()
    artist = SequenceMatcher(None, normalize_artist(candidate.primary_artist),
                             normalize_artist(result.primary_artist)).ratio()
    return (title >= lyrics.SEARCH_MIN_TITLE_RATIO
            and artist >= lyrics.SEARCH_MIN_ARTIST_RATIO)


def find_fitting_upload(result, lengths: list, search: Callable = None):
    """A YouTube Music upload of the same song whose length is one lyrics
    exist for, the closest first; None when there is none."""
    if search is None:
        from .search import search_songs as search
    query = ("%s %s" % (result.primary_artist, result.title)).strip()
    best, best_gap = None, None
    for candidate in search(query, 10):
        if candidate.video_id == result.video_id or not candidate.duration_seconds:
            continue
        if not _same_song(candidate, result):
            continue
        gap = abs(nearest(candidate.duration_seconds, lengths).seconds
                  - candidate.duration_seconds)
        if gap <= FIT_SECONDS and (best is None or gap < best_gap):
            best, best_gap = candidate, gap
    return best


def clock(seconds: float) -> str:
    seconds = int(round(seconds))
    return "%d:%02d" % (seconds // 60, seconds % 60)
