import io
import json
import re
import os
import sys
import tempfile
import unittest
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambdas"))
sys.path.insert(0, os.path.dirname(__file__))  # for test_ingest.make_mp3
ALLOWED = json.dumps({"Me@Example.com": "me", "other@example.com": "other"})

import api  # noqa: E402

MY_ID = "a" * 20
OTHER_ID = "b" * 20


class FakeTable:
    """Minimal stand-in for a boto3 DynamoDB Table with two users' tracks."""

    def __init__(self, page_size=1):
        self.page_size = page_size
        self.items = [
            {"PK": "USER#me", "SK": f"TRACK#{MY_ID}", "id": MY_ID, "title": "Mine",
             "durationSec": Decimal(200), "s3Key": "users/me/music/mine.mp3",
             "artKey": "users/me/art/cover.jpg", "GSI1PK": "x"},
            {"PK": "USER#me", "SK": "TRACK#" + "c" * 20, "id": "c" * 20, "title": "Mine 2",
             "s3Key": "users/me/music/mine2.mp3", "artKey": "users/me/art/cover.jpg"},
            {"PK": "USER#me", "SK": "PLAYLIST#p1", "name": "not a track"},
            {"PK": "USER#other", "SK": f"TRACK#{OTHER_ID}", "id": OTHER_ID, "title": "Theirs",
             "s3Key": "users/other/music/theirs.mp3"},
        ]

    def query(self, KeyConditionExpression, ExpressionAttributeValues, ExclusiveStartKey=None):
        pk, prefix = ExpressionAttributeValues[":pk"], ExpressionAttributeValues[":sk"]
        matches = [i for i in self.items if i["PK"] == pk and i["SK"].startswith(prefix)]
        start = ExclusiveStartKey["i"] if ExclusiveStartKey else 0
        page = {"Items": matches[start:start + self.page_size]}
        if start + self.page_size < len(matches):
            page["LastEvaluatedKey"] = {"i": start + self.page_size}
        return page

    def get_item(self, Key):
        for i in self.items:
            if i["PK"] == Key["PK"] and i["SK"] == Key["SK"]:
                return {"Item": dict(i)}
        return {}

    def put_item(self, Item):
        self.delete_item({"PK": Item["PK"], "SK": Item["SK"]})
        self.items.append(dict(Item))

    def delete_item(self, Key):
        self.items = [i for i in self.items if (i["PK"], i["SK"]) != (Key["PK"], Key["SK"])]


class FakeS3:
    def __init__(self):
        self.calls = []
        self.deleted = []
        self.ops = []

    def generate_presigned_url(self, op, Params, ExpiresIn):
        self.calls.append(Params["Key"])
        self.ops.append((op, Params))
        return f"https://signed.example/{Params['Key']}?ttl={ExpiresIn}"

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)


def event(route, email="me@example.com", path=None, body=None):
    ev = {
        "routeKey": route,
        "pathParameters": path,
        "requestContext": {"authorizer": {"jwt": {"claims": {"email": email, "name": "Me"}}}},
    }
    if body is not None:
        ev["body"] = body if isinstance(body, str) else json.dumps(body)
    return ev


class ApiTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ALLOWED_USERS": ALLOWED})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.s3 = FakeS3()
        self.api = api.Api(FakeTable(), self.s3, "bucket")

    def call(self, *args, **kwargs):
        res = api.handle(event(*args, **kwargs), self.api)
        return res["statusCode"], json.loads(res["body"])

    def test_unknown_email_is_forbidden(self):
        status, _ = self.call("GET /tracks", email="stranger@example.com")
        self.assertEqual(status, 403)

    def test_missing_claims_are_forbidden(self):
        res = api.handle({"routeKey": "GET /tracks"}, self.api)
        self.assertEqual(res["statusCode"], 403)

    def test_me_uses_email_case_insensitively(self):
        status, body = self.call("GET /me", email="ME@example.COM")
        self.assertEqual((status, body["slug"]), (200, "me"))

    def test_tracks_only_returns_own_tracks_across_pages(self):
        status, body = self.call("GET /tracks")
        self.assertEqual(status, 200)
        self.assertEqual({t["title"] for t in body["tracks"]}, {"Mine", "Mine 2"})

    def test_tracks_hide_internal_keys_and_convert_decimals(self):
        _, body = self.call("GET /tracks")
        mine = next(t for t in body["tracks"] if t["id"] == MY_ID)
        self.assertEqual(mine["durationSec"], 200)
        for hidden in ("PK", "SK", "s3Key", "artKey", "GSI1PK"):
            self.assertNotIn(hidden, mine)

    def test_album_art_is_presigned_once_per_cover(self):
        _, body = self.call("GET /tracks")
        self.assertTrue(all(t["artUrl"].startswith("https://signed.example/users/me/art/") for t in body["tracks"]))
        self.assertEqual(self.s3.calls.count("users/me/art/cover.jpg"), 1)

    def test_stream_returns_presigned_url_for_own_track(self):
        status, body = self.call("GET /tracks/{id}/stream", path={"id": MY_ID})
        self.assertEqual(status, 200)
        self.assertIn("users/me/music/mine.mp3", body["url"])

    def test_cannot_stream_someone_elses_track(self):
        status, _ = self.call("GET /tracks/{id}/stream", path={"id": OTHER_ID})
        self.assertEqual(status, 404)
        self.assertEqual(self.s3.calls, [])

    def test_stream_rejects_malformed_ids(self):
        for bad in ["", "../x", "A" * 20, "a" * 19]:
            with self.subTest(bad=bad):
                status, _ = self.call("GET /tracks/{id}/stream", path={"id": bad})
                self.assertEqual(status, 404)

    def test_unknown_route_is_404(self):
        status, _ = self.call("DELETE /everything")
        self.assertEqual(status, 404)

    def test_unexpected_errors_return_500_without_details(self):
        class Boom(FakeTable):
            def query(self, **kwargs):
                raise RuntimeError("secret internals")

        res = api.handle(event("GET /tracks"), api.Api(Boom(), self.s3, "bucket"))
        self.assertEqual(res["statusCode"], 500)
        self.assertNotIn("secret", res["body"])


class PlaylistTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ALLOWED_USERS": ALLOWED})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.s3 = FakeS3()
        self.table = FakeTable(page_size=50)
        self.table.items = [i for i in self.table.items if not i["SK"].startswith("PLAYLIST#")]
        self.api = api.Api(self.table, self.s3, "bucket")

    def call(self, route, body=None, path=None, email="me@example.com"):
        res = api.handle(event(route, email=email, path=path, body=body), self.api)
        return res["statusCode"], json.loads(res["body"])

    def create(self, **body):
        status, playlist = self.call("POST /playlists", {"name": "Road trip", **body})
        self.assertEqual(status, 201)
        return playlist

    def test_create_then_list_and_get(self):
        p = self.create(description=" long drives ", trackIds=[MY_ID, MY_ID, "c" * 20])
        self.assertRegex(p["id"], r"^[0-9a-f]{20}$")
        self.assertEqual(p["description"], "long drives")
        self.assertEqual(p["trackIds"], [MY_ID, "c" * 20])  # duplicates dropped, order kept
        self.assertFalse(p["pinned"])

        _, listing = self.call("GET /playlists")
        self.assertEqual([x["id"] for x in listing["playlists"]], [p["id"]])
        status, got = self.call("GET /playlists/{id}", path={"id": p["id"]})
        self.assertEqual((status, got["name"]), (200, "Road trip"))

    def test_create_validation(self):
        for body in [{}, {"name": "   "}, {"name": "x" * 101}, {"name": "ok", "trackIds": ["nope"]},
                     {"name": "ok", "trackIds": "abc"}, {"name": "ok", "pinned": "yes"}]:
            with self.subTest(body=body):
                status, _ = self.call("POST /playlists", body)
                self.assertEqual(status, 400)

    def test_invalid_json_is_400(self):
        status, _ = self.call("POST /playlists", "{not json")
        self.assertEqual(status, 400)

    def test_base64_body_is_accepted(self):
        import base64
        ev = event("POST /playlists", body=base64.b64encode(b'{"name": "B64"}').decode())
        ev["isBase64Encoded"] = True
        res = api.handle(ev, self.api)
        self.assertEqual(res["statusCode"], 201)

    def test_patch_fields_and_pinning(self):
        p = self.create()
        status, p2 = self.call("PATCH /playlists/{id}", {"name": "Renamed", "pinned": True, "trackIds": [MY_ID]},
                               path={"id": p["id"]})
        self.assertEqual(status, 200)
        self.assertEqual((p2["name"], p2["pinned"], p2["trackIds"]), ("Renamed", True, [MY_ID]))
        self.assertIn("pinnedAt", p2)
        _, p3 = self.call("PATCH /playlists/{id}", {"pinned": False}, path={"id": p["id"]})
        self.assertFalse(p3["pinned"])
        self.assertNotIn("pinnedAt", p3)

    def test_other_users_cannot_touch_my_playlist(self):
        p = self.create()
        for route, body in [("GET /playlists/{id}", None), ("PATCH /playlists/{id}", {"name": "x"}),
                            ("DELETE /playlists/{id}", None), ("POST /playlists/{id}/cover", {"contentType": "image/jpeg"})]:
            with self.subTest(route=route):
                status, _ = self.call(route, body, path={"id": p["id"]}, email="other@example.com")
                self.assertEqual(status, 404)
        _, theirs = self.call("GET /playlists", email="other@example.com")
        self.assertEqual(theirs["playlists"], [])

    def test_cover_upload_flow(self):
        p = self.create()
        status, up = self.call("POST /playlists/{id}/cover", {"contentType": "image/jpeg"}, path={"id": p["id"]})
        self.assertEqual(status, 200)
        self.assertRegex(up["key"], rf"^users/me/covers/{p['id']}-[0-9a-f]{{8}}\.jpg$")
        op, params = self.s3.ops[-1]
        self.assertEqual((op, params["ContentType"]), ("put_object", "image/jpeg"))

        status, p2 = self.call("PATCH /playlists/{id}", {"coverKey": up["key"]}, path={"id": p["id"]})
        self.assertEqual(status, 200)
        self.assertIn(up["key"], p2["coverUrl"])

        # Replacing the cover deletes the old file.
        _, up2 = self.call("POST /playlists/{id}/cover", {"contentType": "image/png"}, path={"id": p["id"]})
        self.call("PATCH /playlists/{id}", {"coverKey": up2["key"]}, path={"id": p["id"]})
        self.assertIn(up["key"], self.s3.deleted)

    def test_cover_rejects_bad_types_and_foreign_keys(self):
        p = self.create()
        status, _ = self.call("POST /playlists/{id}/cover", {"contentType": "text/html"}, path={"id": p["id"]})
        self.assertEqual(status, 400)
        for key in ["users/other/covers/x.jpg", f"users/me/covers/{'f' * 20}-deadbeef.jpg",
                    f"users/me/music/{p['id']}-deadbeef.jpg", f"users/me/covers/{p['id']}-deadbeef.jpg/../x"]:
            with self.subTest(key=key):
                status, _ = self.call("PATCH /playlists/{id}", {"coverKey": key}, path={"id": p["id"]})
                self.assertEqual(status, 400)

    def test_delete_removes_playlist_and_cover(self):
        p = self.create()
        _, up = self.call("POST /playlists/{id}/cover", {"contentType": "image/jpeg"}, path={"id": p["id"]})
        self.call("PATCH /playlists/{id}", {"coverKey": up["key"]}, path={"id": p["id"]})
        status, _ = self.call("DELETE /playlists/{id}", path={"id": p["id"]})
        self.assertEqual(status, 200)
        self.assertIn(up["key"], self.s3.deleted)
        status, _ = self.call("GET /playlists/{id}", path={"id": p["id"]})
        self.assertEqual(status, 404)


class UploadTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ALLOWED_USERS": ALLOWED})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.s3 = FakeS3()
        self.api = api.Api(FakeTable(), self.s3, "bucket")

    def call(self, body, email="me@example.com"):
        res = api.handle(event("POST /uploads", email=email, body=body), self.api)
        return res["statusCode"], json.loads(res["body"])

    def test_presigns_into_callers_music_folder(self):
        status, body = self.call({"files": [{"name": "01 Misty.mp3", "size": 1000}]})
        self.assertEqual(status, 200)
        up = body["uploads"][0]
        op, params = self.s3.ops[-1]
        self.assertEqual(op, "put_object")
        self.assertEqual(params["Key"], "users/me/music/01 Misty.mp3")
        self.assertEqual(params["ContentType"], "audio/mpeg")
        self.assertEqual(up["headers"], {"content-type": "audio/mpeg"})

    def test_track_id_matches_ingest_lambda(self):
        import ingest
        _, body = self.call({"files": [{"name": "Song.mp3", "size": 1}]})
        self.assertEqual(body["uploads"][0]["trackId"], ingest.track_id("users/me/music/Song.mp3"))

    def test_other_user_gets_their_own_folder(self):
        self.call({"files": [{"name": "a.mp3", "size": 1}]}, email="other@example.com")
        self.assertEqual(self.s3.ops[-1][1]["Key"], "users/other/music/a.mp3")

    def test_file_names_are_sanitized(self):
        cases = {
            "../../evil/../x.mp3": "x.mp3",
            "C:\\Music\\Album\\Track.MP3": "Track.mp3",
            "bad\x00name\x1f.mp3": "badname.mp3",
            "노래방 테스트.mp3": "노래방 테스트.mp3",
            ("x" * 300) + ".mp3": ("x" * 196) + ".mp3",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw[:40]):
                status, body = self.call({"files": [{"name": raw, "size": 1}]})
                self.assertEqual(status, 200)
                self.assertEqual(body["uploads"][0]["filename"], expected)

    def test_rejects_bad_requests(self):
        bad = [
            {},
            {"files": []},
            {"files": "x"},
            {"files": [{"name": "song.wav", "size": 1}]},
            {"files": [{"name": ".mp3", "size": 1}]},
            {"files": [{"name": "song.mp3", "size": 0}]},
            {"files": [{"name": "song.mp3", "size": api.MAX_UPLOAD_BYTES + 1}]},
            {"files": [{"name": "song.mp3"}]},
            {"files": [{"name": f"{i}.mp3", "size": 1} for i in range(api.MAX_UPLOAD_FILES + 1)]},
        ]
        for body in bad:
            with self.subTest(body=str(body)[:60]):
                status, _ = self.call(body)
                self.assertEqual(status, 400)
        self.assertEqual(self.s3.ops, [])


class AlbumPinTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ALLOWED_USERS": ALLOWED})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = api.Api(FakeTable(page_size=50), FakeS3(), "bucket")

    def call(self, route, path=None, email="me@example.com"):
        res = api.handle(event(route, email=email, path=path), self.api)
        return res["statusCode"], json.loads(res["body"])

    def test_pin_list_unpin(self):
        aid = "0123456789abcdef"
        status, pin = self.call("PUT /albums/{id}/pin", {"id": aid})
        self.assertEqual(status, 200)
        _, listing = self.call("GET /albums/pins")
        self.assertEqual([p["id"] for p in listing["albums"]], [aid])
        self.call("DELETE /albums/{id}/pin", {"id": aid})
        _, listing = self.call("GET /albums/pins")
        self.assertEqual(listing["albums"], [])

    def test_pinning_twice_keeps_original_time(self):
        aid = "fedcba9876543210"
        _, first = self.call("PUT /albums/{id}/pin", {"id": aid})
        _, second = self.call("PUT /albums/{id}/pin", {"id": aid})
        self.assertEqual(first["pinnedAt"], second["pinnedAt"])

    def test_pins_are_per_user(self):
        self.call("PUT /albums/{id}/pin", {"id": "0123456789abcdef"})
        _, theirs = self.call("GET /albums/pins", email="other@example.com")
        self.assertEqual(theirs["albums"], [])

    def test_bad_album_ids_are_404(self):
        for bad in ["", "xyz", "0123456789ABCDEF", "a" * 20, "../../x"]:
            with self.subTest(bad=bad):
                status, _ = self.call("PUT /albums/{id}/pin", {"id": bad})
                self.assertEqual(status, 404)


class StartupTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ALLOWED_USERS": ALLOWED})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = api.Api(FakeTable(page_size=50), FakeS3(), "bucket")

    def call(self, route, body=None, path=None, email="me@example.com"):
        res = api.handle(event(route, email=email, body=body, path=path), self.api)
        return res["statusCode"], json.loads(res["body"])

    def test_returns_each_list_as_its_own_route_does(self):
        self.call("PUT /albums/{id}/pin", path={"id": "0123456789abcdef"})
        self.call("POST /recent", {"trackId": MY_ID})
        self.call("PUT /shuffle", {"source": "album:" + "a" * 16, "on": True})
        status, body = self.call("GET /startup")
        self.assertEqual(status, 200)
        for part, route in [("tracks", "GET /tracks"), ("playlists", "GET /playlists"),
                            ("albumPins", "GET /albums/pins"), ("recent", "GET /recent"),
                            ("shuffle", "GET /shuffle")]:
            with self.subTest(part=part):
                _, alone = self.call(route)
                if part == "tracks":  # cover links are signed afresh each time
                    for t in [*alone["tracks"], *body["tracks"]["tracks"]]:
                        t.pop("artUrl", None)
                self.assertEqual(body[part], alone)
        self.assertEqual(len(body["tracks"]["tracks"]), 2)
        self.assertEqual(body["recent"]["trackIds"], [MY_ID])

    def test_only_the_callers_own_lists(self):
        self.call("PUT /albums/{id}/pin", path={"id": "0123456789abcdef"})
        _, body = self.call("GET /startup", email="other@example.com")
        self.assertEqual([t["id"] for t in body["tracks"]["tracks"]], [OTHER_ID])
        self.assertEqual(body["albumPins"]["albums"], [])
        self.assertEqual(self.call("GET /startup", email="stranger@example.com")[0], 403)


class RecentTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ALLOWED_USERS": ALLOWED})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = api.Api(FakeTable(page_size=50), FakeS3(), "bucket")

    def call(self, route, body=None, email="me@example.com"):
        res = api.handle(event(route, email=email, body=body), self.api)
        return res["statusCode"], json.loads(res["body"])

    def test_empty_then_newest_first_without_repeats(self):
        _, empty = self.call("GET /recent")
        self.assertEqual(empty["trackIds"], [])
        a, b = "a" * 20, "b" * 20
        self.call("POST /recent", {"trackId": a})
        self.call("POST /recent", {"trackId": b})
        status, res = self.call("POST /recent", {"trackId": a})
        self.assertEqual(status, 200)
        self.assertEqual(res["trackIds"], [a, b])
        _, listing = self.call("GET /recent")
        self.assertEqual(listing["trackIds"], [a, b])

    def test_capped(self):
        for i in range(api.MAX_RECENT + 5):
            self.call("POST /recent", {"trackId": f"{i:020x}"})
        _, listing = self.call("GET /recent")
        self.assertEqual(len(listing["trackIds"]), api.MAX_RECENT)
        self.assertEqual(listing["trackIds"][0], f"{api.MAX_RECENT + 4:020x}")

    def test_per_user(self):
        self.call("POST /recent", {"trackId": "a" * 20})
        _, theirs = self.call("GET /recent", email="other@example.com")
        self.assertEqual(theirs["trackIds"], [])

    def test_bad_ids_rejected(self):
        for bad in [None, "", "xyz", "A" * 20, "a" * 21, 123]:
            with self.subTest(bad=bad):
                status, _ = self.call("POST /recent", {"trackId": bad})
                self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()


class EditTable(FakeTable):
    """FakeTable plus the update_item shape ingest.save_item uses (SET ... REMOVE ...)."""

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames,
                    ExpressionAttributeValues, ReturnValues=None):
        found = self.get_item(Key).get("Item")
        item = found or dict(Key)
        set_part, _, remove_part = UpdateExpression.partition(" REMOVE ")
        for clause in re.split(r", (?=#)", set_part[len("SET "):]):
            name, value = clause.split(" = ", 1)
            attr = ExpressionAttributeNames[name]
            if value.startswith("if_not_exists"):
                item.setdefault(attr, ExpressionAttributeValues[":now"])
            else:
                item[attr] = ExpressionAttributeValues[value]
        for name in filter(None, remove_part.split(", ")):
            item.pop(ExpressionAttributeNames[name], None)
        self.put_item(item)
        return {"Attributes": dict(item)}


class EditS3(FakeS3):
    """Holds real MP3 bytes so tags can actually be rewritten."""

    def __init__(self, files):
        super().__init__()
        self.files = dict(files)

    def download_file(self, Bucket, Key, Filename):
        with open(Filename, "wb") as f:
            f.write(self.files[Key])

    def upload_file(self, Filename, Bucket, Key, ExtraArgs=None):
        with open(Filename, "rb") as f:
            self.files[Key] = f.read()
        self.ops.append(("upload", {"Key": Key, **(ExtraArgs or {})}))

    def head_object(self, Bucket, Key):
        if Key not in self.files:
            raise KeyError(Key)

    def get_object(self, Bucket, Key):
        data = self.files[Key]  # KeyError ~ NoSuchKey
        return {"Body": io.BytesIO(data), "ContentLength": len(data)}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.files[Key] = Body


class TrackEditTests(unittest.TestCase):
    def setUp(self):
        from mutagen.id3 import TALB, TDRC, TIT2, TPE1
        from test_ingest import make_mp3

        patcher = mock.patch.dict(os.environ, {"ALLOWED_USERS": ALLOWED})
        patcher.start()
        self.addCleanup(patcher.stop)
        path = make_mp3([
            TIT2(encoding=3, text=["Mine"]), TPE1(encoding=3, text=["Artist"]),
            TALB(encoding=3, text=["Album"]), TDRC(encoding=3, text=["2001"]),
        ])
        with open(path, "rb") as f:
            data = f.read()
        os.remove(path)
        # Real IDs: the sha1 of the file's S3 key, as the ingest Lambda assigns them.
        self.mine, self.theirs = "users/me/music/mine.mp3", "users/other/music/theirs.mp3"
        self.my_id, self.their_id = api.track_id(self.mine), api.track_id(self.theirs)
        self.table = EditTable(page_size=50)
        self.table.items = [
            {"PK": "USER#me", "SK": f"TRACK#{self.my_id}", "id": self.my_id, "title": "Mine",
             "s3Key": self.mine, "year": 2001, "addedAt": "2026-01-01T00:00:00+00:00"},
            {"PK": "USER#other", "SK": f"TRACK#{self.their_id}", "id": self.their_id,
             "title": "Mine", "s3Key": self.theirs},
        ]
        self.s3 = EditS3({self.mine: data, self.theirs: data})
        self.api = api.Api(self.table, self.s3, "bucket")

    def call(self, track, body, email="me@example.com"):
        res = api.handle(event("PATCH /tracks/{id}", email=email, path={"id": track}, body=body), self.api)
        return res["statusCode"], json.loads(res["body"])

    def file_tags(self, key="users/me/music/mine.mp3"):
        import ingest

        fd, path = tempfile.mkstemp(suffix=".mp3")
        with os.fdopen(fd, "wb") as f:
            f.write(self.s3.files[key])
        try:
            return ingest.read_tags(path, key)
        finally:
            os.remove(path)

    def test_rewrites_the_file_and_returns_the_updated_track(self):
        status, body = self.call(self.my_id, {"title": "Renamed", "album": "New Album", "trackNo": 4})
        self.assertEqual(status, 200)
        track = body["track"]
        self.assertEqual(track["id"], self.my_id)  # same song, playlists unaffected
        self.assertEqual(track["addedAt"], "2026-01-01T00:00:00+00:00")  # kept
        self.assertEqual((track["title"], track["album"], track["trackNo"]), ("Renamed", "New Album", 4))
        self.assertEqual(track["artist"], "Artist")
        tags = self.file_tags()
        self.assertEqual((tags["title"], tags["album"], tags["trackNo"]), ("Renamed", "New Album", 4))
        self.assertIn(("upload", {"Key": "users/me/music/mine.mp3", "ContentType": "audio/mpeg"}), self.s3.ops)
        saved = self.table.get_item({"PK": "USER#me", "SK": f"TRACK#{self.my_id}"})["Item"]
        self.assertEqual(len(self.table.items), 2)  # updated in place, not duplicated
        self.assertEqual(saved["title"], "Renamed")
        self.assertTrue(saved["GSI1SK"].startswith("artist#new album#"))

    def test_clearing_a_field_removes_it(self):
        status, body = self.call(self.my_id, {"year": None})
        self.assertEqual(status, 200)
        self.assertNotIn("year", body["track"])
        self.assertIsNone(self.file_tags()["year"])

    def test_bad_input_is_rejected(self):
        for bad in [{}, {"title": ""}, {"title": 5}, {"year": "1999"}, {"year": 0},
                    {"trackNo": True}, {"artist": "x" * 201}]:
            with self.subTest(body=bad):
                status, _ = self.call(self.my_id, bad)
                self.assertEqual(status, 400)

    def stage(self, data=b"cover-jpeg", slug="me"):
        key = f"staging/{slug}/{'e' * 32}.jpg"
        self.s3.files[key] = data
        return key

    def test_art_upload_gives_a_staging_url(self):
        res = api.handle(event("POST /albums/art", body={"contentType": "image/jpeg"}), self.api)
        body = json.loads(res["body"])
        self.assertEqual(res["statusCode"], 200)
        self.assertRegex(body["key"], r"^staging/me/[0-9a-f]{32}\.jpg$")
        bad = api.handle(event("POST /albums/art", body={"contentType": "text/html"}), self.api)
        self.assertEqual(bad["statusCode"], 400)

    def test_new_cover_is_written_into_the_file_and_replaces_the_album_art(self):
        status, body = self.call(self.my_id, {"art": self.stage()})
        self.assertEqual(status, 200)
        self.assertEqual(self.file_tags()["art"], (b"cover-jpeg", "image/jpeg"))
        art_key = self.table.get_item({"PK": "USER#me", "SK": f"TRACK#{self.my_id}"})["Item"]["artKey"]
        self.assertEqual(self.s3.files[art_key], b"cover-jpeg")
        self.assertIn("artUrl", body["track"])
        # A second new cover overwrites the album's shared cover file.
        self.call(self.my_id, {"art": self.stage(b"newer")})
        self.assertEqual(self.s3.files[art_key], b"newer")

    def cover_version(self):
        """The version in the last cover link signed (None if it has none)."""
        params = [p for op, p in self.s3.ops if op == "get_object" and "/art/" in p["Key"]][-1]
        return params.get("ResponseContentDisposition")

    def test_replaced_cover_gets_a_new_version_for_every_song_that_shares_it(self):
        self.call(self.my_id, {"art": self.stage()})
        first = self.cover_version()
        self.assertRegex(first, r'^inline; filename="[0-9a-f]{12}"$')
        self.call(self.my_id, {"art": self.stage(b"newer")})
        second = self.cover_version()
        self.assertNotEqual(first, second)
        # Another song on the album, which never had the cover changed through it.
        mine = self.table.get_item({"PK": "USER#me", "SK": f"TRACK#{self.my_id}"})["Item"]
        self.table.items.append({"PK": "USER#me", "SK": "TRACK#sibling", "id": "sibling",
                                 "title": "Sibling", "artKey": mine["artKey"]})
        res = api.handle(event("GET /tracks"), self.api)
        tracks = json.loads(res["body"])["tracks"]
        self.assertEqual(len({t["artUrl"] for t in tracks if "artUrl" in t}), 1)
        self.assertEqual(self.cover_version(), second)
        self.assertNotIn("artVer", tracks[0])

    def test_cover_version_survives_other_edits_and_same_image_keeps_it(self):
        self.call(self.my_id, {"art": self.stage()})
        first = self.cover_version()
        self.call(self.my_id, {"title": "Renamed"})
        self.assertEqual(self.cover_version(), first)
        self.call(self.my_id, {"art": self.stage()})  # e.g. the album's next song
        self.assertEqual(self.cover_version(), first)

    def test_cover_must_be_the_callers_own_staged_upload(self):
        for art in [self.stage(slug="other"), "users/me/art/x.jpg", f"staging/me/{'e' * 32}.gif", 5]:
            with self.subTest(art=art):
                status, _ = self.call(self.my_id, {"art": art})
                self.assertEqual(status, 400)
        status, _ = self.call(self.my_id, {"art": f"staging/me/{'f' * 32}.jpg"})  # never uploaded
        self.assertEqual(status, 400)

    def test_other_listeners_songs_are_not_found(self):
        for track in (self.their_id, "not-an-id", "d" * 20):
            with self.subTest(track=track):
                status, _ = self.call(track, {"title": "Mine now"})
                self.assertEqual(status, 404)
        self.assertEqual(self.file_tags("users/other/music/theirs.mp3")["title"], "Mine")


class PlaylistOrderTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ALLOWED_USERS": ALLOWED})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.table = FakeTable(page_size=50)
        self.api = api.Api(self.table, FakeS3(), "bucket")

    def call(self, route, body=None, email="me@example.com"):
        res = api.handle(event(route, email=email, body=body), self.api)
        return res["statusCode"], json.loads(res["body"])

    def test_order_is_saved_and_returned_with_the_playlists(self):
        _, before = self.call("GET /playlists")
        self.assertEqual(before["order"], [])
        a, b = "a" * 20, "b" * 20
        status, saved = self.call("PUT /playlists/order", {"ids": [b, a, b]})
        self.assertEqual((status, saved["order"]), (200, [b, a]))  # duplicates dropped
        _, after = self.call("GET /playlists")
        self.assertEqual(after["order"], [b, a])
        # The order record isn't listed as a playlist.
        self.assertNotIn("PLAYLISTORDER", [p.get("id") for p in after["playlists"]])

    def test_order_is_per_listener(self):
        self.call("PUT /playlists/order", {"ids": ["a" * 20]})
        _, theirs = self.call("GET /playlists", email="other@example.com")
        self.assertEqual(theirs["order"], [])

    def test_bad_order_is_rejected(self):
        for body in [{}, {"ids": "nope"}, {"ids": ["short"]}, {"ids": [5]},
                     {"ids": [f"{i:020x}" for i in range(api.MAX_PLAYLISTS + 1)]}]:
            with self.subTest(body=str(body)[:40]):
                status, _ = self.call("PUT /playlists/order", body)
                self.assertEqual(status, 400)


class ShuffleTests(unittest.TestCase):
    ALBUM = "album:" + "a" * 16

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ALLOWED_USERS": ALLOWED})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = api.Api(FakeTable(page_size=50), FakeS3(), "bucket")

    def call(self, route, body=None, email="me@example.com", path=None):
        res = api.handle(event(route, email=email, body=body, path=path), self.api)
        return res["statusCode"], json.loads(res["body"])

    def sources(self, **kwargs):
        return self.call("GET /shuffle", **kwargs)[1]["sources"]

    def test_turned_on_and_off_per_listener(self):
        self.assertEqual(self.sources(), [])
        for _ in range(2):  # turning it on twice is harmless
            status, _body = self.call("PUT /shuffle", {"source": self.ALBUM, "on": True})
            self.assertEqual(status, 200)
        self.assertEqual(self.sources(), [self.ALBUM])
        self.assertEqual(self.sources(email="other@example.com"), [])
        self.call("PUT /shuffle", {"source": self.ALBUM, "on": False})
        self.assertEqual(self.sources(), [])

    def test_bad_input_is_rejected(self):
        for body in [{}, {"source": "library", "on": True}, {"source": self.ALBUM},
                     {"source": self.ALBUM, "on": "yes"}, {"source": self.ALBUM + "\n", "on": True},
                     {"source": "playlist:" + "a" * 16, "on": True}]:
            with self.subTest(body=body):
                self.assertEqual(self.call("PUT /shuffle", body)[0], 400)

    def test_deleting_a_playlist_forgets_its_setting(self):
        _, playlist = self.call("POST /playlists", {"name": "Mix"})
        self.call("PUT /shuffle", {"source": f"playlist:{playlist['id']}", "on": True})
        self.assertEqual(len(self.sources()), 1)
        self.call("DELETE /playlists/{id}", path={"id": playlist["id"]})
        self.assertEqual(self.sources(), [])
