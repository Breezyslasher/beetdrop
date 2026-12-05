"""Backfill synced lyrics for tracks already in the library.

Walks the music library, finds audio files that have no .lrc sidecar yet,
reads their tags, and fetches synced lyrics through the same
LRCLIB/Musixmatch pipeline a fresh grab uses. Best effort per track: a
missing match or a network error is counted and skipped, never fatal.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import mutagen

from .cleaning import clean_title
from .config import Config
from .library import write_lyrics_sidecar
from .lyrics import (
    LyricsUnavailable,
    carries_no_lyrics,
    fetch_synced_lyrics,
    has_backwards_word_timing,
    has_word_timing,
    looks_synthetic,
    lyric_provenance,
)
from .matching import normalize_artist

# Leading track (and disc) number on a filename: "02 - ", "1-02 - ", "02. ",
# and - the common case this missed for a long time - a bare "06 Title" with
# nothing but a space after the number. Requiring punctuation meant every
# "NN Title.m4a" in a ripped album was searched for as "06 Chance To Love
# You More", which no catalogue has. "2-04 Title" was worse: it stripped
# only the disc part and searched for "04 Title".
_TRACK_PREFIX = re.compile(r"^(?:\d{1,2}\s*-\s*)?\d{1,3}(?:\s*[-.]\s*|\s+)(?=\S)")
# Runs of whitespace, which junk tags are full of.
_WHITESPACE = re.compile(r"\s+")
# Trailing " (1999)" year on an album folder.
_YEAR_SUFFIX = re.compile(r"\s*\((?:19|20)\d{2}\)\s*$")

# Audio we tag/file; the video library's .mp4 files are ignored.
AUDIO_EXTS = (".opus", ".ogg", ".mp3", ".m4a", ".flac")
# Seconds to wait between lookups. This was dropped to 0 to speed up a
# full-library pass and Apple started returning 429 on a real library, so
# it is back: running flat out is what provoked the rate limit, and once
# provoked it blocks the Settings token test too, not just the scan.
# 0.2 is the value that ran for weeks without complaint. Set
# LYRICS_REQUEST_SPACING=0 to run flat out anyway.
REQUEST_SPACING = float(os.environ.get("LYRICS_REQUEST_SPACING", "0.2"))


def _noop(*args) -> None:
    pass


@dataclass
class CoverageEstimate:
    """How much of the library Apple could serve word-by-word.

    Keeps "Apple never found this track" apart from "Apple found it and
    has no word timing". Lumping them together, as this first did, blames
    Apple for what is really a failed match - and on a library with rough
    tags that is most of the gap, so the headline percentage came out far
    below what Apple could actually supply.
    """
    population: int = 0     # line-level tracks an upgrade would visit
    checked: int = 0        # tracks we got as far as asking about
    matched: int = 0        # of those, ones Apple recognised
    word_level: int = 0     # of the matches, ones with word timing
    not_found: int = 0      # Apple recognised nothing - a matching failure
    no_word: int = 0        # matched, but Apple has no word timing
    deferred: int = 0       # rate-limited or unreachable
    skipped: int = 0        # no usable artist/title to search with
    # Names, capped, so the numbers can be checked by eye.
    word_files: list = field(default_factory=list)
    not_found_files: list = field(default_factory=list)
    matched_examples: list = field(default_factory=list)

    @property
    def pct(self) -> float:
        """Share of the tracks Apple recognised. The honest headline: it
        says what Apple has, not how good our metadata is."""
        return 100.0 * self.word_level / self.matched if self.matched else 0.0

    @property
    def pct_of_all(self) -> float:
        """Share of everything asked about, matching failures included -
        what an upgrade pass would actually deliver today."""
        return 100.0 * self.word_level / self.checked if self.checked else 0.0

    @property
    def match_pct(self) -> float:
        return 100.0 * self.matched / self.checked if self.checked else 0.0

    @property
    def margin(self) -> float:
        """95% confidence half-width on pct, in percentage points, with
        the finite-population correction."""
        if self.matched < 2:
            return 100.0
        share = self.word_level / self.matched
        spread = (share * (1 - share) / self.matched) ** 0.5
        if self.population > self.matched:
            spread *= ((self.population - self.matched)
                       / (self.population - 1)) ** 0.5
        return 100.0 * 1.96 * spread

    @property
    def projected(self) -> int:
        """Tracks an upgrade would actually improve, matching failures
        included - those deliver nothing however good Apple's catalogue is."""
        return int(round(self.population * self.pct_of_all / 100.0))


def estimate_word_coverage(config: Config, sample: int = 100,
                           on_detail: Callable[[str], None] = _noop,
                           on_progress: Callable[[float], None] = _noop,
                           seed: Optional[int] = None) -> CoverageEstimate:
    """Ask Apple about a random sample of the tracks an upgrade would
    visit, and report what share of them it has word timing for.

    Goes straight to Apple rather than through the provider chain: only
    Apple has word timing, and asking directly is what makes it possible
    to say whether a track failed because Apple has nothing or because
    nothing we searched for matched. sample=0 checks every track.

    Read-only, and safe to interrupt.
    """
    import random

    from . import apple
    from .lyrics import LyricsUnavailable

    files = list(iter_audio_line_level_lyrics(config.music_root))
    result = CoverageEstimate(population=len(files))
    if not files:
        return result
    chosen = (files if sample <= 0 or sample >= len(files)
              else random.Random(seed).sample(files, sample))
    on_detail("asking Apple about %d of %d tracks..." % (len(chosen), len(files)))
    storefront = config.apple_storefront or "us"

    def note(bucket: list, text: str) -> None:
        if len(bucket) < 50:
            bucket.append(text)

    for index, path in enumerate(chosen):
        artist, title, album, duration = read_track_meta(path) or ("", "", "", None)
        if not artist or not title:
            p_artist, p_title, p_album = meta_from_path(path, config.music_root)
            artist, title = artist or p_artist, title or p_title
        title = tidy_track_name(title, artist)
        if not (artist and title):
            result.skipped += 1
        else:
            result.checked += 1
            try:
                developer = apple.fetch_developer_token()
                song = apple.search_song_row(developer, storefront, artist,
                                             title, duration)
                if song is None:
                    result.not_found += 1
                    note(result.not_found_files, "%s - %s" % (artist, title))
                else:
                    result.matched += 1
                    attributes = song.get("attributes") or {}
                    note(result.matched_examples, "%s - %s  ->  %s - %s" % (
                        artist, title, attributes.get("artistName"),
                        attributes.get("name")))
                    ttml = None
                    if apple.has_synced_lyrics(song) is not False:
                        ttml = apple.fetch_ttml(developer, config.apple_token,
                                                storefront, song.get("id"))
                    if ttml and apple.is_word_level(ttml):
                        result.word_level += 1
                        note(result.word_files, "%s - %s" % (artist, title))
                    else:
                        result.no_word += 1
            except (apple.AppleUnavailable, LyricsUnavailable) as exc:
                result.checked -= 1
                result.deferred += 1
                if result.deferred <= 3:
                    on_detail("deferred: %s" % exc)
            except Exception:
                result.no_word += 1
        if REQUEST_SPACING:
            time.sleep(REQUEST_SPACING)
        on_progress((index + 1) / len(chosen) * 100.0)
        on_detail("%d/%d checked, %d matched, %d with word-by-word" % (
            index + 1, len(chosen), result.matched, result.word_level))
    return result


@dataclass
class RichsyncEstimate:
    """Whether Musixmatch is worth adding as a second word-by-word source.

    Apple was the first, and every track it cannot serve falls to LRCLIB's
    Lyricsfile or goes without word timing. Musixmatch has a word-level tier of its own -
    richsync - and the question is not whether it exists but how much of
    *this* library it covers, and specifically how much of the part Apple
    already fails on. A source that only duplicates Apple is worth
    nothing.

    has_richsync is a flag on the match, and the last flag taken on trust
    was wrong 9 times in 17, so a sample of the tracks it claims are
    covered is fetched for real and rendered.
    """
    population: int = 0     # tracks with no word timing today
    checked: int = 0        # tracks we got as far as asking about
    matched: int = 0        # of those, ones that were really the track
    wrong_match: int = 0    # answered, but with a different song
    claimed: int = 0        # of the matches, ones flagged has_richsync
    verified: int = 0       # of those fetched, ones that really returned words
    fetched: int = 0        # how many claims were actually tested
    deferred: int = 0       # rate-limited or unreachable
    skipped: int = 0        # no usable artist/title to search with
    claimed_files: list = field(default_factory=list)
    matched_examples: list = field(default_factory=list)
    wrong_match_files: list = field(default_factory=list)
    samples: list = field(default_factory=list)   # rendered LRC, to eyeball

    @property
    def pct(self) -> float:
        """Share of the tracks Musixmatch recognised."""
        return 100.0 * self.claimed / self.matched if self.matched else 0.0

    @property
    def pct_of_all(self) -> float:
        """Share of everything asked about - what a pass would deliver."""
        return 100.0 * self.claimed / self.checked if self.checked else 0.0

    @property
    def match_pct(self) -> float:
        return 100.0 * self.matched / self.checked if self.checked else 0.0

    @property
    def flag_pct(self) -> float:
        """How often the has_richsync flag told the truth."""
        return 100.0 * self.verified / self.fetched if self.fetched else 0.0

    @property
    def margin(self) -> float:
        """95% half-width on pct_of_all, with the finite-population
        correction - the sample is a real slice of the population."""
        if self.checked < 2:
            return 100.0
        share = self.claimed / self.checked
        spread = (share * (1 - share) / self.checked) ** 0.5
        if self.population > self.checked:
            spread *= ((self.population - self.checked)
                       / (self.population - 1)) ** 0.5
        return 100.0 * 1.96 * spread

    @property
    def projected(self) -> int:
        return int(round(self.population * self.pct_of_all / 100.0))


def estimate_richsync_coverage(config: Config, sample: int = 100,
                               verify: int = 5,
                               on_detail: Callable[[str], None] = _noop,
                               on_progress: Callable[[float], None] = _noop,
                               seed: Optional[int] = None) -> RichsyncEstimate:
    """Ask Musixmatch about a random sample of the tracks that have no
    word timing today, and report how many it has richsync for.

    The population is deliberately the tracks Apple has already failed to
    serve word-by-word - a second source is only worth having for the
    part the first one misses, so measuring against the whole library
    would flatter it.

    Read-only, and safe to interrupt. verify says how many of the tracks
    flagged as covered to actually fetch, since a flag is not evidence.
    """
    import random

    from . import musixmatch

    files = list(iter_audio_line_level_lyrics(config.music_root))
    result = RichsyncEstimate(population=len(files))
    if not files:
        return result
    token = config.musixmatch_token
    if not token:
        try:
            token = musixmatch.fetch_token()
        except musixmatch.MusixmatchError as exc:
            on_detail("no Musixmatch token: %s" % exc)
            return result

    chosen = (files if sample <= 0 or sample >= len(files)
              else random.Random(seed).sample(files, sample))
    on_detail("asking Musixmatch about %d of %d tracks with no word timing..."
              % (len(chosen), len(files)))

    def note(bucket: list, text: str) -> None:
        if len(bucket) < 50:
            bucket.append(text)

    for index, path in enumerate(chosen):
        artist, title, album, duration = read_track_meta(path) or ("", "", "", None)
        if not artist or not title:
            p_artist, p_title, p_album = meta_from_path(path, config.music_root)
            artist, title = artist or p_artist, title or p_title
        title = tidy_track_name(title, artist)
        if not (artist and title):
            result.skipped += 1
        else:
            result.checked += 1
            try:
                found = musixmatch.probe_track(token, artist, title, duration)
                if not found or not found.get("track_id"):
                    pass    # matched nothing; counted by omission
                elif not found.get("looks_right", True):
                    # Musixmatch answers with its best effort rather than
                    # nothing, so an unchecked match rate is always 100%.
                    result.wrong_match += 1
                    note(result.wrong_match_files, "%s - %s  ->  %s - %s" % (
                        artist, title, found.get("artist"), found.get("title")))
                else:
                    result.matched += 1
                    note(result.matched_examples, "%s - %s  ->  %s - %s" % (
                        artist, title, found.get("artist"), found.get("title")))
                    if found["has_richsync"]:
                        result.claimed += 1
                        note(result.claimed_files, "%s - %s" % (artist, title))
                        if result.fetched < verify:
                            result.fetched += 1
                            lrc = musixmatch.fetch_richsync(
                                token, found["track_id"], duration)
                            if lrc and has_word_timing(lrc):
                                result.verified += 1
                                note(result.samples, "%s - %s\n%s" % (
                                    artist, title,
                                    "\n".join(lrc.splitlines()[:4])))
                            else:
                                note(result.samples,
                                     "%s - %s  ->  flagged, but no words came "
                                     "back" % (artist, title))
            except musixmatch.MusixmatchUnavailable as exc:
                result.checked -= 1
                result.deferred += 1
                if result.deferred <= 3:
                    on_detail("deferred: %s" % exc)
            except Exception:
                pass
        if REQUEST_SPACING:
            time.sleep(REQUEST_SPACING)
        on_progress((index + 1) / len(chosen) * 100.0)
        on_detail("%d/%d checked, %d matched, %d with richsync" % (
            index + 1, len(chosen), result.matched, result.claimed))
    return result


@dataclass
class SkipCheck:
    """Whether Apple's hasTimeSyncedLyrics flag can be trusted to skip a
    track without asking for its lyrics.

    The flag is read off an anonymous catalog search, and the saving is
    real - one request instead of two - but the whole thing rests on the
    flag being accurate without an account, which was never verified.
    A single track that Apple flags false and then serves lyrics for
    means the skip is silently discarding lyrics, and must come out.
    """
    searched: int = 0        # tracks looked up
    flagged_false: int = 0   # of those, ones Apple said have no synced lyrics
    had_lyrics: int = 0      # of those, ones that returned lyrics anyway
    had_word: int = 0        # of those, ones with word timing
    deferred: int = 0
    wrong_examples: list = field(default_factory=list)

    @property
    def flag_is_wrong(self) -> bool:
        return self.had_lyrics > 0

    @property
    def wrong_pct(self) -> float:
        return (100.0 * self.had_lyrics / self.flagged_false
                if self.flagged_false else 0.0)


def verify_skip_flag(config: Config, sample: int = 30,
                     max_searches: int = 400,
                     on_detail: Callable[[str], None] = _noop) -> SkipCheck:
    """Fetch lyrics for tracks Apple says have none, and see if it lied.

    Read-only and deliberately wasteful: it makes exactly the request the
    skip exists to avoid, because that is the only way to find out
    whether avoiding it loses anything.
    """
    from . import apple

    result = SkipCheck()
    storefront = config.apple_storefront or "us"
    for path in iter_audio_line_level_lyrics(config.music_root):
        if result.flagged_false >= sample or result.searched >= max_searches:
            break
        artist, title, _, duration = read_track_meta(path) or ("", "", "", None)
        if not artist or not title:
            p_artist, p_title, _ = meta_from_path(path, config.music_root)
            artist, title = artist or p_artist, title or p_title
        title = tidy_track_name(title, artist)
        if not (artist and title):
            continue
        result.searched += 1
        try:
            developer = apple.fetch_developer_token()
            song = apple.search_song_row(developer, storefront, artist, title,
                                         duration)
            if song is None or apple.has_synced_lyrics(song) is not False:
                continue
            result.flagged_false += 1
            # The request the skip would have avoided.
            ttml = apple.fetch_ttml(developer, config.apple_token, storefront,
                                    song.get("id"))
            if ttml:
                result.had_lyrics += 1
                word = apple.is_word_level(ttml)
                if word:
                    result.had_word += 1
                if len(result.wrong_examples) < 20:
                    result.wrong_examples.append("%s - %s (%s)" % (
                        artist, title, "word-by-word" if word else "line-level"))
        except Exception as exc:
            result.deferred += 1
            if result.deferred <= 3:
                on_detail("deferred: %s" % exc)
        if REQUEST_SPACING:
            time.sleep(REQUEST_SPACING)
        on_detail("%d searched, %d flagged 'no synced lyrics', %d of those "
                  "had lyrics anyway" % (result.searched, result.flagged_false,
                                         result.had_lyrics))
    return result


@dataclass
class BackfillResult:
    total: int      # audio files found without a .lrc sidecar
    added: int      # sidecars written
    skipped: int    # files with no usable artist/title tags
    no_match: int   # looked up but no synced lyrics found
    upgraded: int = 0  # line-level sidecars replaced with word-level
    purged: int = 0  # bogus placeholder sidecars deleted first
    # Tracks a source could not be asked about - rate limits, a rotated
    # token, a dropped connection. Deliberately not counted as no_match:
    # these may well have lyrics, and running the pass again picks them
    # up, so a run that hits many is incomplete rather than finished.
    deferred: int = 0


@dataclass
class LyricsStats:
    """A read-only picture of the library's lyric coverage."""
    audio_files: int = 0
    with_lyrics: int = 0
    word_level: int = 0    # Enhanced (A2) - inline per-word timing
    line_level: int = 0
    missing: int = 0
    placeholder: int = 0   # generated junk still sitting in the library
    # Word-level files whose tags run backwards mid-line: they look like
    # a win in the word_level count but a player highlighting them jumps
    # about, so they are called out separately. Counted inside word_level.
    backwards: int = 0
    # Which tracks fall in each bucket, as paths relative to the library.
    # Capped by the caller so a big library cannot flood a response.
    line_level_files: list = field(default_factory=list)
    missing_files: list = field(default_factory=list)
    placeholder_files: list = field(default_factory=list)
    backwards_files: list = field(default_factory=list)

    @property
    def coverage_pct(self) -> float:
        return 100.0 * self.with_lyrics / self.audio_files if self.audio_files else 0.0

    @property
    def word_pct(self) -> float:
        return 100.0 * self.word_level / self.with_lyrics if self.with_lyrics else 0.0


def lyrics_stats(root: Path, sample: int = 50) -> LyricsStats:
    """Count how much of the library has lyrics, and how much of that is
    word-by-word, naming the tracks in each bucket.

    sample caps how many names are collected per bucket; 0 collects every
    one, which is what the CLI uses so the output can be piped. Reads
    only; nothing is written or fetched.
    """
    stats = LyricsStats()

    def note(bucket: list, path: Path) -> None:
        if sample == 0 or len(bucket) < sample:
            try:
                bucket.append(str(path.relative_to(root)))
            except ValueError:
                bucket.append(str(path))

    for path in sorted(root.rglob("*")):
        if not (path.is_file() and path.suffix.lower() in AUDIO_EXTS):
            continue
        stats.audio_files += 1
        sidecar = path.with_suffix(".lrc")
        if not sidecar.is_file():
            note(stats.missing_files, path)
            continue
        stats.with_lyrics += 1
        try:
            text = sidecar.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if has_word_timing(text):
            stats.word_level += 1
            if has_backwards_word_timing(text):
                stats.backwards += 1
                note(stats.backwards_files, path)
        else:
            stats.line_level += 1
            note(stats.line_level_files, path)
        if looks_synthetic(text):
            stats.placeholder += 1
            note(stats.placeholder_files, path)
    stats.missing = stats.audio_files - stats.with_lyrics
    return stats


def iter_lyrics_files(root: Path):
    for path in sorted(root.rglob("*.lrc")):
        if path.is_file():
            yield path


def find_bad_lyrics(root: Path) -> list:
    """Existing .lrc sidecars worth deleting: generated placeholder text
    with perfectly uniform line timing, and files carrying no lyrics at
    all - a lone "Instrumental" or an empty timestamp, which still makes
    the track look done so no later pass revisits it."""
    bad = []
    for path in iter_lyrics_files(root):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if looks_synthetic(text) or carries_no_lyrics(text):
            bad.append(path)
    return bad


def purge_bad_lyrics(root: Path, on_detail: Callable[[str], None] = None) -> int:
    """Delete placeholder .lrc sidecars so they can be re-fetched. Only
    files that fail the synthetic check are removed - real lyrics, in any
    language, are never touched."""
    removed = 0
    for path in find_bad_lyrics(root):
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    if on_detail:
        on_detail("removed %d placeholder lyric files" % removed)
    return removed


@dataclass
class TagResult:
    """What a source-tagging pass could and could not establish."""

    total: int = 0        # sidecars found
    already: int = 0      # already named a writer
    tagged: int = 0       # word-level, so provably Apple
    unknowable: int = 0   # line-level: any of the three could have written it
    foreign: int = 0      # word-level, but converted here by another tool


def tag_existing_sources(root: Path,
                         on_detail: Callable[[str], None] = _noop) -> TagResult:
    """Write a source tag onto sidecars that predate the tag.

    Offline, and it never guesses. Until LRCLIB's word timing was read -
    in the same build that tags every file it writes - Apple was the only
    source of per-word timing, so an untagged word-level sidecar Beetdrop
    wrote can only have come from Apple: an inference from what the
    sources were capable of, not a hunch, and it covers exactly the files
    a rendering defect would spoil.

    That inference holds only while Beetdrop is the sole thing writing
    word timing into the library. A forced aligner converting line-level
    lyrics to word-by-word breaks it, so two things are left alone: a
    file that already names its writer in [re:], whoever that is, and one
    with a .lrc.bak beside it, which is what an in-place conversion
    leaves behind. Better to report those as undetermined than to file
    another tool's work under Apple.

    A line-level sidecar is left untagged. LRCLIB, Musixmatch and Apple
    can all produce one, nothing in the file distinguishes them, and
    writing a plausible source would turn "unrecorded" into a wrong
    answer that later reads as fact. Establishing those would mean asking
    every source for every track and comparing the text - thousands of
    rate-limited round trips to recover bookkeeping - so it is offered as
    a fact about the library rather than done silently.

    The build is stamped as unknown: which version rendered a file that
    already existed is genuinely unrecoverable, and the version is what a
    repair pass reads.
    """
    from .library import replace_text
    from .lyrics import UNKNOWN_VERSION, lyric_provenance, stamp_source

    result = TagResult()
    for path in sorted(root.rglob("*.lrc")):
        if not path.is_file():
            continue
        result.total += 1
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        # Any writer, not just ours: a file that says who made it is not
        # one to guess about.
        if lyric_provenance(text).writer:
            result.already += 1
            continue
        if not has_word_timing(text):
            result.unknowable += 1
            continue
        if path.with_suffix(".lrc.bak").exists():
            result.foreign += 1
            continue
        try:
            replace_text(path, stamp_source(text, "apple", UNKNOWN_VERSION))
            result.tagged += 1
        except OSError:
            continue
    on_detail("tagged %d word-by-word sidecar(s) as Apple; %d line-level "
              "left untagged, since any source could have written them"
              % (result.tagged, result.unknowable))
    if result.foreign:
        on_detail("left %d alone: a .lrc.bak beside them says another tool "
                  "converted these, so the words are not Apple's"
                  % result.foreign)
    return result


def iter_audio_missing_lyrics(root: Path):
    """Every audio file under root that has no .lrc sidecar yet, in a
    stable order."""
    for path in sorted(root.rglob("*")):
        if (path.is_file() and path.suffix.lower() in AUDIO_EXTS
                and not path.with_suffix(".lrc").exists()):
            yield path


def iter_audio_line_level_lyrics(root: Path):
    """Audio whose .lrc an upgrade pass could improve.

    Either it carries no per-word timing at all, or its word tags run
    backwards somewhere - which only a bad conversion produces, and which
    a re-fetch repairs. A sound word-level file, or no sidecar at all, is
    left to the other passes.
    """
    for path in sorted(root.rglob("*")):
        if not (path.is_file() and path.suffix.lower() in AUDIO_EXTS):
            continue
        sidecar = path.with_suffix(".lrc")
        if not sidecar.is_file():
            continue
        try:
            text = sidecar.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not has_word_timing(text) or has_backwards_word_timing(text):
            yield path


def iter_audio_word_level_lyrics(root: Path):
    """Audio whose .lrc carries per-word timing Beetdrop wrote.

    A rendering defect in a word-level sidecar can only be repaired by
    asking again: the file itself no longer records where the word breaks
    were, so nothing on disk can tell a sound file from a spoiled one.
    This yields all of Beetdrop's, for a pass that re-renders the lot.

    Only Beetdrop's. The defect being repaired is in how Beetdrop rendered
    them; a file another tool wrote - a forced aligner's, which says so in
    its [re:] tag or leaves a .lrc.bak beside it - has none of it to
    repair, and replacing it on every run would undo that work for
    whichever tracks Apple has since gained, without anyone choosing that.
    An untagged file with no .lrc.bak is Beetdrop's from before the tag.
    """
    for path in sorted(root.rglob("*")):
        if not (path.is_file() and path.suffix.lower() in AUDIO_EXTS):
            continue
        sidecar = path.with_suffix(".lrc")
        if not sidecar.is_file():
            continue
        try:
            text = sidecar.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not has_word_timing(text):
            continue
        writer = lyric_provenance(text).writer
        if writer.lower() == "beetdrop" or (
                not writer and not sidecar.with_suffix(".lrc.bak").exists()):
            yield path


def tidy_track_name(title: str, artist: str) -> str:
    """Make a usable track name out of whatever a tagger left behind.

    Files from other downloaders often carry no artist tag and the whole
    "Artist - Title (Audio)" string as the title. Searching a catalogue
    with that finds nothing, so the YouTube noise is stripped and a
    leading artist prefix removed - "5 Seconds of Summer - Social
    Casualty (Audio)" becomes "Social Casualty".
    """
    cleaned = clean_title(title or "")
    if artist:
        # "<artist> - <track>" is the usual shape; compare loosely so
        # spacing and case differences do not stop the strip. The dash
        # needs no spaces around it: "Blue October-Conversation Via Radio"
        # is how a lot of ripped files are named.
        head = re.match(r"^(.*?)\s*[-–—:]\s*(.+)$", cleaned)
        if head and normalize_artist(head.group(1)) == normalize_artist(artist):
            cleaned = head.group(2)
        else:
            # No separator at all - "Adele I Found A Boy", "Blue October
            # The Still". Peel words off the front while they still spell
            # the artist, and never take the whole title.
            wanted = normalize_artist(artist)
            words = cleaned.split()
            for count in range(len(words) - 1, 0, -1):
                if normalize_artist(" ".join(words[:count])) == wanted:
                    cleaned = " ".join(words[count:])
                    break
    return _WHITESPACE.sub(" ", cleaned).strip() or (title or "").strip()


def read_track_meta(path: Path):
    """(artist, title, album, duration_seconds) from a file's tags, or None
    if it cannot be read. Missing text fields come back as ""."""
    try:
        audio = mutagen.File(str(path), easy=True)
    except Exception:
        return None
    if audio is None:
        return None

    def first(key: str) -> str:
        value = audio.get(key)
        if isinstance(value, list):
            return value[0] if value else ""
        return value or ""

    duration = None
    if getattr(audio, "info", None) is not None and audio.info.length:
        duration = int(audio.info.length)
    return (first("artist"), first("title"), first("album"), duration)


def read_isrc(path: Path) -> str:
    """The recording's ISRC from its tags, or "".

    An ISRC names one exact recording, so a catalogue lookup by ISRC
    cannot return the wrong version the way a text search can. Every
    format spells it differently and none of them consistently: MP3 uses
    the TSRC frame, Vorbis/FLAC a plain ISRC comment, and MP4 has no
    standard atom at all, only iTunes' freeform one.
    """
    try:
        audio = mutagen.File(str(path))
    except Exception:
        return ""
    if audio is None:
        return ""
    tags = getattr(audio, "tags", None)
    if not tags:
        return ""

    def clean(value) -> str:
        if isinstance(value, (list, tuple)):
            value = value[0] if value else ""
        if isinstance(value, bytes):
            value = value.decode("utf-8", "ignore")
        return str(value).strip().replace("-", "").upper()

    for key in ("TSRC", "ISRC", "isrc",
                "----:com.apple.iTunes:ISRC", "----:com.apple.iTunes:isrc"):
        try:
            if key in tags:
                found = clean(tags[key])
                if found:
                    return found
        except Exception:
            continue
    return ""


def isrc_coverage(root: Path, limit: int = 0) -> tuple:
    """(with_isrc, checked) across the library's audio files."""
    with_isrc = checked = 0
    for path in sorted(root.rglob("*")):
        if not (path.is_file() and path.suffix.lower() in AUDIO_EXTS):
            continue
        checked += 1
        if read_isrc(path):
            with_isrc += 1
        if limit and checked >= limit:
            break
    return with_isrc, checked


def meta_from_path(path: Path, root: Path):
    """Best-effort (artist, title, album) from the folder layout and file
    name when the tags don't carry them. Understands Beetdrop's own layout
    ({Artist}/{Album} ({Year})/{NN} - {Title}.ext and the _review folder)
    and a plain "Artist - Title.ext"."""
    stem = path.stem
    title = _TRACK_PREFIX.sub("", stem).strip() or stem
    try:
        dirs = [d for d in path.relative_to(root).parts[:-1] if d != "_review"]
    except ValueError:
        dirs = [d for d in path.parts[:-1] if d != "_review"]

    artist = ""
    album = ""
    if len(dirs) >= 2:
        # {Artist}/{Album} ({Year})/track
        artist = dirs[-2]
        album = _YEAR_SUFFIX.sub("", dirs[-1]).strip()
    elif len(dirs) == 1:
        folder = dirs[-1]
        # A "_review" bucket names its subfolder "Artist - Title".
        if " - " in folder and " - " not in title:
            artist = folder.split(" - ", 1)[0].strip()
        else:
            artist = folder
    # A "Artist - Title" file name fills in a still-missing artist.
    if not artist and " - " in title:
        left, right = title.split(" - ", 1)
        artist, title = left.strip(), right.strip()
    return artist, title, album


def _lyrics_by_choice(config: Config, song_id: str,
                      word_by_word: bool = False) -> Optional[str]:
    """Lyrics for a track someone has identified by hand."""
    from . import apple
    from .lyrics import stamp_source
    developer = apple.fetch_developer_token()
    lrc = apple.lyrics_for_song(developer, config.apple_token,
                                config.apple_storefront or "us", song_id,
                                word_by_word=word_by_word)
    # Hand-picked, but still Apple's text: a sidecar is tagged by where
    # the words came from, not by who chose the song.
    return stamp_source(lrc, "apple") if lrc else lrc


def backfill_lyrics(
    config: Config,
    on_progress: Callable[[float], None] = _noop,
    on_detail: Callable[[str], None] = _noop,
    files: Optional[list] = None,
    purge_bad: bool = False,
    upgrade: bool = False,
    redo_words: bool = False,
    store=None,
) -> BackfillResult:
    """Fetch and write .lrc sidecars for library tracks missing them.

    purge_bad first deletes placeholder sidecars (generated junk), so the
    tracks they were blocking get looked up fresh in the same run.

    upgrade instead revisits tracks that already have a line-level sidecar
    and replaces it when a per-word version can be had. It is the one pass
    that overwrites an existing file, and only ever with the richer form of
    the same lyrics: a result without word timing is discarded rather than
    written over what is already there.

    redo_words widens that to every word-level sidecar, sound or not. It
    is for repairing a defect in how we rendered them, which no test of
    the file can spot - the file no longer says where Apple put the word
    breaks - so the only honest answer is to fetch them all again.

    on_progress/on_detail let the job layer mirror the scan and also act as
    cancellation checkpoints. `files` lets a caller pre-compute the list.
    """
    # Re-rendering wants everything an upgrade does - per-word timing, and
    # a file replaced only by a sound word-level one - over a wider net.
    upgrade = upgrade or redo_words
    purged = 0
    if store is not None:
        # Cheap, and scope-independent: a file either exists or does not,
        # whichever folder this run covers.
        forgotten = store.drop_missing_reviews()
        if forgotten:
            on_detail("forgot %d queued track(s) whose file is gone"
                      % forgotten)
    if purge_bad:
        on_detail("checking existing lyrics for placeholder junk...")
        purged = purge_bad_lyrics(config.music_root, on_detail)
    if files is None:
        if redo_words:
            files = list(iter_audio_word_level_lyrics(config.music_root))
        else:
            files = list(iter_audio_line_level_lyrics(config.music_root)
                         if upgrade else
                         iter_audio_missing_lyrics(config.music_root))
    total = len(files)
    added = skipped = no_match = upgraded = deferred = 0
    # Decisions already made outrank matching, so a rescan never undoes one.
    choices = store.all_choices() if store is not None else {}

    for index, path in enumerate(files):
        meta = read_track_meta(path)
        # Duration comes from the decoded audio, so it is available even
        # when the text tags are not.
        artist, title, album, duration = meta or ("", "", "", None)
        if not artist or not title:
            # Fall back to the folder/file names for a missing artist/title;
            # keep the real duration read from the file.
            p_artist, p_title, p_album = meta_from_path(path, config.music_root)
            artist = artist or p_artist
            title = title or p_title
            album = album or p_album
        # Tag titles are not trustworthy on files other tools wrote.
        title = tidy_track_name(title, artist)
        if not (artist and title):
            skipped += 1
        else:
            chosen = choices.get(str(path))
            if chosen is not None and not chosen.get("song_id"):
                skipped += 1        # marked "leave this one alone"
                if REQUEST_SPACING:
                    time.sleep(REQUEST_SPACING)
                on_progress((index + 1) / total * 100.0)
                continue
            refused = []
            try:
                if chosen:
                    # Identified by hand: no matching, no second-guessing.
                    lrc = _lyrics_by_choice(
                        config, chosen["song_id"],
                        word_by_word=True if upgrade else config.word_lyrics)
                else:
                    lrc = fetch_synced_lyrics(
                        artist, title, album, duration,
                        musixmatch_token=config.musixmatch_token,
                        provider=config.lyrics_provider,
                        apple_token=config.apple_token,
                        apple_storefront=config.apple_storefront,
                        # An upgrade run is an explicit request for per-word
                        # timing, so ask for it whatever the standing setting
                        # - and accept nothing else, which keeps the pass to
                        # the two Apple calls instead of the full chain.
                        word_by_word=True if upgrade else config.word_lyrics,
                        word_only=upgrade,
                        on_candidates=refused.extend)
                unavailable = None
            except LyricsUnavailable as exc:
                # Not a miss: nobody could answer. Leave the track alone so
                # a later run retries it, and say so rather than recording
                # a "no lyrics found" that is not true.
                lrc, unavailable = None, exc
            except Exception:
                lrc, unavailable = None, None
            if unavailable is not None:
                deferred += 1
                if deferred <= 5:
                    on_detail("deferred %s - %s" % (path.name, unavailable))
                elif deferred == 6:
                    on_detail("deferred: further errors not listed individually")
            elif upgrade:
                # Only replace when the answer is actually better. Word
                # timing that runs backwards is not: overwriting a sound
                # line-level sidecar with it makes the track worse, and
                # counting it as an upgrade would report a repair that did
                # not happen.
                if lrc and has_word_timing(lrc) and not has_backwards_word_timing(lrc):
                    try:
                        write_lyrics_sidecar(path, lrc, overwrite=True)
                        upgraded += 1
                    except Exception:
                        no_match += 1
                else:
                    no_match += 1
                    # An upgrade or re-render that keeps the old file says
                    # nothing about why. "Apple has no word timing for this"
                    # is nobody's fault; "every candidate was refused" is a
                    # decision a person can overrule, and on a re-render it
                    # is the difference between a repaired sidecar and one
                    # quietly left spoiled. Queue it, as the fetch pass does.
                    if store is not None:
                        if refused:
                            store.add_review(str(path), artist, title,
                                             int(duration or 0), refused[:8])
                        else:
                            store.drop_review(str(path))
            elif lrc:
                try:
                    write_lyrics_sidecar(path, lrc)
                    added += 1
                    if store is not None:
                        store.drop_review(str(path))
                except Exception:
                    no_match += 1  # write failed; treat as not added
            else:
                no_match += 1
                # Apple offered candidates and every one was refused. That
                # is the only kind of miss a person can usefully overrule,
                # so queue it rather than let it vanish into a count.
                if store is not None:
                    if refused:
                        store.add_review(str(path), artist, title,
                                         int(duration or 0), refused[:8])
                    else:
                        # It failed a different way this time - Apple
                        # offered nothing at all - so whatever was queued
                        # about it is stale. There is nothing to choose
                        # between, and leaving the old candidates up asks
                        # for a decision that no longer applies.
                        store.drop_review(str(path))
            if REQUEST_SPACING:
                time.sleep(REQUEST_SPACING)
        on_detail("%d/%d checked, %d %s" % (
            index + 1, total, upgraded if upgrade else added,
            "upgraded to word-by-word" if upgrade else "lyrics added"))
        if total:
            on_progress((index + 1) / total * 100.0)

    return BackfillResult(total=total, added=added, skipped=skipped,
                          no_match=no_match, upgraded=upgraded, purged=purged,
                          deferred=deferred)
