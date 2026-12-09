import json
import os
import sys
import unittest
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambdas"))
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
                return {"Item": i}
        return {}


class FakeS3:
    def __init__(self):
        self.calls = []

    def generate_presigned_url(self, op, Params, ExpiresIn):
        self.calls.append(Params["Key"])
        return f"https://signed.example/{Params['Key']}?ttl={ExpiresIn}"


def event(route, email="me@example.com", path=None):
    return {
        "routeKey": route,
        "pathParameters": path,
        "requestContext": {"authorizer": {"jwt": {"claims": {"email": email, "name": "Me"}}}},
    }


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


if __name__ == "__main__":
    unittest.main()
