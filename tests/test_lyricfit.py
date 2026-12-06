"""Downloading the YouTube upload the lyrics are timed to."""

import json
import time

import pytest
from fastapi.testclient import TestClient

import beetdrop.lyricfit as lyricfit
from beetdrop.config import Config
from beetdrop.lyricfit import Length, find_fitting_upload, fits, lyric_lengths
from beetdrop.search import Result


@pytest.fixture(autouse=True)
def fresh_cache():
    lyricfit._cache.clear()
    yield
    lyricfit._cache.clear()


def row(duration, synced=True, artist="Dolly Parton", title="9 to 5", **extra):
    return dict({"trackName": title, "artistName": artist, "duration": duration,
                 "instrumental": False,
                 "syncedLyrics": "[00:01.00]Tumble" if synced else None}, **extra)


def lrclib_answers(monkeypatch, rows):
    asked = []

    def fake_get_json(url, params):
        asked.append(params)
        return rows

    monkeypatch.setattr(lyricfit.lyrics, "_get_json", fake_get_json)
    return asked


class TestWhichLengthsLyricsExistFor:
    def test_lrclib_records_with_synced_lyrics(self, monkeypatch):
        lrclib_answers(monkeypatch, [
            row(166.0), row(166.3),               # the same edit twice
            row(171.0),                           # another edit
            row(200.0, synced=False),             # plain text is timed to nothing
            row(150.0, instrumental=True),
            row(180.0, artist="Someone Else", title="Other Song"),
            row(1.0),                             # junk: "Stan" at 0:01, really
        ])
        found = lyric_lengths("Dolly Parton", "9 to 5")
        assert [(one.seconds, one.source) for one in found] == [
            (166.0, "lrclib"), (171.0, "lrclib")]

    def test_word_synced_records_count(self, monkeypatch):
        lrclib_answers(monkeypatch, [row(166.0, synced=False, hasWordSync=True)])
        assert [one.seconds for one in lyric_lengths("Dolly Parton", "9 to 5")] == [166.0]

    def test_apple_adds_its_lengths_when_a_token_is_set(self, monkeypatch):
        lrclib_answers(monkeypatch, [row(166.0)])
        monkeypatch.setattr(lyricfit.apple, "fetch_developer_token", lambda: "dev")

        def song(seconds, synced=True, name="9 to 5"):
            return {"attributes": {"name": name, "artistName": "Dolly Parton",
                                   "durationInMillis": seconds * 1000,
                                   "hasTimeSyncedLyrics": synced}}

        monkeypatch.setattr(lyricfit.apple, "catalog_songs", lambda *a, **k: [
            song(166), song(172), song(190, synced=False), song(240, name="Jolene")])
        found = lyric_lengths("Dolly Parton", "9 to 5", apple_token="t")
        assert [(one.seconds, one.source) for one in found] == [
            (166.0, "lrclib"), (172.0, "apple")]
        lyricfit._cache.clear()
        assert [one.source for one in lyric_lengths("Dolly Parton", "9 to 5")] == ["lrclib"]

    def test_sources_that_cannot_be_asked_add_nothing(self, monkeypatch):
        def down(*a, **k):
            raise RuntimeError("unreachable")

        monkeypatch.setattr(lyricfit.lyrics, "_get_json", down)
        monkeypatch.setattr(lyricfit.apple, "fetch_developer_token", down)
        assert lyric_lengths("Dolly Parton", "9 to 5", apple_token="t") == []

    def test_asked_once_an_hour(self, monkeypatch):
        asked = lrclib_answers(monkeypatch, [row(166.0)])
        lyric_lengths("Dolly Parton", "9 to 5")
        lyric_lengths("dolly parton", "9 TO 5")
        assert len(asked) == 1


class TestFitting:
    LENGTHS = [Length(166.0, "lrclib"), Length(171.0, "lrclib")]

    def test_within_two_seconds_fits(self):
        assert fits(167.5, self.LENGTHS) is True
        assert fits(173.0, self.LENGTHS) is True
        assert fits(180.0, self.LENGTHS) is False
        assert fits(180.0, []) is None and fits(None, self.LENGTHS) is None

    def upload(self, video_id, seconds, title="9 to 5", artist="Dolly Parton"):
        return Result(video_id=video_id, title=title, raw_title=title,
                      artists=[artist], duration_seconds=seconds)

    def test_the_closest_upload_of_the_same_song(self):
        chosen = self.upload("video-edit", 183)
        offered = [chosen,
                   self.upload("remix", 166, title="9 to 5 (Remix)"),
                   self.upload("other-artist", 166, artist="Somebody"),
                   self.upload("other-song", 166, title="Jolene"),
                   self.upload("near", 168),
                   self.upload("album", 166)]
        asked = []
        found = find_fitting_upload(chosen, [Length(166.0, "lrclib")],
                                    search=lambda q, n: asked.append(q) or offered)
        assert found.video_id == "album"
        assert asked == ["Dolly Parton 9 to 5"]

    def test_none_when_nothing_fits(self):
        chosen = self.upload("video-edit", 183)
        assert find_fitting_upload(chosen, [Length(166.0, "lrclib")],
                                   search=lambda q, n: [self.upload("x", 190)]) is None


class TestTheGrabDownloadsTheUploadThatFits:
    def setup(self, tmp_path, monkeypatch, lengths, offered, lyrics=True):
        import beetdrop.grab as grab_module
        from beetdrop.fulltags import FullTags
        from beetdrop.library import TrackResolution

        music = tmp_path / "music"
        music.mkdir()
        config = Config(music_root=music, scratch_root=tmp_path / "s",
                        config_dir=tmp_path / "c", lyrics_enabled=lyrics)
        downloaded, written = [], []

        def fake_download(video_id, scratch_dir, fmt="opus", **kwargs):
            downloaded.append(video_id)
            scratch_dir.mkdir(parents=True, exist_ok=True)
            path = scratch_dir / ("%s.%s" % (video_id, fmt))
            path.write_bytes(b"x")
            return path

        class FakeMB:
            def fetch_cover(self, **kwargs):
                return None

        chosen = Result(video_id="video-edit", title="9 to 5", raw_title="9 to 5",
                        artists=["Dolly Parton"], duration_seconds=183)
        monkeypatch.setattr(grab_module, "download_audio", fake_download)
        monkeypatch.setattr(grab_module, "verify_audio", lambda p: None)
        monkeypatch.setattr(grab_module, "write_full_tags", lambda *a, **k: None)
        monkeypatch.setattr(grab_module, "get_mb_client", lambda c: FakeMB())
        monkeypatch.setattr(grab_module, "lookup_video", lambda v: chosen)
        monkeypatch.setattr(grab_module, "resolve_track", lambda mb, t, a, d: (
            written.append(d), TrackResolution(
                tags=FullTags(title="9 to 5", artist="Dolly Parton",
                              album_artist="Dolly Parton", album="9 to 5", date="1980",
                              track_number=1, recording_mbid="rec"),
                matched=True))[1])
        monkeypatch.setattr(grab_module.lyricfit, "lyric_lengths", lambda *a, **k: lengths)
        monkeypatch.setattr("beetdrop.search.search_songs", lambda q, n: offered)
        return grab_module, config, downloaded, written

    def album_upload(self, seconds=166):
        return Result(video_id="album-audio", title="9 to 5", raw_title="9 to 5",
                      artists=["Dolly Parton"], duration_seconds=seconds)

    def test_switches_to_the_upload_the_lyrics_fit(self, tmp_path, monkeypatch):
        grab, config, downloaded, written = self.setup(
            tmp_path, monkeypatch, [Length(166.0, "lrclib")], [self.album_upload()])
        outcome = grab.run_grab("video-edit", config)
        assert downloaded == ["album-audio"]
        assert written == [166]                      # matched by the new length too
        assert outcome.result.video_id == "album-audio"
        assert "2:46 upload rather than the 3:03 one" in outcome.note

    def test_keeps_one_that_already_fits(self, tmp_path, monkeypatch):
        grab, config, downloaded, _ = self.setup(
            tmp_path, monkeypatch, [Length(182.0, "lrclib")], [self.album_upload()])
        outcome = grab.run_grab("video-edit", config)
        assert downloaded == ["video-edit"] and outcome.note == ""

    def test_keeps_the_choice_when_no_upload_fits(self, tmp_path, monkeypatch):
        grab, config, downloaded, _ = self.setup(
            tmp_path, monkeypatch, [Length(166.0, "lrclib")], [self.album_upload(195)])
        grab.run_grab("video-edit", config)
        assert downloaded == ["video-edit"]

    def test_nothing_is_judged_with_lyrics_off(self, tmp_path, monkeypatch):
        grab, config, downloaded, _ = self.setup(
            tmp_path, monkeypatch, [Length(166.0, "lrclib")], [self.album_upload()],
            lyrics=False)
        grab.run_grab("video-edit", config)
        assert downloaded == ["video-edit"]


class TestTheLengthsEndpoint:
    def test_lengths_for_a_song(self, tmp_path, monkeypatch):
        from beetdrop.app import create_app
        monkeypatch.setattr(lyricfit, "lyric_lengths", lambda *a, **k: [
            Length(166.04, "lrclib"), Length(172.0, "apple")])
        music = tmp_path / "music"
        music.mkdir()
        config = Config(music_root=music, scratch_root=tmp_path / "s",
                        config_dir=tmp_path / "c")
        with TestClient(create_app(config)) as client:
            body = client.get("/api/lyrics/lengths",
                              params={"artist": "Dolly Parton", "title": "9 to 5"}).json()
            assert body == {"lengths": [{"seconds": 166.0, "source": "lrclib"},
                                        {"seconds": 172.0, "source": "apple"}]}
            assert client.get("/api/lyrics/lengths",
                              params={"artist": "", "title": "x"}).json() == {"lengths": []}
