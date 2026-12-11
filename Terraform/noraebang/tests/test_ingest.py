import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambdas"))

from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK  # noqa: E402

import ingest  # noqa: E402

# One MPEG-1 Layer III frame: 128 kbps, 44.1 kHz -> 417 bytes, 1152 samples (~26 ms).
FRAME = b"\xff\xfb\x90\x00" + b"\x00" * 413
FRAMES_FOR_10S = 383  # 383 * 1152 / 44100 ~= 10.0 s
PNG_1PX = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"
    b"\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00"
    b"\x00IEND\xaeB`\x82"
)


def make_mp3(tags=None):
    """Write a ~10 s silent MP3 to a temp file, optionally with ID3 frames. Returns the path."""
    fd, path = tempfile.mkstemp(suffix=".mp3")
    with os.fdopen(fd, "wb") as f:
        f.write(FRAME * FRAMES_FOR_10S)
    if tags:
        id3 = ID3()
        for frame in tags:
            id3.add(frame)
        id3.save(path)
    return path


class ParseKeyTests(unittest.TestCase):
    def test_valid_music_key(self):
        self.assertEqual(ingest.parse_key("users/nicole/music/Artist/Album/01 Song.mp3"), "nicole")

    def test_uppercase_extension(self):
        self.assertEqual(ingest.parse_key("users/nicole/music/SONG.MP3"), "nicole")

    def test_rejects_non_music_and_bad_paths(self):
        for key in [
            "users/nicole/art/abc.jpg",
            "users/nicole/music/notes.txt",
            "users/Nicole/music/song.mp3",  # slugs are lowercase
            "music/song.mp3",
            "users/nicole/song.mp3",
            "other/nicole/music/song.mp3",
        ]:
            with self.subTest(key=key):
                self.assertIsNone(ingest.parse_key(key))

    def test_track_id_is_stable_and_key_specific(self):
        a = ingest.track_id("users/nicole/music/a.mp3")
        self.assertEqual(a, ingest.track_id("users/nicole/music/a.mp3"))
        self.assertNotEqual(a, ingest.track_id("users/nicole/music/b.mp3"))
        self.assertNotEqual(a, ingest.track_id("users/other/music/a.mp3"))


class ReadTagsTests(unittest.TestCase):
    def tearDown(self):
        if getattr(self, "path", None):
            os.remove(self.path)

    def test_full_tags_and_cover(self):
        self.path = make_mp3([
            TIT2(encoding=3, text="Best Part"),
            TPE1(encoding=3, text="Some Artist"),
            TPE2(encoding=3, text="Album Artist"),
            TALB(encoding=3, text="Some Album"),
            TCON(encoding=3, text="R&B"),
            TDRC(encoding=3, text="2017-08-25"),
            TRCK(encoding=3, text="3/12"),
            TPOS(encoding=3, text="1/2"),
            APIC(encoding=3, mime="image/png", type=3, desc="cover", data=PNG_1PX),
        ])
        meta = ingest.read_tags(self.path, "users/nicole/music/x.mp3")
        self.assertEqual(meta["title"], "Best Part")
        self.assertEqual(meta["artist"], "Some Artist")
        self.assertEqual(meta["albumArtist"], "Album Artist")
        self.assertEqual(meta["album"], "Some Album")
        self.assertEqual(meta["genre"], "R&B")
        self.assertEqual(meta["year"], 2017)
        self.assertEqual(meta["trackNo"], 3)
        self.assertEqual(meta["discNo"], 1)
        self.assertTrue(9 <= meta["durationSec"] <= 11, meta["durationSec"])
        self.assertEqual(meta["art"], (PNG_1PX, "image/png"))

    def test_numeric_id3v1_genre_is_resolved(self):
        self.path = make_mp3([TCON(encoding=3, text="(13)")])
        self.assertEqual(ingest.read_tags(self.path, "users/n/music/x.mp3")["genre"], "Pop")

    def test_untagged_file_falls_back_to_filename(self):
        self.path = make_mp3()
        meta = ingest.read_tags(self.path, "users/nicole/music/Folder/My Song.mp3")
        self.assertEqual(meta["title"], "My Song")
        self.assertEqual(meta["artist"], ingest.UNKNOWN_ARTIST)
        self.assertEqual(meta["album"], ingest.UNKNOWN_ALBUM)
        self.assertEqual(meta["genre"], ingest.UNKNOWN_GENRE)
        self.assertIsNone(meta["art"])
        self.assertTrue(9 <= meta["durationSec"] <= 11)

    def test_corrupt_file_still_indexes_by_filename(self):
        fd, self.path = tempfile.mkstemp(suffix=".mp3")
        with os.fdopen(fd, "wb") as f:
            f.write(b"this is not audio")
        meta = ingest.read_tags(self.path, "users/nicole/music/broken.mp3")
        self.assertEqual(meta["title"], "broken")
        self.assertEqual(meta["durationSec"], 0)


class BuildItemTests(unittest.TestCase):
    def meta(self, **overrides):
        base = {
            "title": "Song", "artist": "Artist", "albumArtist": None, "album": "Album",
            "genre": "Indie Pop", "year": None, "trackNo": 2, "discNo": None,
            "durationSec": 200, "art": None,
        }
        base.update(overrides)
        return base

    def test_item_keys_and_genre_index(self):
        item = ingest.build_item("nicole", "users/nicole/music/s.mp3", 123, self.meta(), None)
        self.assertEqual(item["GSI1PK"], "USER#nicole#GENRE#indie pop")
        self.assertEqual(item["GSI1SK"], "artist#album#01#002#song")
        self.assertEqual(item["s3Key"], "users/nicole/music/s.mp3")
        self.assertNotIn("year", item)  # None values are dropped (DynamoDB-friendly)
        self.assertNotIn("artKey", item)

    def test_art_key_shared_per_album_and_scoped_to_user(self):
        m1 = self.meta(title="A", art=(b"x", "image/jpeg"))
        m2 = self.meta(title="B", art=(b"y", "image/jpeg"))
        k1, k2 = "users/nicole/music/a.mp3", "users/nicole/music/b.mp3"
        self.assertEqual(ingest.art_key("nicole", k1, m1), ingest.art_key("nicole", k2, m2))
        self.assertTrue(ingest.art_key("nicole", k1, m1).startswith("users/nicole/art/"))
        self.assertTrue(ingest.art_key("nicole", k1, m1).endswith(".jpg"))
        self.assertNotEqual(ingest.art_key("nicole", k1, m1), ingest.art_key("other", k1, m1))

    def test_untagged_album_songs_keep_their_own_cover(self):
        m = self.meta(album=ingest.UNKNOWN_ALBUM, art=(b"x", "image/jpeg"))
        self.assertNotEqual(
            ingest.art_key("nicole", "users/nicole/music/a.mp3", m),
            ingest.art_key("nicole", "users/nicole/music/b.mp3", m),
        )


if __name__ == "__main__":
    unittest.main()


class WriteTagsTests(unittest.TestCase):
    def tearDown(self):
        os.remove(self.path)

    def test_edits_fields_and_keeps_everything_else(self):
        self.path = make_mp3([
            TIT2(encoding=3, text=["Old Title"]),
            TPE1(encoding=3, text=["Old Artist"]),
            TPE2(encoding=3, text=["Band"]),
            TALB(encoding=3, text=["Album"]),
            TRCK(encoding=3, text=["3/12"]),
            TDRC(encoding=3, text=["2001"]),
            APIC(encoding=3, mime="image/png", type=3, desc="", data=PNG_1PX),
        ])
        ingest.write_tags(self.path, {
            "title": "New Title", "trackNo": 5, "year": 2020, "albumArtist": None, "genre": "Jazz",
        })
        meta = ingest.read_tags(self.path, "users/me/music/x.mp3")
        self.assertEqual(meta["title"], "New Title")
        self.assertEqual(meta["artist"], "Old Artist")  # untouched
        self.assertIsNone(meta["albumArtist"])  # cleared
        self.assertEqual(meta["album"], "Album")
        self.assertEqual((meta["trackNo"], meta["year"], meta["genre"]), (5, 2020, "Jazz"))
        self.assertEqual(meta["art"], (PNG_1PX, "image/png"))  # cover art kept
        self.assertEqual(meta["durationSec"], 10)  # audio kept
        self.assertEqual(str(ID3(self.path)["TRCK"]), "5/12")  # keeps "of 12"

    def test_file_without_tags_gets_them(self):
        self.path = make_mp3()
        ingest.write_tags(self.path, {"title": "Named", "album": "Somewhere"})
        meta = ingest.read_tags(self.path, "users/me/music/x.mp3")
        self.assertEqual((meta["title"], meta["album"]), ("Named", "Somewhere"))

    def test_keeps_id3v23(self):
        self.path = make_mp3()
        id3 = ID3()
        id3.add(TIT2(encoding=3, text=["Song"]))
        id3.save(self.path, v2_version=3)
        ingest.write_tags(self.path, {"year": 1999})
        tags = ID3(self.path)
        self.assertEqual(tags.version[:2], (2, 3))
        self.assertEqual(ingest.read_tags(self.path, "users/me/music/x.mp3")["year"], 1999)


class WritePictureTests(unittest.TestCase):
    def test_replaces_the_cover(self):
        path = make_mp3([
            TIT2(encoding=3, text=["Song"]),
            APIC(encoding=3, mime="image/png", type=3, desc="", data=PNG_1PX),
            APIC(encoding=3, mime="image/png", type=4, desc="back", data=PNG_1PX),
        ])
        try:
            ingest.write_tags(path, {}, picture=(b"new-jpeg", "image/jpeg"))
            meta = ingest.read_tags(path, "users/me/music/x.mp3")
            self.assertEqual(meta["art"], (b"new-jpeg", "image/jpeg"))
            self.assertEqual(len(ID3(path).getall("APIC")), 1)
            self.assertEqual(meta["title"], "Song")
        finally:
            os.remove(path)


class SaveItemTests(unittest.TestCase):
    def test_removes_optional_fields_the_file_no_longer_has(self):
        table = mock.Mock()
        table.update_item.return_value = {"Attributes": {"id": "t", "title": "T"}}
        item = {"id": "t", "title": "T", "year": 2000}
        self.assertEqual(ingest.save_item(table, "me", item), {"id": "t", "title": "T"})
        kwargs = table.update_item.call_args.kwargs
        expression = kwargs["UpdateExpression"]
        self.assertIn("#year = :year", expression)
        self.assertIn("REMOVE", expression)
        removed = expression.split("REMOVE", 1)[1]
        for name in ("#albumArtist", "#trackNo", "#discNo", "#artKey"):
            self.assertIn(name, removed)
        self.assertNotIn("#year", removed)
        self.assertEqual(kwargs["Key"], {"PK": "USER#me", "SK": "TRACK#t"})
