"""Apple Music lyrics.

Apple's catalog API serves lyrics as TTML. /syllable-lyrics is the better
endpoint of the two: it returns word-level timing when Apple has it and
falls back to line-level otherwise, so one request always gets the best
available quality.

Two credentials are needed and only one of them is personal:

  - a developer token, which is a public JWT shipped inside the Music web
    player and is fetched (and cached) automatically here;
  - a media-user-token, which identifies a subscribed account and must be
    supplied by the user in Settings.

Lyrics are subscriber-gated licensed content, so this is off by default
and only ever writes sidecars into the user's own library.
"""

from __future__ import annotations

import re
import threading
import time
from difflib import SequenceMatcher
from typing import Optional
from xml.etree import ElementTree as ET

import requests

from .matching import base_title, normalize_artist, significant_qualifiers

SEARCH_URL = "https://amp-api.music.apple.com/v1/catalog/%s/search"
LYRICS_URL = "https://amp-api.music.apple.com/v1/catalog/%s/songs/%s/syllable-lyrics"
WEB_PLAYER = "https://music.apple.com/us/browse"
TIMEOUT = 15
# How far a catalog hit may be from the file's duration to be the same
# recording. Apple reports milliseconds.
DURATION_TOLERANCE = 8
# Back off and retry when Apple returns 429 rather than reporting a miss.
# There is no fixed pause between lookups, so this is what keeps a
# full-library scan from running the catalog API too hard.
THROTTLE_RETRIES = 4
THROTTLE_BACKOFF = 1.0   # seconds, doubled each retry
THROTTLE_MAX_WAIT = 30.0   # longest single sleep, so a wait stays interruptible
# amp-api sends 429 with no Retry-After, so this is the wait that actually
# applies in practice. Seconds, not the sub-second retry delay: the limit
# outlasts that by a wide margin.
THROTTLE_BLIND_WAIT = 60.0
# Ceiling on the shared deadline, so a scan pauses rather than hanging.
THROTTLE_MAX_HOLD = 900.0
# Shared deadline: once Apple returns 429, every call waits, not just the
# retries of the one that hit it.
_throttle_until = 0.0
_throttle_lock = threading.Lock()
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
_JWT = re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}")
_ASSET = re.compile(r'src="(/assets/[^"]+\.js)"')
# "(feat. X)", "(Official Audio)", "(Live cover by ...)" - a trailing
# parenthetical the catalogue does not carry in its track name.
_PAREN_SUFFIX = re.compile(r"\s*[\(\[][^)\]]*[\)\]]\s*$")
_ARTIST_SEP = re.compile(
    r"\s*(?:,|;|&|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bwith\b)\s*", re.I)

_TTML_NS = "{http://www.w3.org/ns/ttml}"
_ITUNES_TIMING = "{http://music.apple.com/lyric-ttml-internal}timing"
_TTM_ROLE = "{http://www.w3.org/ns/ttml#metadata}role"

# The developer token is public but rotates; cache it rather than scraping
# the web player for every track.
_DEV_TOKEN_TTL = 6 * 3600
_dev_token = {"value": "", "at": 0.0}
# Developer tokens that have answered an authenticated call. Until a
# token is in here a 429 from it may mean "wrong token" rather than
# "slow down" - the two are indistinguishable in Apple's response.
_auth_proven = set()
_dev_lock = threading.Lock()
# Rescraping the web player is expensive, so a rejected token is replaced
# at most this often however many tracks hit the rejection.
_REFRESH_COOLDOWN = 300.0
_last_refresh = 0.0


class AppleError(RuntimeError):
    pass


class NeedsChoice(AppleError):
    """Apple offered candidates and every one was refused.

    Distinct from having no lyrics: the track may well be in the
    catalogue under a name or length our checks would not accept, and a
    person looking at the list can usually tell in a second.
    """

    def __init__(self, candidates):
        super().__init__("%d candidate(s) refused" % len(candidates))
        self.candidates = candidates


class AppleUnavailable(AppleError):
    """Apple could not answer; a later run may still succeed.

    Raised for a dead connection, an exhausted 429 backoff, a token still
    refused after a refresh, and Apple's own 5xx - none of which mean the
    track has no lyrics, which is what returning None would say.
    """


# Statuses that mean "ask again later". A 404 is not one: it is Apple
# saying it has no lyrics for this song, which is a real answer.
UNAVAILABLE_STATUS = (0, 401, 403, 408, 425, 429, 500, 502, 503, 504)


def _headers(developer_token: str, media_user_token: str) -> dict:
    return {
        "Authorization": "Bearer " + developer_token,
        "Media-User-Token": media_user_token,
        "Origin": "https://music.apple.com",
        "Referer": "https://music.apple.com/",
        "User-Agent": UA,
    }


def _candidate_tokens() -> list:
    """Every distinct JWT the web player ships, in the order found.

    There are several, for different Apple services, and only one of them
    is accepted by the catalog API. Which comes first is not stable: the
    player is served from a CDN and the bundles are rebuilt, so taking
    the first match works until the day it does not.
    """
    found, seen = [], set()

    def add(text: str) -> None:
        for token in _JWT.findall(text):
            if token not in seen:
                seen.add(token)
                found.append(token)

    response = requests.get(WEB_PLAYER, headers={"User-Agent": UA},
                            timeout=TIMEOUT)
    if response.status_code == 429:
        _record_error(WEB_PLAYER, response)
        hold_off(_retry_after(response, THROTTLE_BACKOFF))
        raise AppleError(
            "music.apple.com is rate limiting us (429) - wait a few "
            "minutes before trying again.\n%s" % describe_last_error())
    if not response.ok:
        _record_error(WEB_PLAYER, response)
        raise AppleError("music.apple.com returned %s\n%s" % (
            response.status_code, describe_last_error()))
    add(response.text)
    for path in _ASSET.findall(response.text)[:12]:
        asset = requests.get("https://music.apple.com" + path,
                             headers={"User-Agent": UA}, timeout=TIMEOUT)
        if asset.ok:
            add(asset.text)
    return found


def _token_works(token: str) -> bool:
    """Whether the catalog API accepts this token.

    One cheap public search, no retries and no backoff: a rejection here
    is the answer, not something to wait out.
    """
    try:
        response = requests.get(
            SEARCH_URL % "us",
            headers={"Authorization": "Bearer " + token,
                     "Origin": "https://music.apple.com",
                     "Referer": "https://music.apple.com/",
                     "User-Agent": UA},
            params={"term": "a", "types": "songs", "limit": "1"},
            timeout=TIMEOUT)
    except requests.RequestException:
        return False
    return response.status_code == 200


def fetch_developer_token(force: bool = False, avoid: str = "") -> str:
    """A developer token the catalog API actually accepts, cached.

    This used to take the first JWT on the page and hope. On a real
    library that turned out to be the AMPWebPlay token, which the catalog
    API refuses - with 429 "Request is forbidden", which reads exactly
    like a rate limit and is not one. Hours were spent waiting out a
    quota that did not exist. So each candidate is now tried, and the one
    that answers is the one we keep.

    avoid names a token that has just been refused somewhere the search
    probe cannot see. Apple hands out several, they are not
    interchangeable, and which one leads varies - so a token that passes
    a public catalog search can still be refused by the subscriber-gated
    lyrics endpoint. Skipping it here is what lets the next one be tried
    instead of the refusal being read as a rate limit again.
    """
    with _dev_lock:
        fresh = (not force and _dev_token["value"]
                 and time.time() - _dev_token["at"] < _DEV_TOKEN_TTL)
        if fresh:
            return _dev_token["value"]
    try:
        candidates = _candidate_tokens()
    except requests.RequestException as exc:
        raise AppleError("could not reach Apple Music: %s" % exc) from exc
    if not candidates:
        raise AppleError("no developer token found in the Music web player")
    for token in candidates:
        if token == avoid:
            continue
        if _token_works(token):
            with _dev_lock:
                _dev_token["value"] = token
                _dev_token["at"] = time.time()
            return token
    if avoid:
        # Nothing else was accepted, so the one we were told to skip is
        # all there is. Saying so beats returning nothing at all.
        return avoid
    raise AppleError(
        "found %d developer token(s) in the Music web player and the catalog "
        "API refused every one. Apple may have changed what it requires; "
        "run 'beetdrop apple-raw' to see the response." % len(candidates))


def _retry_after(response, fallback: float) -> float:
    """How long Apple wants us to wait, or a usable guess.

    amp-api returns 429 with no Retry-After at all (code 42900, "Too Many
    Requests"/"Request is forbidden"), so the guess is what actually
    governs. It has to be a real pause: falling back to the first retry
    delay meant a whole budget of 1+2+4+8 seconds against a limit that
    lasts far longer, which just walked back into it four times.
    """
    stated = ""
    try:
        stated = (response.headers or {}).get("Retry-After", "")
    except Exception:
        stated = ""
    try:
        wait = float(stated) if stated else max(fallback, THROTTLE_BLIND_WAIT)
    except ValueError:
        wait = max(fallback, THROTTLE_BLIND_WAIT)
    return min(wait, THROTTLE_MAX_HOLD)


def hold_off(seconds: float) -> None:
    """Make every Apple call wait until the rate limit has passed.

    Per-request retries alone made a throttled scan worse, not better:
    with no pause between tracks, each of thousands of lookups hit the
    limit and then burned its whole retry budget against it, so being
    told to slow down multiplied the traffic instead of reducing it. The
    deadline is shared, so one 429 paces the entire run.
    """
    global _throttle_until
    with _throttle_lock:
        _throttle_until = max(_throttle_until,
                              time.time() + min(seconds, THROTTLE_MAX_HOLD))


def throttled_for() -> float:
    """Seconds left on the shared rate-limit hold, 0 when clear."""
    with _throttle_lock:
        return max(0.0, _throttle_until - time.time())


def _await_throttle() -> None:
    """Block until the shared deadline has actually passed.

    This slept once for at most THROTTLE_MAX_WAIT and then let the call
    through regardless, so a 60-second hold paused for 30 and went
    straight back into the limit. Sleeping in chunks keeps the cap on any
    single sleep while still honouring the whole deadline.
    """
    # Bounded: enough chunks to cover the longest possible hold, and no
    # more. Without a bound this spins forever against any sleep that
    # returns without the clock having moved.
    for _ in range(int(THROTTLE_MAX_HOLD // THROTTLE_MAX_WAIT) + 1):
        with _throttle_lock:
            remaining = _throttle_until - time.time()
        if remaining <= 0:
            return
        time.sleep(min(remaining, THROTTLE_MAX_WAIT))


# The last unsuccessful response, kept for diagnostics only: a status
# number on its own does not say whether a 429 came from Apple or from
# something in front of it, and the body usually does.
LAST_ERROR = {}
# Response headers worth keeping. An Authorization or Media-User-Token is
# never recorded - these are shown to the user and go into bug reports.
_KEEP_HEADERS = frozenset((
    "retry-after", "content-type", "server", "date", "via", "x-cache",
    "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset",
    # Present when Cloudflare answered instead of Apple, which is exactly
    # the case a bare status number cannot tell you about.
    "cf-ray", "cf-cache-status"))
_BODY_SNIPPET = 600


def _record_error(url: str, response) -> None:
    LAST_ERROR.clear()
    try:
        body = (response.text or "").strip()
    except Exception:
        body = "<unreadable>"
    LAST_ERROR.update(
        url=url.split("?")[0],
        status=response.status_code,
        body=body[:_BODY_SNIPPET],
        headers={name: value for name, value in
                 getattr(response, "headers", {}).items()
                 if name.lower() in _KEEP_HEADERS},
    )


def describe_last_error() -> str:
    """The last failing response as text, for the UI and bug reports."""
    if not LAST_ERROR:
        return ""
    parts = ["HTTP %s from %s" % (LAST_ERROR.get("status"), LAST_ERROR.get("url"))]
    for name, value in sorted((LAST_ERROR.get("headers") or {}).items()):
        parts.append("%s: %s" % (name, value))
    body = LAST_ERROR.get("body")
    parts.append("body: %s" % (body if body else "<empty>"))
    return "\n".join(parts)


def _get_json(url, headers, params=None, wait: bool = True):
    """One catalog call, waited out while Apple is asking us to slow down.

    A library scan runs these back to back, so 429 is a real outcome. It
    has to be waited out rather than returned: to every caller above,
    "no data" is indistinguishable from "this track has no lyrics", so a
    throttled scan would quietly mark thousands of tracks as misses.

    wait=False makes one attempt and hands a 429 straight back without
    backing off or holding other calls, for a caller that has something
    better to try first. An existing hold is still honoured - a probe
    must not jump a queue everything else is waiting in.
    """
    if not wait:
        _await_throttle()
        try:
            response = requests.get(url, headers=headers, params=params,
                                    timeout=TIMEOUT)
        except requests.RequestException:
            return None, 0
        if not response.ok:
            _record_error(url, response)
            return None, response.status_code
        try:
            return response.json(), 200
        except ValueError:
            return None, 200

    delay = THROTTLE_BACKOFF
    for attempt in range(THROTTLE_RETRIES + 1):
        _await_throttle()
        try:
            response = requests.get(url, headers=headers, params=params,
                                    timeout=TIMEOUT)
        except requests.RequestException:
            return None, 0
        if response.status_code != 429:
            break
        _record_error(url, response)
        # Hold every other call back too, not just this one's retries.
        hold_off(_retry_after(response, delay))
        if attempt == THROTTLE_RETRIES:
            return None, 429
        delay = min(delay * 2, THROTTLE_MAX_WAIT)
    if not response.ok:
        _record_error(url, response)
        return None, response.status_code
    try:
        return response.json(), 200
    except ValueError:
        return None, 200


def _refresh_developer_token(stale: str) -> str:
    """A replacement for a developer token Apple has just rejected.

    Scraping the web player costs up to thirteen requests, and a scan
    calls this from every track, so it must not become a scrape per
    track. Two guards: if the cache already holds a different token some
    other call refreshed it, and a refresh that happened moments ago is
    not repeated - a 401 that survives a fresh token is the
    media-user-token being bad, which no amount of rescraping fixes.
    """
    global _last_refresh
    with _dev_lock:
        current = _dev_token["value"]
        if current and current != stale:
            return current
        if time.time() - _last_refresh < _REFRESH_COOLDOWN:
            return current
        _last_refresh = time.time()
    try:
        return fetch_developer_token(force=True, avoid=stale)
    except AppleError:
        return ""


def _get_json_auth(url, developer_token: str, media_user_token: str,
                   params=None):
    """A catalog GET that survives the developer token rotating mid-scan.

    The token is cached for six hours but Apple rotates it on its own
    schedule, and a scan runs for longer than that. Without this, the
    moment it turns over every remaining track gets a 401 and is recorded
    as having no lyrics - a run that quietly goes empty half way through
    and still reports success.
    """
    # A token is only probed until it has answered one authenticated call.
    # After that a 429 from it really is a rate limit, and probing every
    # track would double the requests during one.
    probing = developer_token not in _auth_proven
    data, status = _get_json(url, _headers(developer_token, media_user_token),
                             params, wait=not probing)
    if status == 200:
        _auth_proven.add(developer_token)
        return data, status, developer_token
    if status not in (401, 403, 429):
        return data, status, developer_token
    if status == 429 and not probing:
        return data, status, developer_token
    fresh = _refresh_developer_token(developer_token)
    if not fresh or fresh == developer_token:
        if status == 429:
            # No other token to try, so this is a rate limit after all -
            # take the waiting path we skipped to ask the question.
            data, status = _get_json(
                url, _headers(developer_token, media_user_token), params)
            if status == 200:
                _auth_proven.add(developer_token)
        return data, status, developer_token
    data, status = _get_json(url, _headers(fresh, media_user_token), params)
    if status == 200:
        _auth_proven.add(fresh)
    return data, status, fresh


def search_song_row(developer_token: str, storefront: str, artist: str,
                    title: str, duration_seconds: Optional[int] = None):
    """The best-matching catalog song, as Apple returned it, or None.

    Deliberately anonymous - no media-user-token. Catalog search is
    public data and answers perfectly well without one, and Apple's rate
    limit is attached to the account rather than the address: a signed-in
    search and an anonymous one, same second and same address, came back
    429 and 200 respectively. Searching anonymously therefore spends none
    of the account's allowance, leaving all of it for the lyrics call
    that genuinely needs the subscription.
    """
    songs = catalog_songs(developer_token, storefront, artist, title)
    return _best_by_duration(songs, duration_seconds) if songs else None


def catalog_songs(developer_token: str, storefront: str, artist: str,
                  title: str, limit: int = 5) -> list:
    """The catalog songs a search for this artist and title returns, as
    Apple gave them - anonymous, for the reason search_song_row gives."""
    data, status, _ = _get_json_auth(
        SEARCH_URL % storefront, developer_token, "",
        {"term": ("%s %s" % (artist, title)).strip(), "types": "songs",
         "limit": str(limit)})
    if status in UNAVAILABLE_STATUS:
        raise AppleUnavailable("catalog search failed (status %s)" % status)
    try:
        return list(data["results"]["songs"]["data"]) if data else []
    except (KeyError, TypeError):
        return []


# A catalog search is a loose text match, so duration alone is not enough
# to accept a result: "Electric Light Orchestra - Starlight" came back as
# "Electric Light Orchestra Part II - Thousand Eyes", a different song by
# a different band that happened to run about as long. Wrong lyrics are
# worse than none, so a candidate has to look like what was asked for.
MIN_TITLE_RATIO = 0.85
MIN_ARTIST_RATIO = 0.75


def _ratio(one: str, two: str) -> float:
    return SequenceMatcher(None, one, two).ratio()


def _primary_artist(name: str) -> str:
    """"Billie Eilish, Khalid" / "Idina Menzel featuring AURORA" -> the
    name a catalogue files the track under."""
    return _ARTIST_SEP.split(name, 1)[0].strip() or name.strip()


def _same_artist(mine: str, theirs: str) -> float:
    """Best score across the full credit and the primary name, so
    "Idina Menzel featuring AURORA" still matches "Idina Menzel"."""
    ours = {normalize_artist(mine), normalize_artist(_primary_artist(mine))}
    hers = {normalize_artist(theirs), normalize_artist(_primary_artist(theirs))}
    return max(_ratio(a, b) for a in ours for b in hers)


def looks_like_the_track(song, artist: str, title: str) -> bool:
    """Whether a catalog hit really is the track we asked for.

    Judges only what Apple actually told us. A row without a name is not
    evidence of a mismatch, and rejecting on absent data is the mistake
    the has-lyrics flag already taught: only a real disagreement counts.
    """
    attributes = (song or {}).get("attributes") or {}
    their_title = attributes.get("name") or ""
    their_artist = attributes.get("artistName") or ""
    if title and their_title:
        if _ratio(base_title(their_title), base_title(title)) < MIN_TITLE_RATIO:
            return False
    if artist and their_artist:
        if _same_artist(artist, their_artist) < MIN_ARTIST_RATIO:
            return False
    # A live or remixed cut is a different performance, and its lyrics are
    # timed to that performance: accepting one for a studio track gives
    # words that drift further out of step the longer it plays. The base
    # titles match exactly here - "Don't Lose My Number" against "Don't
    # Lose My Number (Live from the Serious Tour 1990)" - so only the
    # qualifier tells them apart.
    if title and their_title:
        if significant_qualifiers(their_title) != significant_qualifiers(title):
            return False
    return True


def search_catalog(developer_token: str, storefront: str, term: str,
                   limit: int = 10) -> list:
    """Everything Apple returns for a free-text search, unfiltered.

    Matching exists to keep a wrong song out of the library unattended.
    A person typing a query has already decided to look, and the check
    that helps a scan only gets in their way here - a track whose tags
    are wrong enough that matching found nothing is exactly the one to
    hand over whole.

    Anonymous, like every other catalog search: it spends none of the
    account's allowance.
    """
    if not term.strip():
        return []
    data, status, _ = _get_json_auth(
        SEARCH_URL % storefront, developer_token, "",
        {"term": term.strip(), "types": "songs", "limit": str(int(limit))})
    if status in UNAVAILABLE_STATUS:
        raise AppleUnavailable("catalog search failed (status %s)" % status)
    if not data:
        return []
    try:
        return list(data["results"]["songs"]["data"])
    except (KeyError, TypeError):
        return []


def artwork_url(attributes, size: int = 160) -> str:
    """Apple's cover art at a size we choose.

    The url comes with {w} and {h} placeholders for the caller to fill,
    so it is a template rather than a link until they are replaced.
    """
    template = ((attributes or {}).get("artwork") or {}).get("url") or ""
    if not template:
        return ""
    return (template.replace("{w}", str(int(size)))
            .replace("{h}", str(int(size)))
            .replace("{f}", "jpg"))


def describe_song(song) -> dict:
    """A catalog row reduced to what a person needs to judge it by.

    Cover art included: two rows with the same title and artist are
    often the single and the album, and the sleeve says which faster
    than reading the album name does.
    """
    attributes = (song or {}).get("attributes") or {}
    millis = attributes.get("durationInMillis") or 0
    return {
        "id": (song or {}).get("id") or "",
        "title": attributes.get("name") or "",
        "artist": attributes.get("artistName") or "",
        "album": attributes.get("albumName") or "",
        "year": (attributes.get("releaseDate") or "")[:4],
        "duration": int(millis / 1000) if millis else 0,
        "artwork": artwork_url(attributes),
    }


def _rejection(song, duration_seconds, artist, title) -> str:
    """Why this candidate cannot be used, or "" when it can.

    Worded for someone reading a list of refusals and deciding whether we
    were right, so it says which check failed rather than just "no".
    """
    if not looks_like_the_track(song, artist, title):
        attributes = (song or {}).get("attributes") or {}
        theirs, ours = attributes.get("name") or "", title
        if (theirs and ours and significant_qualifiers(theirs)
                != significant_qualifiers(ours)):
            return "a different performance (live, remix or similar)"
        return "a different song or artist"
    millis = ((song or {}).get("attributes") or {}).get("durationInMillis")
    if duration_seconds and millis:
        delta = abs(millis / 1000.0 - duration_seconds)
        if delta > DURATION_TOLERANCE:
            return "%.0fs longer or shorter than your file" % delta
    return ""


def choose_song(songs, duration_seconds: Optional[int], artist: str = "",
                title: str = ""):
    """(best, rejected) - the candidate to use, and the ones refused.

    The refusals are the point: once matching started turning candidates
    away, a track with no lyrics could mean Apple had nothing or that we
    declined everything it offered, and only the second is worth a human
    glance.
    """
    best, best_delta, rejected = None, None, []
    for song in songs or []:
        reason = _rejection(song, duration_seconds, artist, title)
        if reason:
            rejected.append((song, reason))
            continue
        millis = (song.get("attributes") or {}).get("durationInMillis")
        delta = (abs(millis / 1000.0 - duration_seconds)
                 if duration_seconds and millis else float("inf"))
        if best is None or delta < best_delta:
            best, best_delta = song, delta
    # Nothing to compare lengths against: fall back to Apple's own ranking,
    # but only among candidates that passed the name checks.
    if best is None and not duration_seconds:
        for song, reason in list(rejected):
            if reason.startswith("a different"):
                continue
            best = song
            rejected.remove((song, reason))
            break
    return best, rejected


def _best_by_duration(songs, duration_seconds: Optional[int],
                      artist: str = "", title: str = ""):
    return choose_song(songs, duration_seconds, artist, title)[0]


def has_synced_lyrics(song) -> Optional[bool]:
    """Whether Apple says this song has time-synced lyrics.

    The search response carries hasLyrics and hasTimeSyncedLyrics without
    being asked, so a track Apple has no synced lyrics for can be dropped
    before spending the second request on it. None when Apple did not say
    - absence is not a no, so the caller should still ask.
    """
    attributes = (song or {}).get("attributes") or {}
    if "hasTimeSyncedLyrics" in attributes:
        return bool(attributes["hasTimeSyncedLyrics"])
    if attributes.get("hasLyrics") is False:
        return False
    return None


def search_song(developer_token: str, media_user_token: str, storefront: str,
                artist: str, title: str,
                duration_seconds: Optional[int] = None) -> Optional[str]:
    """The catalog id of the best match, or None.

    media_user_token is accepted and ignored: the search needs no account.
    """
    best = search_song_row(developer_token, storefront, artist, title,
                           duration_seconds)
    return (best or {}).get("id")


# Only the bracketed form works. Plain "include=syllable-lyrics" on a
# search returns 200 and carries nothing, which would look like a track
# with no lyrics rather than a parameter Apple ignored.
SEARCH_INCLUDE = "include[songs]"


def _ttml_of(song) -> Optional[str]:
    """The lyrics carried alongside a search result, if any."""
    relationships = (song or {}).get("relationships") or {}
    for name in ("syllable-lyrics", "lyrics"):
        for row in (relationships.get(name) or {}).get("data") or []:
            ttml = (row.get("attributes") or {}).get("ttml")
            if ttml:
                return ttml
    return None


def lyrics_for_song(developer_token: str, media_user_token: str,
                    storefront: str, song_id: str,
                    word_by_word: bool = False) -> Optional[str]:
    """The LRC for one known catalog id, skipping matching entirely.

    What a decision resolves to: the track has been identified by hand, so
    nothing about names or durations is asked again.
    """
    ttml = fetch_ttml(developer_token, media_user_token, storefront, song_id)
    return ttml_to_lrc(ttml, word_by_word=word_by_word) if ttml else None


def _simplify_title(title: str) -> str:
    """"Song (Official Audio)" / "Song (Live cover by X)" -> "Song"."""
    simple = _PAREN_SUFFIX.sub("", title or "").strip()
    return simple or (title or "").strip()


def _search_once(developer_token: str, media_user_token: str, storefront: str,
                 artist: str, title: str, duration_seconds):
    data, status, _ = _get_json_auth(
        SEARCH_URL % storefront, developer_token, media_user_token,
        {"term": ("%s %s" % (artist, title)).strip(), "types": "songs",
         "limit": "5", SEARCH_INCLUDE: "syllable-lyrics"})
    if status in UNAVAILABLE_STATUS:
        raise AppleUnavailable("catalog search failed (status %s)" % status)
    if not data:
        return None, []
    try:
        songs = data["results"]["songs"]["data"]
    except (KeyError, TypeError):
        return None, []
    return choose_song(songs, duration_seconds, artist, title)


def search_with_lyrics(developer_token: str, media_user_token: str,
                       storefront: str, artist: str, title: str,
                       duration_seconds: Optional[int] = None):
    """(song, ttml) for the best match, in a single request.

    Apple will attach the lyrics to a search result, so the two calls a
    track used to cost - search for an id, then fetch by that id - become
    one. Over a few thousand tracks that is the difference between a scan
    Apple tolerates and one it does not.

    ttml comes back None when the search did not carry it, which is not
    the same as the track having none: the caller should fall back to
    fetching by id rather than record a miss.
    """
    # Two attempts at most, and the second only when the first found
    # nothing usable. LRCLIB has retried with a simplified query for ages
    # while this asked once with whatever the tag said: a title carrying
    # "(Official Audio)" or "(Pop Punk cover by ...)" goes into the term
    # verbatim and Apple answers with something unrelated, which then gets
    # refused as "a different song" - our query's fault, not Apple's.
    attempts = [(artist, title)]
    loosened = (_primary_artist(artist), _simplify_title(title))
    if loosened != (artist, title):
        attempts.append(loosened)

    rejected = []
    for one_artist, one_title in attempts:
        best, refused = _search_once(developer_token, media_user_token,
                                     storefront, one_artist, one_title,
                                     duration_seconds)
        if best is not None:
            return best, _ttml_of(best), refused
        rejected = refused or rejected
    return None, None, rejected


def fetch_ttml(developer_token: str, media_user_token: str, storefront: str,
               song_id: str) -> Optional[str]:
    data, status, _ = _get_json_auth(LYRICS_URL % (storefront, song_id),
                                     developer_token, media_user_token)
    if status in UNAVAILABLE_STATUS:
        raise AppleUnavailable("lyrics fetch failed (status %s)" % status)
    if not data:
        return None
    try:
        return data["data"][0]["attributes"]["ttml"]
    except (KeyError, IndexError, TypeError):
        return None


# -- TTML -> LRC ---------------------------------------------------------


def _parse_time(value) -> Optional[float]:
    """TTML clock values: "20.783", "1:20.783", "1:02:20.783"."""
    if not value:
        return None
    parts = str(value).strip().split(":")
    try:
        seconds = 0.0
        for part in parts:
            seconds = seconds * 60 + float(part)
    except ValueError:
        return None
    return seconds


def _stamp(seconds: float) -> str:
    if seconds < 0:
        seconds = 0.0
    minutes = int(seconds // 60)
    return "%02d:%05.2f" % (minutes, seconds - minutes * 60)


def is_word_level(ttml: str) -> bool:
    return (re.search(r'timing="Word"', ttml or "", re.I) is not None)


def _leaf_spans(element) -> list:
    """Every span that actually carries a word, in document order."""
    found = []
    for span in element.findall(_TTML_NS + "span"):
        nested = span.findall(_TTML_NS + "span")
        found.extend(_leaf_spans(span) if nested else [span])
    return found


def _render_words(spans, default_begin: float) -> str:
    """Enhanced-LRC word tags, with time forced to run forwards.

    A word missing a begin, or carrying one earlier than the word before
    it, would make a player rewind mid-line; it inherits the running time
    instead.

    Apple's endpoint is /syllable-lyrics and it times *syllables*, so
    "Tumble" arrives as two adjacent spans. The only thing telling a
    syllable apart from the next word is the whitespace between them,
    which lives in the earlier span's tail. Syllables keep their own tag
    but are not pulled apart by a space.
    """
    pieces, running, gap = [], default_begin, False
    for span in spans:
        raw = "".join(span.itertext())
        word = raw.strip()
        gap = gap or raw[:1].isspace()
        if not word:
            gap = gap or bool(raw) or (span.tail or "")[:1].isspace()
            continue
        at = _parse_time(span.get("begin"))
        if at is None or at < running:
            at = running
        running = at
        if pieces and gap:
            pieces.append(" ")
        pieces.append("<%s>%s" % (_stamp(at), word))
        gap = raw[-1:].isspace() or (span.tail or "")[:1].isspace()
    # A body carrying no whitespace at all would otherwise run every word
    # of the line together; fall back to the old spacing there.
    if len(pieces) > 1 and " " not in pieces:
        return " ".join(pieces)
    return "".join(pieces)


def ttml_to_lrc(ttml: str, word_by_word: bool = False) -> Optional[str]:
    """Apple TTML to LRC.

    Line-level by default. With word_by_word, and when Apple supplied word
    timing, emits Enhanced (A2) LRC - still a valid LRC line, with inline
    <mm:ss.xx> tags before each word.
    """
    if not ttml:
        return None
    try:
        root = ET.fromstring(ttml)
    except ET.ParseError:
        return None

    want_words = word_by_word and is_word_level(ttml)
    lines = []
    for paragraph in root.iter(_TTML_NS + "p"):
        begin = _parse_time(paragraph.get("begin"))
        if begin is None:
            continue
        if not want_words:
            text = " ".join("".join(paragraph.itertext()).split())
            if text.strip():
                lines.append((begin, "[%s]%s" % (_stamp(begin), text)))
            continue

        # Apple nests background vocals in their own span group, whose
        # words are timed against the same stretch of the song as the main
        # line. Emitting them inline rewinds the clock mid-line, so each
        # group becomes its own LRC line at its own start instead.
        words, groups = [], []
        for span in paragraph.findall(_TTML_NS + "span"):
            if span.findall(_TTML_NS + "span"):
                groups.append(span)
            else:
                words.append(span)

        main = _render_words(words, begin) if words else " ".join(
            "".join(paragraph.itertext()).split())
        if main.strip():
            lines.append((begin, "[%s]%s" % (_stamp(begin), main)))

        for group in groups:
            leaves = _leaf_spans(group)
            start = _parse_time(group.get("begin"))
            if start is None and leaves:
                start = _parse_time(leaves[0].get("begin"))
            if start is None:
                start = begin
            rendered = _render_words(leaves, start)
            if rendered.strip():
                lines.append((start, "[%s]%s" % (_stamp(start), rendered)))

    if not lines:
        return None
    lines.sort(key=lambda pair: pair[0])
    return "\n".join(line for _, line in lines)


def check_token(media_user_token: str, storefront: str = "us") -> dict:
    """Is this media-user-token still good?

    A media-user-token is long-lived but not permanent: signing out,
    changing the password, or letting the subscription lapse invalidates
    it, and Apple then just refuses lyrics. Without an explicit check that
    shows up only as lyrics quietly never coming from Apple again, so the
    UI offers this and says which of the two tokens is at fault.
    """
    if not media_user_token:
        return {"ok": False, "detail": "no Apple media-user-token is set"}
    try:
        developer_token = fetch_developer_token(force=True)
    except AppleError as exc:
        return {"ok": False, "detail": "could not get a developer token: %s" % exc}

    headers = _headers(developer_token, media_user_token)
    data, status = _get_json(SEARCH_URL % storefront, headers,
                             {"term": "Billie Eilish lovely", "types": "songs",
                              "limit": "1"})
    if status in (401, 403):
        return {"ok": False, "detail":
                "Apple rejected the media-user-token (%s) - sign in again and "
                "copy a fresh one" % status}
    if status == 429:
        return {"ok": False, "detail":
                "Apple is rate limiting us (429). This is temporary and not a "
                "problem with your token - wait a few minutes, and avoid "
                "running a library scan at the same time.\n\nWhat Apple "
                "actually sent:\n%s" % describe_last_error()}
    if not data:
        return {"ok": False, "detail": "Apple search failed (status %s)\n\n%s" % (
            status, describe_last_error())}
    try:
        song_id = data["results"]["songs"]["data"][0]["id"]
    except (KeyError, IndexError, TypeError):
        return {"ok": False, "detail": "unexpected search response from Apple"}

    _, status = _get_json(LYRICS_URL % (storefront, song_id), headers)
    if status == 200:
        return {"ok": True, "detail": "Apple Music lyrics are working"}
    if status in (401, 403):
        return {"ok": False, "detail":
                "search works but lyrics were refused (%s) - the account may "
                "not have an active subscription" % status}
    if status == 400:
        return {"ok": False, "detail":
                "Apple refused the request (400) - the developer token lacks "
                "lyrics permission"}
    return {"ok": False, "detail": "Apple returned status %s for lyrics" % status}


def fetch_synced(media_user_token: str, artist: str, title: str,
                 duration_seconds: Optional[int] = None,
                 storefront: str = "us",
                 word_by_word: bool = False,
                 wait: bool = True) -> Optional[str]:
    """The LRC for this track from Apple Music, or None when Apple has
    none for it. Raises AppleUnavailable when Apple could not be asked -
    a miss is a normal outcome, an unreachable service is not.

    wait=False gives up immediately while a rate-limit hold is in force
    instead of sitting out the minute. Worth it when another source can
    still answer: blocking there made a whole scan crawl at the length of
    Apple's hold even for tracks LRCLIB had all along. The upgrade pass
    passes wait=True, because for word timing Apple is the only source
    and skipping it would just report a false miss.
    """
    if not media_user_token or not artist or not title:
        return None
    if not wait:
        pause = throttled_for()
        if pause > 0:
            raise AppleUnavailable(
                "rate limited for another %ds; skipped so a source that can "
                "answer is not held up" % int(pause))
    try:
        developer_token = fetch_developer_token()
    except AppleError as exc:
        # No token means Apple was never asked, not that it had nothing.
        raise AppleUnavailable(str(exc)) from exc
    # One request: the search carries the lyrics with it.
    song, ttml, rejected = search_with_lyrics(
        developer_token, media_user_token, storefront, artist, title,
        duration_seconds)
    if song is None and rejected:
        # Everything Apple offered was turned away. That is not the same as
        # Apple having nothing, and it is the only case worth a human
        # glance, so hand the candidates back through the exception.
        raise NeedsChoice([dict(describe_song(other), reason=why)
                           for other, why in rejected])
    song_id = (song or {}).get("id")
    if not song_id:
        return None
    if ttml:
        return ttml_to_lrc(ttml, word_by_word=word_by_word)
    # Apple did not attach them this time. That is not "no lyrics", so ask
    # by id rather than record a miss - and no shortcut on the has-lyrics
    # flag either: measured against a real library it was wrong 9 times in
    # 17, flagging tracks as having none and then serving them when asked.
    ttml = fetch_ttml(developer_token, media_user_token, storefront, song_id)
    if not ttml:
        return None
    return ttml_to_lrc(ttml, word_by_word=word_by_word)
