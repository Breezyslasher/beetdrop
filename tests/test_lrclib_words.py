"""Word-by-word lyrics from LRCLIB's Lyricsfile, other tools' provenance
tags kept, and the re-render pass leaving other tools' files alone."""

import json
from pathlib import Path

import pytest

import beetdrop.lyrics as lyrics_module
from beetdrop.lyrics import (
    _synced_of,
    fetch_synced_lyrics,
    has_word_timing,
    lyric_provenance,
    lyricsfile_to_lrc,
    stamp_source,
    strip_source,
)

# Shaped like a real LRCLIB record (Lyricsfile 1.0, as LRCLIB serves it:
# word text carries its own trailing space, words have start_ms only).
LYRICSFILE = """version: '1.0'
metadata:
  title: Test Song
  artist: Test Artist
  duration_ms: 166000
lines:
- text: Wake up and stretch
  start_ms: 10130
  end_ms: 12410
  words:
  - text: 'Wake '
    start_ms: 10130
  - text: 'up '
    start_ms: 10510
  - text: 'and '
    start_ms: 10770
  - text: stretch
    start_ms: 11070
- text: Coffee on the stove
  start_ms: 12750
  end_ms: 14700
  words:
  - text: 'Coffee '
    start_ms: 12750
  - text: 'on '
    start_ms: 13047
  - text: 'the '
    start_ms: 13641
  - text: stove
    start_ms: 13753
"""

RECORD = {"id": 1, "trackName": "Test Song", "artistName": "Test Artist",
          "duration": 166.0, "hasWordSync": True, "lyricsfile": LYRICSFILE,
          "syncedLyrics": "[00:10.13]Wake up and stretch\n[00:12.75]Coffee on the stove"}


class TestReadingALyricsfile:
    def test_word_timing_becomes_enhanced_lrc(self):
        assert lyricsfile_to_lrc(LYRICSFILE) == (
            "[00:10.13]<00:10.13>Wake <00:10.51>up <00:10.77>and <00:11.07>stretch\n"
            "[00:12.75]<00:12.75>Coffee <00:13.05>on <00:13.64>the <00:13.75>stove")

    def test_a_line_without_words_keeps_its_line_timing(self):
        doc = LYRICSFILE + "- text: '  Hum   along '\n  start_ms: 20000\n"
        assert lyricsfile_to_lrc(doc).endswith("\n[00:20.00]Hum along")

    def test_no_word_timing_at_all_is_none(self):
        # The line-level syncedLyrics beside it is the answer then.
        doc = "version: '1.0'\nmetadata: {title: a, artist: b}\nlines:\n" \
              "- {text: Only lines, start_ms: 1000, end_ms: 2000}\n"
        assert lyricsfile_to_lrc(doc) is None

    def test_time_runs_forwards_within_a_line(self):
        doc = ("version: '1.0'\nmetadata: {title: a, artist: b}\nlines:\n"
               "- text: one two three\n  start_ms: 5000\n  words:\n"
               "  - {text: 'one ', start_ms: 5000}\n"
               "  - {text: 'two ', start_ms: 4000}\n"      # before the line and the word ahead
               "  - {text: three, start_ms: 6000}\n")
        assert lyricsfile_to_lrc(doc) == \
            "[00:05.00]<00:05.00>one <00:05.00>two <00:06.00>three"

    def test_a_language_without_spaces_gets_none_added(self):
        doc = ("version: '1.0'\nmetadata: {title: a, artist: b}\nlines:\n"
               "- text: 君の名前\n  start_ms: 1000\n  words:\n"
               "  - {text: 君の, start_ms: 1000}\n  - {text: 名前, start_ms: 1500}\n")
        assert lyricsfile_to_lrc(doc) == "[00:01.00]<00:01.00>君の<00:01.50>名前"

    def test_overlapping_lines_come_out_in_time_order(self):
        doc = ("version: '1.0'\nmetadata: {title: a, artist: b}\nlines:\n"
               "- text: lead\n  start_ms: 3000\n  words: [{text: lead, start_ms: 3000}]\n"
               "- text: echo\n  start_ms: 2000\n  words: [{text: echo, start_ms: 2000}]\n")
        assert [line[:10] for line in lyricsfile_to_lrc(doc).splitlines()] == \
            ["[00:02.00]", "[00:03.00]"]

    @pytest.mark.parametrize("doc", [
        "", "not: [valid", "- a list", "version: '2.0'\nlines: []",
        "version: '1.0'\nlines: [{text: x, start_ms: -5, words: [{text: x, start_ms: 1}]}]",
        "version: '1.0'\nlines: [{text: x, start_ms: true, words: [{text: x, start_ms: 1}]}]",
    ])
    def test_what_cannot_be_read_is_none(self, doc):
        assert lyricsfile_to_lrc(doc) is None

    def test_yaml_tags_are_not_executed(self):
        doc = "version: '1.0'\nlines: !!python/object/apply:os.system ['true']\n"
        assert lyricsfile_to_lrc(doc) is None


class TestAnLrclibRecord:
    def test_words_only_when_asked_for(self):
        assert has_word_timing(_synced_of(RECORD, words=True))
        assert _synced_of(RECORD) == RECORD["syncedLyrics"]

    def test_line_level_when_it_has_no_word_sync(self):
        record = dict(RECORD, hasWordSync=False)
        assert _synced_of(record, words=True) == RECORD["syncedLyrics"]


APPLE_WORDS = "[00:01.00]<00:01.00>Apple <00:01.50>words"
APPLE_LINE = "[00:01.00]Apple line"


def chain(monkeypatch, apple=None, lrclib_rows=(RECORD,)):
    asked = []

    def fake_get_json(url, params):
        asked.append(url)
        return dict(lrclib_rows[0]) if lrclib_rows and "/get" in url else list(lrclib_rows)

    monkeypatch.setattr(lyrics_module, "_get_json", fake_get_json)
    monkeypatch.setattr(lyrics_module, "_apple", lambda *a, **k: apple)
    monkeypatch.setattr(lyrics_module.musixmatch, "fetch_synced", lambda *a, **k: None)
    return asked


class TestWhichWordTimingWins:
    def test_apple_word_timing_first(self, monkeypatch):
        chain(monkeypatch, apple=APPLE_WORDS)
        lrc = fetch_synced_lyrics("Test Artist", "Test Song", duration_seconds=166,
                                  apple_token="t", word_by_word=True)
        assert strip_source(lrc) == APPLE_WORDS
        assert lyric_provenance(lrc).source == "apple"

    def test_lrclib_word_timing_before_any_line_level(self, monkeypatch):
        chain(monkeypatch, apple=APPLE_LINE)
        lrc = fetch_synced_lyrics("Test Artist", "Test Song", duration_seconds=166,
                                  apple_token="t", provider="apple", word_by_word=True)
        assert has_word_timing(lrc)
        assert lyric_provenance(lrc)[2:] == ("lrclib", "word")

    def test_without_an_apple_token_too(self, monkeypatch):
        chain(monkeypatch)
        lrc = fetch_synced_lyrics("Test Artist", "Test Song", duration_seconds=166,
                                  word_by_word=True)
        assert lyric_provenance(lrc)[2:] == ("lrclib", "word")

    def test_line_mode_gets_line_level_from_lrclib(self, monkeypatch):
        chain(monkeypatch)
        lrc = fetch_synced_lyrics("Test Artist", "Test Song", duration_seconds=166)
        assert not has_word_timing(lrc)
        assert lyric_provenance(lrc)[2:] == ("lrclib", "line")

    def test_the_upgrade_pass_takes_lrclib_words(self, monkeypatch):
        chain(monkeypatch, apple=APPLE_LINE)
        lrc = fetch_synced_lyrics("Test Artist", "Test Song", duration_seconds=166,
                                  apple_token="t", word_by_word=True, word_only=True)
        assert has_word_timing(lrc)

    def test_the_upgrade_pass_still_turns_down_line_level(self, monkeypatch):
        chain(monkeypatch, apple=APPLE_LINE, lrclib_rows=(dict(RECORD, hasWordSync=False),))
        assert fetch_synced_lyrics("Test Artist", "Test Song", duration_seconds=166,
                                   apple_token="t", word_by_word=True,
                                   word_only=True) is None


ALIGNED = ("[re:lrc-align 1.3.1 align word from-apple]\n"
           "[00:01.00]<00:01.00>Aligned <00:01.40>words")


class TestAnotherToolsTagIsKept:
    def test_a_full_tag_naming_another_writer_stands(self):
        assert stamp_source(ALIGNED, "lrclib") == ALIGNED
        assert lyric_provenance(stamp_source(ALIGNED, "lrclib"))[:4] == (
            "lrc-align", "1.3.1", "align", "word")

    def test_a_loose_editor_tag_is_replaced(self):
        loose = "[re:www.megalobiz.com/lrc/maker]\n[00:01.00]A line"
        found = lyric_provenance(stamp_source(loose, "lrclib"))
        assert (found.writer, found.source, found.timing) == ("beetdrop", "lrclib", "line")

    def test_a_tag_that_does_not_describe_the_text_is_replaced(self):
        wrong = "[re:lrc-align 1.3.1 align word]\n[00:01.00]No word timing here"
        assert lyric_provenance(stamp_source(wrong, "lrclib")).writer == "beetdrop"

    def test_beetdrops_own_older_tag_is_rewritten(self):
        old = "[re:beetdrop 0.60.0 apple word]\n[00:01.00]<00:01.00>Hi"
        assert lyric_provenance(stamp_source(old, "apple")).version != "0.60.0"

    def test_fetched_through_the_chain(self, monkeypatch):
        record = dict(RECORD, hasWordSync=False, syncedLyrics=ALIGNED)
        chain(monkeypatch, lrclib_rows=(record,))
        lrc = fetch_synced_lyrics("Test Artist", "Test Song", duration_seconds=166,
                                  word_by_word=True)
        assert lyric_provenance(lrc)[:3] == ("lrc-align", "1.3.1", "align")


class TestReRenderingLeavesOtherToolsAlone:
    def test_only_beetdrops_word_level_files(self, tmp_path):
        from beetdrop.backfill import iter_audio_word_level_lyrics

        def track(name, lrc, bak=False):
            audio = tmp_path / ("%s.opus" % name)
            audio.write_bytes(b"x")
            audio.with_suffix(".lrc").write_text(lrc)
            if bak:
                audio.with_suffix(".lrc.bak").write_text("[00:01.00]old")
            return audio

        words = "[00:01.00]<00:01.00>Some <00:01.50>words"
        ours = track("ours", "[re:beetdrop 0.70.0 apple word]\n" + words)
        before_tags = track("before-tags", words)
        track("aligned", ALIGNED)
        track("converted-in-place", words, bak=True)
        track("line-level", "[00:01.00]A line")
        assert sorted(iter_audio_word_level_lyrics(tmp_path)) == sorted([ours, before_tags])
