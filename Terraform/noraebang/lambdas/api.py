"""noraebang HTTP API (API Gateway HTTP API -> this Lambda).

API Gateway has already verified the Cognito ID token (JWT authorizer) before we run.
Here we map the token's email to a library slug via ALLOWED_USERS, and every DynamoDB
key and S3 key is built from that slug, never from the request, so a listener can only
ever see their own library.
"""
import json
import logging
import os
import re
from decimal import Decimal

log = logging.getLogger()
log.setLevel(logging.INFO)

TRACK_ID_RE = re.compile(r"^[0-9a-f]{20}$")
STREAM_TTL = 2 * 3600  # presigned audio links
ART_TTL = 6 * 3600  # presigned cover links (included in the track list)

TRACK_FIELDS = (
    "id", "title", "artist", "albumArtist", "album", "genre", "year",
    "trackNo", "discNo", "durationSec", "addedAt",
)


# ---------------------------------------------------------------- helpers
def _json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"not JSON serializable: {type(value)}")


def response(status, body):
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body, default=_json_default),
    }


def allowed_users():
    users = json.loads(os.environ.get("ALLOWED_USERS", "{}"))
    return {email.strip().lower(): slug for email, slug in users.items()}


def caller(event):
    """(slug, claims) for the signed-in user; slug is None if they aren't allowlisted."""
    claims = (
        event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    )
    email = (claims.get("email") or "").strip().lower()
    return allowed_users().get(email), claims


# ---------------------------------------------------------------- routes
class Api:
    def __init__(self, table, s3, bucket):
        self.table = table
        self.s3 = s3
        self.bucket = bucket

    def _presign(self, key, ttl, content_type=None):
        params = {"Bucket": self.bucket, "Key": key}
        if content_type:
            params["ResponseContentType"] = content_type
        return self.s3.generate_presigned_url("get_object", Params=params, ExpiresIn=ttl)

    def _query_all(self, pk, sk_prefix):
        kwargs = {
            "KeyConditionExpression": "PK = :pk AND begins_with(SK, :sk)",
            "ExpressionAttributeValues": {":pk": pk, ":sk": sk_prefix},
        }
        while True:
            page = self.table.query(**kwargs)
            yield from page.get("Items", [])
            if "LastEvaluatedKey" not in page:
                return
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    # GET /me
    def me(self, slug, claims, path):
        return 200, {
            "slug": slug,
            "email": claims.get("email"),
            "name": claims.get("name"),
            "picture": claims.get("picture"),
        }

    # GET /tracks
    def list_tracks(self, slug, claims, path):
        art_urls = {}  # one presigned URL per cover, shared by an album's tracks
        tracks = []
        for item in self._query_all(f"USER#{slug}", "TRACK#"):
            track = {k: item[k] for k in TRACK_FIELDS if k in item}
            art = item.get("artKey")
            if art:
                if art not in art_urls:
                    art_urls[art] = self._presign(art, ART_TTL)
                track["artUrl"] = art_urls[art]
            tracks.append(track)
        return 200, {"tracks": tracks, "artExpiresIn": ART_TTL}

    # GET /tracks/{id}/stream
    def stream(self, slug, claims, path):
        track_id = path.get("id", "")
        if not TRACK_ID_RE.match(track_id):
            return 404, {"error": "not found"}
        item = self.table.get_item(Key={"PK": f"USER#{slug}", "SK": f"TRACK#{track_id}"}).get("Item")
        if not item:
            return 404, {"error": "not found"}
        url = self._presign(item["s3Key"], STREAM_TTL, content_type="audio/mpeg")
        return 200, {"url": url, "expiresIn": STREAM_TTL}


ROUTES = {
    "GET /me": "me",
    "GET /tracks": "list_tracks",
    "GET /tracks/{id}/stream": "stream",
}


def handle(event, api):
    slug, claims = caller(event)
    if not slug:
        return response(403, {"error": "forbidden"})
    method = ROUTES.get(event.get("routeKey"))
    if method is None:
        return response(404, {"error": "not found"})
    try:
        status, body = getattr(api, method)(slug, claims, event.get("pathParameters") or {})
    except Exception:
        log.exception("unhandled error on %s", event.get("routeKey"))
        return response(500, {"error": "internal error"})
    return response(status, body)


# ---------------------------------------------------------------- AWS wiring
_api = None


def _get_api():
    global _api
    if _api is None:
        import boto3
        from botocore.config import Config

        s3 = boto3.client(
            "s3",
            region_name=os.environ.get("AWS_REGION", "us-east-1"),
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )
        table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
        _api = Api(table, s3, os.environ["BUCKET_NAME"])
    return _api


def lambda_handler(event, context):
    return handle(event, _get_api())
