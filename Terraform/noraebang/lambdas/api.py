"""noraebang HTTP API (API Gateway HTTP API -> this Lambda).

API Gateway has already verified the Cognito ID token (JWT authorizer) before we run.
Here we map the token's email to a library slug via ALLOWED_USERS, and every DynamoDB
key and S3 key is built from that slug, never from the request, so a listener can only
ever see their own library.
"""
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal

import ingest  # shared ID3 read/write + indexing (bundled into this Lambda's package)

log = logging.getLogger()
log.setLevel(logging.INFO)

ID_RE = re.compile(r"^[0-9a-f]{20}$")  # track and playlist IDs
ALBUM_ID_RE = re.compile(r"^[0-9a-f]{16}$")  # albums are derived from tags; the app hashes artist+album
TRACK_ID_RE = re.compile(r"^[0-9a-f]{20}$")  # sha1 of the S3 key, first 20 hex chars
SHUFFLE_SOURCE_RE = re.compile(r"(album:[0-9a-f]{16}|playlist:[0-9a-f]{20})")
MAX_RECENT = 30  # "Recently played" history kept per listener
STREAM_TTL = 2 * 3600  # presigned audio links
ART_TTL = 6 * 3600  # presigned cover links (included in list responses)
UPLOAD_TTL = 10 * 60  # presigned cover-upload links

MAX_NAME = 100
MAX_DESCRIPTION = 1000
MAX_PLAYLIST_TRACKS = 5000
MAX_PLAYLISTS = 1000  # entries in the saved playlist order
COVER_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}

MAX_UPLOAD_FILES = 50  # per request; the app batches larger drops
MAX_UPLOAD_BYTES = 300 * 1024 * 1024
MAX_NAME_BYTES = 200
MAX_TAG = 200  # characters per text tag (title, artist, album, ...)
TEXT_TAGS = ("title", "artist", "albumArtist", "album", "genre")
NUMBER_TAGS = {"year": (1, 9999), "trackNo": (1, 999), "discNo": (1, 99)}
MAX_ART_BYTES = 5 * 1024 * 1024  # new album covers (the app sends ~100-300 KB JPEGs)
# New album covers are uploaded here first, then written into each song; S3 expires them.
STAGING_RE = r"^staging/{slug}/[0-9a-f]{{32}}\.(jpg|png|webp)$"
ART_MIME = {v: k for k, v in COVER_TYPES.items()}

TRACK_FIELDS = (
    "id", "title", "artist", "albumArtist", "album", "genre", "year",
    "trackNo", "discNo", "durationSec", "addedAt",
)
PLAYLIST_FIELDS = (
    "id", "name", "description", "pinned", "pinnedAt", "trackIds", "createdAt", "updatedAt",
)


class BadRequest(Exception):
    pass


class NotFound(Exception):
    pass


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


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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


def parse_body(event):
    raw = event.get("body")
    if not raw:
        return {}
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    try:
        data = json.loads(raw)
    except ValueError:
        raise BadRequest("body must be JSON")
    if not isinstance(data, dict):
        raise BadRequest("body must be a JSON object")
    return data


def clean_playlist_fields(body, creating):
    """Validate the editable playlist fields present in `body`. Unknown keys are ignored."""
    out = {}
    if "name" in body or creating:
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            raise BadRequest("name is required")
        if len(name.strip()) > MAX_NAME:
            raise BadRequest(f"name must be at most {MAX_NAME} characters")
        out["name"] = name.strip()
    if "description" in body:
        desc = body["description"] if body["description"] is not None else ""
        if not isinstance(desc, str) or len(desc.strip()) > MAX_DESCRIPTION:
            raise BadRequest(f"description must be text up to {MAX_DESCRIPTION} characters")
        out["description"] = desc.strip()
    if "trackIds" in body:
        ids = body["trackIds"]
        if not isinstance(ids, list) or not all(isinstance(i, str) and ID_RE.match(i) for i in ids):
            raise BadRequest("trackIds must be a list of track IDs")
        ids = list(dict.fromkeys(ids))  # drop duplicates, keep order
        if len(ids) > MAX_PLAYLIST_TRACKS:
            raise BadRequest(f"a playlist can hold at most {MAX_PLAYLIST_TRACKS} songs")
        out["trackIds"] = ids
    if "pinned" in body:
        if not isinstance(body["pinned"], bool):
            raise BadRequest("pinned must be true or false")
        out["pinned"] = body["pinned"]
    if "coverKey" in body and not creating:
        if body["coverKey"] is not None and not isinstance(body["coverKey"], str):
            raise BadRequest("coverKey must be a string or null")
        out["coverKey"] = body["coverKey"]
    return out


def clean_track_fields(body):
    """Validate the editable song details present in `body`. None/"" clears a field
    (the title can't be cleared). Unknown keys are ignored."""
    out = {}
    for field in TEXT_TAGS:
        if field not in body:
            continue
        value = body[field] if body[field] is not None else ""
        if not isinstance(value, str):
            raise BadRequest(f"{field} must be text")
        value = re.sub(r"[\x00-\x1f\x7f]", "", value).strip()
        if len(value) > MAX_TAG:
            raise BadRequest(f"{field} must be at most {MAX_TAG} characters")
        if field == "title" and not value:
            raise BadRequest("title is required")
        out[field] = value or None
    for field, (low, high) in NUMBER_TAGS.items():
        if field not in body:
            continue
        value = body[field]
        if value is None or value == "":
            out[field] = None
        elif isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise BadRequest(f"{field} must be a whole number from {low} to {high}")
        else:
            out[field] = value
    return out


def track_id(key):
    """Same ID the ingest Lambda assigns, so the app can tell when an upload is indexed."""
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]


def safe_music_filename(name):
    """A safe, flat .mp3 file name from whatever the browser sent (no paths, no control chars)."""
    if not isinstance(name, str):
        raise BadRequest("file name is required")
    name = unicodedata.normalize("NFC", name.replace("\\", "/").split("/")[-1])
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    if not name.lower().endswith(".mp3") or len(name) <= 4 or name.startswith("."):
        raise BadRequest(f"only .mp3 files can be uploaded ({name or 'unnamed'})")
    stem, ext = name[:-4].rstrip(" ."), name[-4:]
    while len((stem + ext).encode("utf-8")) > MAX_NAME_BYTES:
        stem = stem[:-1]
    if not stem:
        raise BadRequest("file name is too short")
    return stem + ext.lower()


# ---------------------------------------------------------------- routes
class Api:
    def __init__(self, table, s3, bucket):
        self.table = table
        self.s3 = s3
        self.bucket = bucket

    # ---- shared
    def _presign(self, key, ttl, content_type=None, version=None):
        params = {"Bucket": self.bucket, "Key": key}
        if content_type:
            params["ResponseContentType"] = content_type
        if version:
            # Only there to show up in the link: the app keeps covers by path + version.
            params["ResponseContentDisposition"] = f'inline; filename="{version}"'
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

    def _delete_file(self, key):
        try:
            self.s3.delete_object(Bucket=self.bucket, Key=key)
        except Exception:  # an orphaned cover is harmless; don't fail the request
            log.warning("could not delete %s", key, exc_info=True)

    # ---- me / tracks
    def me(self, slug, claims, path, body):
        return 200, {
            "slug": slug,
            "email": claims.get("email"),
            "name": claims.get("name"),
            "picture": claims.get("picture"),
        }

    @staticmethod
    def _art_versions(items):
        """artKey -> its newest artVer. A cover is one file shared by an album's songs, but only
        the songs it was changed through carry its version."""
        newest = {}
        for item in items:
            art, version = item.get("artKey"), item.get("artVer")
            if art and version:
                newest[art] = max(version, newest.get(art, ""))
        return newest

    def _track_out(self, item, art_urls, versions):
        track = {k: item[k] for k in TRACK_FIELDS if k in item}
        art = item.get("artKey")
        if art:
            if art not in art_urls:
                art_urls[art] = self._presign(
                    art, ART_TTL, version=versions.get(art, "").rpartition("-")[2]
                )
            track["artUrl"] = art_urls[art]
        return track

    def list_tracks(self, slug, claims, path, body):
        art_urls = {}  # one presigned URL per cover, shared by an album's tracks
        items = list(self._query_all(f"USER#{slug}", "TRACK#"))
        versions = self._art_versions(items)
        tracks = [self._track_out(i, art_urls, versions) for i in items]
        return 200, {"tracks": tracks, "artExpiresIn": ART_TTL}

    def update_track(self, slug, claims, path, body):
        """Edit a song's details: rewrite the ID3 tags inside the MP3 in S3, then re-index it.

        The rewrite is a new version of the same key (the bucket keeps old versions for 30
        days), so the track ID, playlists and history are unaffected. Writing the file also
        fires the ingest trigger, which re-indexes the same values a moment later.
        """
        changes = clean_track_fields(body)
        art = body.get("art")
        if art is not None and not (
            isinstance(art, str) and re.match(STAGING_RE.format(slug=re.escape(slug)), art)
        ):
            raise BadRequest("art must be a cover uploaded via POST /albums/art")
        if not changes and art is None:
            raise BadRequest("nothing to change")
        tid = path.get("id", "")
        if not ID_RE.match(tid):
            raise NotFound()
        item = self.table.get_item(Key={"PK": f"USER#{slug}", "SK": f"TRACK#{tid}"}).get("Item")
        if not item:
            raise NotFound()
        picture = self._staged_art(art) if art else None
        key = item["s3Key"]
        with tempfile.TemporaryDirectory() as folder:
            local = os.path.join(folder, "track.mp3")
            self.s3.download_file(self.bucket, key, local)
            ingest.write_tags(local, changes, picture)
            self.s3.upload_file(local, self.bucket, key, ExtraArgs={"ContentType": "audio/mpeg"})
            size = os.path.getsize(local)
            saved = ingest.index_file(
                self.s3, self.table, self.bucket, key, slug, size, local, replace_art=bool(art)
            )
        songs = list(self._query_all(f"USER#{slug}", "TRACK#"))
        return 200, {"track": self._track_out(saved, {}, self._art_versions([*songs, saved]))}

    def stream(self, slug, claims, path, body):
        track_id = path.get("id", "")
        if not ID_RE.match(track_id):
            raise NotFound()
        item = self.table.get_item(Key={"PK": f"USER#{slug}", "SK": f"TRACK#{track_id}"}).get("Item")
        if not item:
            raise NotFound()
        url = self._presign(item["s3Key"], STREAM_TTL, content_type="audio/mpeg")
        return 200, {"url": url, "expiresIn": STREAM_TTL}

    def _staged_art(self, key):
        """(bytes, mime) of a cover uploaded via POST /albums/art."""
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=key)
        except Exception:
            raise BadRequest("that cover upload has expired; choose the image again")
        if obj.get("ContentLength", 0) > MAX_ART_BYTES:
            raise BadRequest("cover images can be at most 5 MB")
        return obj["Body"].read(), ART_MIME[key.rsplit(".", 1)[1]]

    def art_upload(self, slug, claims, path, body):
        """Presigned PUT for a new album cover. The app uploads it once, then PATCHes each of
        the album's songs with {"art": key} to write it into their MP3s."""
        content_type = body.get("contentType")
        if content_type not in COVER_TYPES:
            raise BadRequest("contentType must be image/jpeg, image/png or image/webp")
        key = f"staging/{slug}/{secrets.token_hex(16)}.{COVER_TYPES[content_type]}"
        url = self.s3.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "ContentType": content_type},
            ExpiresIn=UPLOAD_TTL,
        )
        return 200, {"uploadUrl": url, "key": key, "headers": {"content-type": content_type}}

    # ---- playlists
    def _playlist_key(self, slug, playlist_id):
        return {"PK": f"USER#{slug}", "SK": f"PLAYLIST#{playlist_id}"}

    def _get_playlist(self, slug, path):
        playlist_id = path.get("id", "")
        if not ID_RE.match(playlist_id):
            raise NotFound()
        item = self.table.get_item(Key=self._playlist_key(slug, playlist_id)).get("Item")
        if not item:
            raise NotFound()
        return item

    def _playlist_out(self, item):
        out = {k: item[k] for k in PLAYLIST_FIELDS if k in item}
        out.setdefault("description", "")
        out.setdefault("trackIds", [])
        out["pinned"] = bool(item.get("pinned"))
        if item.get("coverKey"):
            out["coverUrl"] = self._presign(item["coverKey"], ART_TTL)
        return out

    def _order_key(self, slug):
        # Not "PLAYLIST#...", so it never shows up among the playlists themselves.
        return {"PK": f"USER#{slug}", "SK": "PLAYLISTORDER"}

    def list_playlists(self, slug, claims, path, body):
        items = self._query_all(f"USER#{slug}", "PLAYLIST#")
        order = self.table.get_item(Key=self._order_key(slug)).get("Item") or {}
        return 200, {
            "playlists": [self._playlist_out(i) for i in items],
            # The order you dragged them into (IDs; deleted ones are simply skipped by the app).
            "order": list(order.get("ids", [])),
        }

    def set_playlist_order(self, slug, claims, path, body):
        ids = body.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) and ID_RE.match(i) for i in ids):
            raise BadRequest("ids must be a list of playlist IDs")
        ids = list(dict.fromkeys(ids))  # drop duplicates, keep order
        if len(ids) > MAX_PLAYLISTS:
            raise BadRequest(f"at most {MAX_PLAYLISTS} playlists can be ordered")
        self.table.put_item(Item={**self._order_key(slug), "ids": ids, "updatedAt": now_iso()})
        return 200, {"order": ids}

    def create_playlist(self, slug, claims, path, body):
        fields = clean_playlist_fields(body, creating=True)
        playlist_id = secrets.token_hex(10)
        stamp = now_iso()
        item = {
            **self._playlist_key(slug, playlist_id),
            "id": playlist_id,
            "name": fields["name"],
            "description": fields.get("description", ""),
            "trackIds": fields.get("trackIds", []),
            "pinned": fields.get("pinned", False),
            "createdAt": stamp,
            "updatedAt": stamp,
        }
        if item["pinned"]:
            item["pinnedAt"] = stamp
        self.table.put_item(Item=item)
        return 201, self._playlist_out(item)

    def get_playlist(self, slug, claims, path, body):
        return 200, self._playlist_out(self._get_playlist(slug, path))

    def update_playlist(self, slug, claims, path, body):
        item = self._get_playlist(slug, path)
        fields = clean_playlist_fields(body, creating=False)
        stamp = now_iso()

        for key in ("name", "description", "trackIds"):
            if key in fields:
                item[key] = fields[key]

        if "pinned" in fields:
            if fields["pinned"] and not item.get("pinned"):
                item["pinnedAt"] = stamp
            elif not fields["pinned"]:
                item.pop("pinnedAt", None)
            item["pinned"] = fields["pinned"]

        if "coverKey" in fields:
            new_key = fields["coverKey"]
            # Only covers uploaded for *this* playlist (via POST .../cover) are accepted.
            prefix = f"users/{slug}/covers/{item['id']}-"
            if new_key is not None and not (
                new_key.startswith(prefix) and re.fullmatch(r"[0-9a-f]{8}\.(jpg|png|webp)", new_key[len(prefix):])
            ):
                raise BadRequest("coverKey must come from the cover upload endpoint")
            old_key = item.get("coverKey")
            if new_key:
                item["coverKey"] = new_key
            else:
                item.pop("coverKey", None)
            if old_key and old_key != new_key:
                self._delete_file(old_key)

        item["updatedAt"] = stamp
        self.table.put_item(Item=item)
        return 200, self._playlist_out(item)

    def delete_playlist(self, slug, claims, path, body):
        item = self._get_playlist(slug, path)
        self.table.delete_item(Key=self._playlist_key(slug, item["id"]))
        self.table.delete_item(Key={"PK": f"USER#{slug}", "SK": f"SHUFFLE#playlist:{item['id']}"})
        if item.get("coverKey"):
            self._delete_file(item["coverKey"])
        return 200, {"ok": True}

    def cover_upload(self, slug, claims, path, body):
        """Presigned PUT for a new cover. The app uploads, then PATCHes coverKey."""
        item = self._get_playlist(slug, path)
        content_type = body.get("contentType")
        if content_type not in COVER_TYPES:
            raise BadRequest("contentType must be image/jpeg, image/png or image/webp")
        key = f"users/{slug}/covers/{item['id']}-{secrets.token_hex(4)}.{COVER_TYPES[content_type]}"
        url = self.s3.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "ContentType": content_type},
            ExpiresIn=UPLOAD_TTL,
        )
        return 200, {"uploadUrl": url, "key": key, "headers": {"content-type": content_type}}

    # ---- album pins (albums themselves are derived from track tags in the app)
    def _album_id(self, path):
        album_id = path.get("id", "")
        if not ALBUM_ID_RE.match(album_id):
            raise NotFound()
        return album_id

    def list_album_pins(self, slug, claims, path, body):
        pins = [
            {"id": item["id"], "pinnedAt": item.get("pinnedAt")}
            for item in self._query_all(f"USER#{slug}", "ALBUMPIN#")
        ]
        return 200, {"albums": pins}

    def pin_album(self, slug, claims, path, body):
        album_id = self._album_id(path)
        key = {"PK": f"USER#{slug}", "SK": f"ALBUMPIN#{album_id}"}
        existing = self.table.get_item(Key=key).get("Item")
        if existing:  # pinning twice keeps the original position
            return 200, {"id": album_id, "pinnedAt": existing.get("pinnedAt")}
        item = {**key, "id": album_id, "pinnedAt": now_iso()}
        self.table.put_item(Item=item)
        return 200, {"id": album_id, "pinnedAt": item["pinnedAt"]}

    def unpin_album(self, slug, claims, path, body):
        album_id = self._album_id(path)
        self.table.delete_item(Key={"PK": f"USER#{slug}", "SK": f"ALBUMPIN#{album_id}"})
        return 200, {"ok": True}

    # ---- recently played (one item per listener: newest first, no repeats, capped)
    def _recent_key(self, slug):
        return {"PK": f"USER#{slug}", "SK": "RECENT"}

    def list_recent(self, slug, claims, path, body):
        item = self.table.get_item(Key=self._recent_key(slug)).get("Item") or {}
        return 200, {"trackIds": list(item.get("trackIds", []))}

    def add_recent(self, slug, claims, path, body):
        tid = body.get("trackId")
        if not isinstance(tid, str) or not TRACK_ID_RE.match(tid):
            raise BadRequest("trackId must be a track ID")
        key = self._recent_key(slug)
        item = self.table.get_item(Key=key).get("Item") or {}
        ids = [tid] + [t for t in item.get("trackIds", []) if t != tid]
        ids = ids[:MAX_RECENT]
        self.table.put_item(Item={**key, "trackIds": ids, "updatedAt": now_iso()})
        return 200, {"trackIds": ids}

    # ---- shuffle: which albums/playlists play shuffled (one item each, only while it's on)
    def list_shuffled(self, slug, claims, path, body):
        items = self._query_all(f"USER#{slug}", "SHUFFLE#")
        return 200, {"sources": [i["source"] for i in items]}

    # ---- everything the app shows when it opens, in one request
    STARTUP_PARTS = {
        "tracks": "list_tracks",
        "playlists": "list_playlists",
        "albumPins": "list_album_pins",
        "recent": "list_recent",
        "shuffle": "list_shuffled",
    }

    def startup(self, slug, claims, path, body):
        """The five lists the app loads on opening, each exactly as its own GET route returns
        it, so a phone makes one round trip instead of five."""
        out = {}
        for part, method in self.STARTUP_PARTS.items():
            _status, out[part] = getattr(self, method)(slug, claims, path, body)
        return 200, out

    def set_shuffled(self, slug, claims, path, body):
        source, on = body.get("source"), body.get("on")
        if not isinstance(source, str) or not SHUFFLE_SOURCE_RE.fullmatch(source):
            raise BadRequest("source must be album:<id> or playlist:<id>")
        if not isinstance(on, bool):
            raise BadRequest("on must be true or false")
        key = {"PK": f"USER#{slug}", "SK": f"SHUFFLE#{source}"}
        if on:
            self.table.put_item(Item={**key, "source": source, "updatedAt": now_iso()})
        else:
            self.table.delete_item(Key=key)
        return 200, {"source": source, "on": on}

    # ---- uploads
    def create_uploads(self, slug, claims, path, body):
        """Presigned PUTs straight into the caller's music folder; the ingest Lambda indexes them."""
        files = body.get("files")
        if not isinstance(files, list) or not files:
            raise BadRequest("files must be a non-empty list")
        if len(files) > MAX_UPLOAD_FILES:
            raise BadRequest(f"at most {MAX_UPLOAD_FILES} files per request")

        uploads = []
        for f in files:
            if not isinstance(f, dict):
                raise BadRequest("each file must be an object")
            size = f.get("size")
            if not isinstance(size, int) or size <= 0 or size > MAX_UPLOAD_BYTES:
                raise BadRequest(f"files must be between 1 byte and {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
            filename = safe_music_filename(f.get("name"))
            key = f"users/{slug}/music/{filename}"
            url = self.s3.generate_presigned_url(
                "put_object",
                Params={"Bucket": self.bucket, "Key": key, "ContentType": "audio/mpeg"},
                ExpiresIn=UPLOAD_TTL * 6,  # an hour, for slow connections and big batches
            )
            uploads.append({
                "name": f.get("name"),
                "filename": filename,
                "trackId": track_id(key),
                "uploadUrl": url,
                "headers": {"content-type": "audio/mpeg"},
            })
        return 200, {"uploads": uploads}


ROUTES = {
    "GET /me": "me",
    "GET /startup": "startup",
    "GET /tracks": "list_tracks",
    "GET /tracks/{id}/stream": "stream",
    "PATCH /tracks/{id}": "update_track",
    "GET /playlists": "list_playlists",
    "POST /playlists": "create_playlist",
    "PUT /playlists/order": "set_playlist_order",
    "GET /playlists/{id}": "get_playlist",
    "PATCH /playlists/{id}": "update_playlist",
    "DELETE /playlists/{id}": "delete_playlist",
    "POST /playlists/{id}/cover": "cover_upload",
    "POST /uploads": "create_uploads",
    "GET /albums/pins": "list_album_pins",
    "POST /albums/art": "art_upload",
    "PUT /albums/{id}/pin": "pin_album",
    "DELETE /albums/{id}/pin": "unpin_album",
    "GET /recent": "list_recent",
    "POST /recent": "add_recent",
    "GET /shuffle": "list_shuffled",
    "PUT /shuffle": "set_shuffled",
}


def handle(event, api):
    slug, claims = caller(event)
    if not slug:
        return response(403, {"error": "forbidden"})
    method = ROUTES.get(event.get("routeKey"))
    if method is None:
        return response(404, {"error": "not found"})
    try:
        body = parse_body(event)
        status, payload = getattr(api, method)(slug, claims, event.get("pathParameters") or {}, body)
    except BadRequest as err:
        return response(400, {"error": str(err)})
    except NotFound:
        return response(404, {"error": "not found"})
    except Exception:
        log.exception("unhandled error on %s", event.get("routeKey"))
        return response(500, {"error": "internal error"})
    return response(status, payload)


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
