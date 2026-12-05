"""Synced (timed) lyrics.

Timed only: only LRC text with [mm:ss.xx] timestamps is used; plain
lyrics are always skipped. Primary source is LRCLIB (free, no token);
Musixmatch is an optional fallback when a usertoken is configured and
LRCLIB has nothing. Best effort - no lyrics is normal, never an error -
and written as a .lrc sidecar next to the audio file, the format Plex,
Navidrome, and most players read for synced lyrics.
"""

from __future__ import annotations

import re
from collections import Counter
from difflib import SequenceMatcher
from typing import NamedTuple, Optional

import requests
import yaml

from . import __version__, apple, musixmatch
from .matching import base_title, normalize_artist
from .mb import USER_AGENT

class LyricsUnavailable(Exception):
    """A source could not be reached, as distinct from having no lyrics.

    The whole chain returns Optional[str], and for a long time every
    failure - a dead connection, a rate limit, an expired token - arrived
    at the caller as the same None a track with genuinely no lyrics
    produces. A scan then recorded thousands of "no match" results and
    reported success, with nothing to say the run had gone bad. Anything
    that might succeed on a later run raises this instead.
    """


# "Ask again later" rather than "this track has no lyrics".
RETRYABLE_STATUS = (408, 425, 429, 500, 502, 503, 504)

LRCLIB_GET = "https://lrclib.net/api/get"
LRCLIB_SEARCH = "https://lrclib.net/api/search"
TIMEOUT = 10
# How far a fuzzy search hit may be from the file's real duration.
SEARCH_DURATION_TOLERANCE = 8
# /api/search is a loose text match and will happily return a different
# song, so a candidate has to actually look like what we asked for before
# its lyrics are accepted. Wrong lyrics are worse than none.
SEARCH_MIN_TITLE_RATIO = 0.85
SEARCH_MIN_ARTIST_RATIO = 0.75

# "(feat. X)", "(Remastered 2011)", "(Live)" - a trailing parenthetical
# that the lyrics database usually does not carry in its track name.
_PAREN_SUFFIX = re.compile(r"\s*[\(\[][^)\]]*[\)\]]\s*$")
_FEAT = re.compile(r"\s*\b(?:feat|ft|featuring)\b\.?\s+.*$", re.I)
# Conservative: "&" and "/" are left alone so Hall & Oates and AC/DC survive.
_ARTIST_SEP = re.compile(r"\s*(?:,|;|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b)\s*", re.I)

_TIMESTAMP = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
# A placeholder generator spaces every line identically; real transcribed
# lyrics never do. Require a good number of lines before judging.
_MIN_LINES_TO_JUDGE = 8
_UNIFORM_RATIO = 0.95


def lrc_times(lrc: str) -> list:
    """Every [mm:ss.xx] timestamp in an LRC, as seconds."""
    times = []
    for match in _TIMESTAMP.finditer(lrc or ""):
        minutes, seconds, frac = match.groups()
        value = int(minutes) * 60 + int(seconds)
        if frac:
            value += int(frac) / (100.0 if len(frac) <= 2 else 1000.0)
        times.append(value)
    return times


# Provenance. Nothing on disk used to say which source wrote a sidecar
# or which build rendered it, so every pass over the library had to treat
# a good file and a bad one identically - which is why repairing the
# syllable-splitting defect meant re-fetching all 1,223 word-level files
# rather than the handful that were actually spoiled. The tag is written
# on the way out so a later pass can tell them apart and leave the good
# ones alone.
#
# [re:] is the standard LRC id tag for the program that created the file,
# so players already ignore it; anything reading id tags sees a normal
# one rather than something invented. Beetdrop's payload is
# "beetdrop <version> <source> <line|word>".
#
# Any writer is parsed, not just ours. A sidecar made by another tool -
# a forced aligner converting line-level lyrics to word-by-word, say -
# can name itself the same way and be understood here; and a file that
# already says who wrote it is one Beetdrop must not guess about.
_SOURCE_TAG = re.compile(r"^\[re:([^\]]*)\]\r?\n?", re.M)


class Provenance(NamedTuple):
    """Who wrote a sidecar. Empty strings when it carries no tag - which
    is every file written before this, so absent means unknown and never
    "not Apple"."""

    writer: str = ""    # the program: "beetdrop", or another tool
    version: str = ""
    source: str = ""    # where the words came from, when the writer says
    timing: str = ""


def lyric_provenance(lrc: str) -> Provenance:
    """The [re:] tag on an LRC, if it has one."""
    found = _SOURCE_TAG.search(lrc or "")
    if not found:
        return Provenance()
    parts = found.group(1).split()
    parts += [""] * (4 - len(parts))
    return Provenance(*parts[:4])


def lyric_source_label(lrc: str) -> str:
    """One name for who is responsible for this file, for grouping.

    The source when the writer recorded one, else the writer itself: a
    sidecar stamped by another program is not untagged, it just did not
    say which database the words came from - and naming the program is
    more use than calling it unknown.
    """
    found = lyric_provenance(lrc)
    return found.source or found.writer


def strip_source(lrc: str) -> str:
    """An LRC without its provenance header - the text the source gave.

    For comparing two sidecars by their lyrics: a file rewritten by a
    later build differs in its tag and in nothing else, and that is not
    a difference worth acting on.
    """
    return _SOURCE_TAG.sub("", lrc or "", count=1)


"""A build that cannot be named. Stamped on a file written before the
tag existed: the source can sometimes be established after the fact, but
which build rendered it cannot, and a repair pass keying off the version
has to be told that rather than shown a plausible one."""
UNKNOWN_VERSION = "?"


def stamp_source(lrc: str, source: str, version: str = "") -> str:
    """Record who this LRC came from, replacing any existing tag.

    Timing is read from the text rather than passed in: a word-by-word
    request that Apple only had line timing for still returns, and the
    tag has to describe the file that was actually written.

    version defaults to this build, which is right for a file being
    written now. Pass UNKNOWN_VERSION when tagging one that already
    existed - claiming this build rendered it would be false, and the
    version is exactly what a later repair pass reads.
    """
    if not lrc:
        return lrc
    body = strip_source(lrc)
    timing = "word" if has_word_timing(body) else "line"
    if _keeps_own_tag(lrc, timing):
        return lrc
    return "[re:beetdrop %s %s %s]\n%s" % (version or __version__, source,
                                           timing, body)


def _keeps_own_tag(lrc: str, timing: str) -> bool:
    """Whether a fetched file already records who made it, in the same
    "writer version source timing" form, so that record stands.

    A word-by-word file a forced aligner wrote and someone published says
    "[re:lrc-align 1.3.1 align word]": Beetdrop only fetched it, and
    stamping itself over that would lose the one fact Stats and the
    repair passes need - that the timing was aligned, not measured. A
    loose "[re:]" naming whichever editor was used, or one whose timing
    does not describe the text, says less than Beetdrop's own and is
    replaced.
    """
    found = lyric_provenance(lrc)
    return (bool(found.writer and found.version and found.source)
            and found.writer.lower() != "beetdrop"
            and found.timing == timing)


def looks_synthetic(lrc: str) -> bool:
    """True when an LRC's lines are perfectly evenly spaced - the
    signature of generated placeholder text, not of real lyrics.

    Deliberately language-agnostic: it judges only the timing, so real
    lyrics in any language (including romaji transliterations that can
    look like nonsense words) are never rejected.
    """
    times = lrc_times(lrc)
    if len(times) < _MIN_LINES_TO_JUDGE:
        return False
    gaps = [round(b - a, 2) for a, b in zip(times, times[1:]) if b >= a]
    if len(gaps) < _MIN_LINES_TO_JUDGE - 1:
        return False
    gap, hits = Counter(gaps).most_common(1)[0]
    return gap > 0 and hits / len(gaps) >= _UNIFORM_RATIO


# A source with nothing to say for an instrumental answers with a marker
# rather than a refusal. Written out, it is a sidecar carrying no lyrics
# that still makes the track look done, so no later pass revisits it.
_NO_LYRICS = re.compile(r"^(instrumental|music|intro|outro|interlude|\W*)$", re.I)


def carries_no_lyrics(lrc: str) -> bool:
    """True when an LRC has timestamps but no actual words.

    Real transcriptions of very short tracks exist - a one-line skit is
    genuine - so this only rejects text that says nothing: empty lines, a
    lone dash, or the word "Instrumental".
    """
    if not lrc:
        return True
    words = []
    for line in lrc.splitlines():
        if not _TIMESTAMP.match(line):
            continue
        text = _WORD_TAG.sub("", _TIMESTAMP.sub("", line, count=1)).strip()
        if text:
            words.append(text)
    if not words:
        return True
    return len(words) <= 2 and all(_NO_LYRICS.match(w) for w in words)


def has_word_timing(lrc: str) -> bool:
    """True for Enhanced (A2) LRC - inline <mm:ss.xx> tags before words."""
    return re.search(r"<\d{1,2}:\d{2}[.:]\d{1,3}>", lrc or "") is not None


_WORD_TAG = re.compile(r"<(\d{1,2}):(\d{2}[.:]\d{1,3})>")


def has_backwards_word_timing(lrc: str) -> bool:
    """True when some line's word tags run backwards.

    A renderer highlighting word by word would jump back mid-line. Real
    lyrics never do this; it only comes from a bad conversion, so a file
    like it is worth fetching again.
    """
    for line in (lrc or "").splitlines():
        times = [int(m[0]) * 60 + float(m[1].replace(":", "."))
                 for m in _WORD_TAG.findall(line)]
        if any(later < earlier for earlier, later in zip(times, times[1:])):
            return True
    return False


# A word nobody can sing. Two tags this close describe the same instant,
# so a highlighter showing one of them skips the other.
_COLLAPSED = 0.02
# Tight but conceivable once - a contraction, a fast rap line. Several in
# one line is not fast singing, it is words with nowhere to go.
_TIGHT = 0.05
_TIGHT_ALLOWED = 1


def has_crowded_word_timing(lrc: str) -> bool:
    """True when some line's word tags are packed too tight to be real.

    The defect a forced aligner leaves when a line has more words than
    its window can hold: the tail gets pinned at whatever minimum step
    the writer enforces. The result passes every other check - the times
    increase, the line timing is real, the words are right - and reads as
    a sound word-by-word file.

    Backwards gaps are ignored here. They are a different fault with its
    own check, and counting them twice would make one bad file look like
    two problems.
    """
    for line in (lrc or "").splitlines():
        times = [int(m[0]) * 60 + float(m[1].replace(":", "."))
                 for m in _WORD_TAG.findall(line)]
        gaps = [b - a for a, b in zip(times, times[1:]) if b >= a]
        if not gaps:
            continue
        if min(gaps) <= _COLLAPSED:
            return True
        if sum(1 for gap in gaps if gap < _TIGHT) > _TIGHT_ALLOWED:
            return True
    return False


def _primary_artist(artist: str) -> str:
    """"Billie Eilish, Khalid" -> "Billie Eilish"; the name a lyrics
    database files the track under."""
    return _ARTIST_SEP.split(artist, 1)[0].strip() or artist.strip()


def _simplify_title(title: str) -> str:
    """"lovely (with Khalid)" / "Song (Remastered)" -> the bare title."""
    simple = _PAREN_SUFFIX.sub("", _FEAT.sub("", title)).strip()
    return simple or title.strip()


def _get_json(url: str, params: dict):
    try:
        response = requests.get(url, params=params, timeout=TIMEOUT,
                                headers={"User-Agent": USER_AGENT})
    except requests.RequestException as exc:
        raise LyricsUnavailable("could not reach %s: %s" % (url, exc)) from exc
    if response.status_code in RETRYABLE_STATUS:
        raise LyricsUnavailable("%s returned %s" % (url, response.status_code))
    if not response.ok:  # 404 = no lyrics known; normal
        return None
    try:
        return response.json()
    except ValueError:
        return None


# LRCLIB keeps word timing in a Lyricsfile - a YAML document every record
# carries beside syncedLyrics - not in syncedLyrics, which is line-level
# only. Lyricsfile 1.0 (a draft): lines[] of {text, start_ms, end_ms?,
# words[]?}, each word {text, start_ms, end_ms?}, word text carrying its
# own whitespace.
LYRICSFILE_MAX = 2_000_000


def lyricsfile_to_lrc(document: str) -> Optional[str]:
    """Enhanced (A2) LRC from a Lyricsfile's word timing, written the way
    Apple's is: a [mm:ss.xx] line time, then <mm:ss.xx> before each word.

    None when it has no word timing at all - the line-level syncedLyrics
    beside it is the better answer then - or cannot be read. A line
    without words of its own keeps its line timing. Time is forced to run
    forwards within a line, as for Apple: a word stamped before the one
    ahead of it would make a player rewind mid-line.
    """
    if not document or len(document) > LYRICSFILE_MAX:
        return None
    try:
        data = yaml.safe_load(document)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict) or str(data.get("version")) != "1.0":
        return None     # an unknown version is not read as 1.0
    rows, any_words = [], False
    for line in data.get("lines") or []:
        if not isinstance(line, dict):
            continue
        start = _ms(line.get("start_ms"))
        if start is None:
            continue
        rendered = _render_lyricsfile_words(line.get("words"), start)
        if rendered:
            any_words = True
        else:
            rendered = " ".join(str(line.get("text") or "").split())
        rows.append((start, "[%s]%s" % (apple._stamp(start / 1000.0), rendered)))
    if not any_words:
        return None
    rows.sort(key=lambda row: row[0])
    return "\n".join(text for _, text in rows)


def _ms(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value >= 0 else None


def _render_lyricsfile_words(words, line_start: int) -> str:
    pieces, running, gap = [], line_start, False
    for word in words or []:
        if not isinstance(word, dict):
            continue
        raw = str(word.get("text") or "")
        text = raw.strip()
        gap = gap or raw[:1].isspace()
        if not text:
            gap = gap or bool(raw)
            continue
        at = _ms(word.get("start_ms"))
        if at is None or at < running:
            at = running
        running = at
        if pieces and gap:
            pieces.append(" ")
        pieces.append("<%s>%s" % (apple._stamp(at / 1000.0), text))
        gap = raw[-1:].isspace()
    return "".join(pieces)


def _synced_of(row, words: bool = False) -> Optional[str]:
    """The lyrics in an LRCLIB record: word-by-word from its Lyricsfile
    when asked for and it has them, else its line-level syncedLyrics."""
    if not isinstance(row, dict):
        return None
    if words and row.get("hasWordSync"):
        rendered = lyricsfile_to_lrc(row.get("lyricsfile") or "")
        if rendered:
            return rendered
    # Plain-only results are intentionally skipped.
    return (row.get("syncedLyrics") or "").strip() or None


def _lrclib_get(artist: str, title: str, album: str,
                duration_seconds: Optional[int], words: bool = False) -> Optional[str]:
    params = {"artist_name": artist, "track_name": title}
    if album:
        params["album_name"] = album
    if duration_seconds:
        params["duration"] = str(int(duration_seconds))
    return _synced_of(_get_json(LRCLIB_GET, params), words)


def _is_same_track(row: dict, artist: str, title: str) -> bool:
    """Whether a search hit really is the track we asked for. /api/search
    matches loosely, so without this a generic title can pull back a
    completely different song's lyrics."""
    def ratio(a, b):
        return SequenceMatcher(None, a, b).ratio()

    if ratio(base_title(row.get("trackName") or ""),
             base_title(title)) < SEARCH_MIN_TITLE_RATIO:
        return False
    return ratio(normalize_artist(row.get("artistName") or ""),
                 normalize_artist(artist)) >= SEARCH_MIN_ARTIST_RATIO


def _lrclib_search(artist: str, title: str,
                   duration_seconds: Optional[int], words: bool = False) -> Optional[str]:
    """Fuzzy lookup: of the candidates that really are this track, take
    the synced one closest to our duration."""
    rows = _get_json(LRCLIB_SEARCH,
                     {"artist_name": artist, "track_name": title})
    if not isinstance(rows, list):
        return None
    best, best_delta = None, None
    for row in rows:
        synced = _synced_of(row, words)
        if not synced or not _is_same_track(row, artist, title):
            continue
        row_duration = row.get("duration")
        if duration_seconds and row_duration:
            delta = abs(float(row_duration) - float(duration_seconds))
            if delta > SEARCH_DURATION_TOLERANCE:
                continue  # a different recording of the same song
        else:
            delta = float("inf")
        if best is None or delta < best_delta:
            best, best_delta = synced, delta
    return best


def _lrclib(artist: str, title: str, album: str,
            duration_seconds: Optional[int], words: bool = False) -> Optional[str]:
    """LRCLIB, tried from most precise to most forgiving.

    /api/get is an exact match - the album has to agree and the duration
    must be within ~2s - so one strict call misses a lot in practice:
    album names differ between taggers, and a YouTube rip is often a
    couple of seconds off the release. Each step drops one constraint,
    and /api/search is the fuzzy last resort.
    """
    artist, title = artist.strip(), title.strip()
    primary, simple = _primary_artist(artist), _simplify_title(title)
    loosened = (primary, simple) != (artist, title)

    attempts = [(artist, title, album, duration_seconds),
                (artist, title, "", duration_seconds)]
    if loosened:
        attempts.append((primary, simple, "", duration_seconds))

    seen = set()
    for one_artist, one_title, one_album, one_duration in attempts:
        key = (one_artist.lower(), one_title.lower(), one_album.lower(), one_duration)
        if key in seen:
            continue
        seen.add(key)
        lrc = _lrclib_get(one_artist, one_title, one_album, one_duration, words)
        if lrc:
            return lrc

    for one_artist, one_title in ([(artist, title), (primary, simple)]
                                  if loosened else [(artist, title)]):
        lrc = _lrclib_search(one_artist, one_title, duration_seconds, words)
        if lrc:
            return lrc
    return None


def _musixmatch(artist, title, album, duration_seconds, token):
    if not token:
        return None
    try:
        return musixmatch.fetch_synced(token, artist, title, duration_seconds)
    except musixmatch.MusixmatchUnavailable as exc:
        raise LyricsUnavailable(str(exc)) from exc
    except Exception:
        return None


def _apple(artist, title, duration_seconds, token, storefront, word_by_word,
           wait=True, on_candidates=None):
    if not token:
        return None
    try:
        return apple.fetch_synced(token, artist, title, duration_seconds,
                                  storefront=storefront or "us",
                                  word_by_word=word_by_word, wait=wait)
    except apple.NeedsChoice as refused:
        # Apple had candidates and we turned them all away. Not a miss to
        # record silently: hand them up so a person can look, then carry
        # on down the chain, because another source may still have this.
        if on_candidates:
            on_candidates(refused.candidates)
        return None
    except apple.AppleUnavailable as exc:
        raise LyricsUnavailable(str(exc)) from exc
    except Exception:
        return None


PROVIDERS = ("lrclib", "musixmatch", "apple")


def fetch_synced_lyrics(artist: str, title: str, album: str = "",
                        duration_seconds: Optional[int] = None,
                        musixmatch_token: str = "",
                        provider: str = "lrclib",
                        apple_token: str = "",
                        apple_storefront: str = "us",
                        word_by_word: bool = False,
                        word_only: bool = False,
                        on_candidates=None) -> Optional[str]:
    """The LRC text for this track, or None when no *synced* lyrics exist.

    Raises LyricsUnavailable when nothing was found *and* some source
    could not be reached, so a caller can tell a track that has no lyrics
    from one whose sources were down and retry only the latter.

    `provider` picks which source is tried first; the others follow as
    fallbacks. Musixmatch and Apple are only attempted when their token is
    configured, so an unconfigured source costs nothing. Duration is
    passed whenever known so every source returns the right recording.

    Two sources can supply per-word timing: Apple, measured, and LRCLIB,
    whose Lyricsfile carries word timing for some tracks - often aligned
    by a tool rather than measured. With word_by_word, Enhanced (A2) LRC
    comes from Apple when it has it, else from LRCLIB, before any
    line-level answer.

    word_only is for the upgrade pass, whose caller keeps a result only
    when it has per-word timing. Musixmatch cannot supply that, so it is
    not asked: a round trip spent on an answer guaranteed to be discarded.
    """
    if not artist or not title:
        return None

    memo = {}
    # Sources that could not be asked, as opposed to ones that answered
    # "nothing". If we end up empty-handed and any source is in here, the
    # track is unresolved rather than lyric-less, and saying so is the
    # whole point: only then can a caller retry it later.
    unreachable = []

    def source(name):
        """Each source is asked at most once per track."""
        if name not in memo:
            try:
                if name == "lrclib":
                    memo[name] = _lrclib(artist, title, album, duration_seconds,
                                         words=word_by_word)
                elif name == "musixmatch":
                    memo[name] = _musixmatch(artist, title, album,
                                             duration_seconds, musixmatch_token)
                else:
                    # Only wait out an Apple rate limit when nothing else
                    # could answer; otherwise skip it and let the others try.
                    memo[name] = _apple(artist, title, duration_seconds,
                                        apple_token, apple_storefront,
                                        word_by_word, wait=word_only,
                                        on_candidates=on_candidates)
            except LyricsUnavailable as exc:
                # Keep asking the rest: another source may still have it,
                # and a hit is a better outcome than a deferral.
                unreachable.append("%s (%s)" % (name, exc))
                memo[name] = None
        return memo[name]

    def give_up():
        if unreachable:
            raise LyricsUnavailable("; ".join(unreachable))
        return None

    def usable(lrc):
        # Never accept generated placeholder text, whatever returned it,
        # nor a marker standing in for an instrumental's absent lyrics.
        return (bool(lrc) and not looks_synthetic(lrc)
                and not carries_no_lyrics(lrc))

    # The sources of per-word timing come first when that is what was
    # asked for - otherwise a line-level hit from a source earlier in the
    # order wins and they are never asked, silently downgrading every
    # track the others happen to have. Apple's timing is measured, so it
    # leads; LRCLIB's Lyricsfile follows.
    if word_by_word and apple_token:
        lrc = source("apple")
        if usable(lrc) and has_word_timing(lrc):
            return stamp_source(lrc, "apple")
    if word_by_word:
        lrc = source("lrclib")
        if usable(lrc) and has_word_timing(lrc):
            return stamp_source(lrc, "lrclib")

    if word_only:
        # Nothing else can answer this question, so stop here rather than
        # walk the whole chain for a result the caller will throw away.
        return give_up()

    primary = provider if provider in PROVIDERS else "lrclib"
    order = [primary] + [name for name in PROVIDERS if name != primary]
    for name in order:
        lrc = source(name)
        if usable(lrc):
            return stamp_source(lrc, name)
    return give_up()
