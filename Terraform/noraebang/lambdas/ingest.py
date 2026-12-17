"""Index MP3s uploaded to the library bucket into DynamoDB.

Triggered by S3 events for keys shaped like  users/<slug>/music/<anything>.mp3
  - ObjectCreated  -> read ID3 tags + duration with mutagen, save embedded cover art,
                      upsert the TRACK item under USER#<slug>
  - ObjectRemoved  -> delete the TRACK item

The API Lambda also uses this module to edit a song's details: write_tags() rewrites the ID3
tags in the file, and index_file() re-indexes it straight away (so the app gets the result
without waiting for this trigger, which then re-indexes the same values again).

The pure helpers (parse_key, track_id, read_tags, write_tags, build_item) have no AWS
dependencies so they can be unit tested locally.
"""
import hashlib
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import PurePosixPath
from urllib.parse import unquote_plus

from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, ID3NoHeaderError
from mutagen.mp3 import MP3

log = logging.getLogger()
log.setLevel(logging.INFO)

SLUG_RE = re.compile(r"^[a-z0-9-]+$")
ART_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp"}

UNKNOWN_ARTIST = "Unknown Artist"
UNKNOWN_ALBUM = "Unknown Album"
UNKNOWN_GENRE = "Unknown"

# Editable fields -> the ID3 frame that stores them.
TAG_FRAMES = {
    "title": TIT2,
    "artist": TPE1,
    "albumArtist": TPE2,
    "album": TALB,
    "genre": TCON,
    "year": TDRC,
    "trackNo": TRCK,
    "discNo": TPOS,
}
# Optional item attributes: removed from the TRACK item when the file no longer has them.
OPTIONAL_ATTRS = ("albumArtist", "year", "trackNo", "discNo", "artKey")


# ---------------------------------------------------------------- pure helpers
def parse_key(key):
    """Return the user slug for a music key, or None if the key isn't a library track."""
    parts = key.split("/")
    if len(parts) < 4 or parts[0] != "users" or parts[2] != "music":
        return None
    if not SLUG_RE.match(parts[1]) or not key.lower().endswith(".mp3"):
        return None
    return parts[1]


def track_id(key):
    """Stable ID from the S3 key, so re-uploading the same file updates instead of duplicating."""
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]


def _text(tags, frame):
    if tags is None or frame not in tags:
        return None
    values = [str(v).strip() for v in tags[frame].text if str(v).strip()]
    return values[0] if values else None


def _number(value):
    """'3/12' -> 3, '07' -> 7, junk -> None."""
    if not value:
        return None
    match = re.match(r"\s*(\d+)", value)
    return int(match.group(1)) if match else None


def read_tags(path, key):
    """Read tags/duration/cover from an MP3. Missing tags fall back to sensible defaults."""
    stem = PurePosixPath(key).stem
    meta = {
        "title": stem,
        "artist": UNKNOWN_ARTIST,
        "albumArtist": None,
        "album": UNKNOWN_ALBUM,
        "genre": UNKNOWN_GENRE,
        "year": None,
        "trackNo": None,
        "discNo": None,
        "durationSec": 0,
        "art": None,  # (bytes, mime) or None
    }
    try:
        audio = MP3(path)
    except ID3NoHeaderError:
        audio = None
    except Exception:  # corrupt/odd file: still index it by filename
        log.exception("could not parse %s", key)
        return meta

    if audio is not None and audio.info is not None:
        meta["durationSec"] = round(audio.info.length or 0)
    tags = audio.tags if audio is not None else None

    meta["title"] = _text(tags, "TIT2") or stem
    meta["artist"] = _text(tags, "TPE1") or UNKNOWN_ARTIST
    meta["albumArtist"] = _text(tags, "TPE2")
    meta["album"] = _text(tags, "TALB") or UNKNOWN_ALBUM
    meta["trackNo"] = _number(_text(tags, "TRCK"))
    meta["discNo"] = _number(_text(tags, "TPOS"))
    year = _text(tags, "TDRC") or _text(tags, "TYER")
    meta["year"] = _number(year[:4]) if year else None

    if tags is not None and "TCON" in tags:
        # .genres resolves ID3v1 numeric codes like "(13)" into names ("Pop").
        genres = [g.strip() for g in tags["TCON"].genres if g.strip()]
        if genres:
            meta["genre"] = genres[0]

    if tags is not None:
        pictures = tags.getall("APIC")
        # Prefer the front cover (type 3), otherwise the first picture.
        pic = next((p for p in pictures if p.type == 3), pictures[0] if pictures else None)
        if pic is not None and pic.data:
            meta["art"] = (pic.data, (pic.mime or "image/jpeg").lower())

    return meta


def write_tags(path, changes, picture=None):
    """Write edited fields (see TAG_FRAMES) into the MP3's ID3 tags, in place.

    A value of None (or "") removes that tag. `picture` = (bytes, mime) replaces the cover
    art. Everything else in the file (other tags, the audio itself) is left alone, and the
    file keeps its ID3 version.
    """
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()

    for field, value in changes.items():
        frame = TAG_FRAMES[field]
        old = _text(tags, frame.__name__)
        tags.delall(frame.__name__)
        if field == "year":
            tags.delall("TYER")  # ID3v2.3 keeps the year here instead
        if value is None or value == "":
            continue
        text = str(value)
        if field in ("trackNo", "discNo") and old and "/" in old:
            text += "/" + old.split("/", 1)[1].strip()  # keep "of 12"
        tags.add(frame(encoding=3, text=[text]))

    if picture is not None:
        data, mime = picture
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))

    version = 4 if tags.version >= (2, 4, 0) else 3
    tags.save(path, v2_version=version)


def art_key(slug, key, meta):
    """One cover per album, shared by all its tracks. Songs without an album tag get their own."""
    if meta["album"] == UNKNOWN_ALBUM:
        seed = f"track|{key}"
    else:
        seed = f"{meta['albumArtist'] or meta['artist']}|{meta['album']}".lower()
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]
    ext = ART_EXT.get(meta["art"][1], "jpg") if meta["art"] else "jpg"
    return f"users/{slug}/art/{digest}.{ext}"


def build_item(slug, key, size, meta, art):
    """Attributes for the TRACK item (keys + GSI1 for genre browsing)."""
    album_owner = meta["albumArtist"] or meta["artist"]
    sort = "#".join(
        [
            album_owner.lower(),
            meta["album"].lower(),
            f"{meta['discNo'] or 1:02d}",
            f"{meta['trackNo'] or 0:03d}",
            meta["title"].lower(),
        ]
    )
    item = {
        "id": track_id(key),
        "title": meta["title"],
        "artist": meta["artist"],
        "albumArtist": meta["albumArtist"],
        "album": meta["album"],
        "genre": meta["genre"],
        "year": meta["year"],
        "trackNo": meta["trackNo"],
        "discNo": meta["discNo"],
        "durationSec": meta["durationSec"],
        "s3Key": key,
        "size": size,
        "artKey": art,
        "GSI1PK": f"USER#{slug}#GENRE#{meta['genre'].lower()}",
        "GSI1SK": sort,
    }
    return {k: v for k, v in item.items() if v is not None}


# ---------------------------------------------------------------- AWS handler
_s3 = None
_table = None


def _clients():
    global _s3, _table
    if _s3 is None:
        import boto3

        _s3 = boto3.client("s3")
        _table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _s3, _table


def _object_exists(s3, bucket, key):
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except Exception:  # 404, or 403 without ListBucket: either way, (re)write the cover
        return False


def save_item(table, slug, item):
    """Upsert the TRACK item: overwrite every tag field, drop optional ones the file no longer
    has, and keep the original addedAt. Returns the whole item as stored."""
    names = {f"#{k}": k for k in item}
    values = {f":{k}": v for k, v in item.items()}
    values[":now"] = datetime.now(timezone.utc).isoformat()
    expression = (
        "SET "
        + ", ".join(f"#{k} = :{k}" for k in item)
        + ", #addedAt = if_not_exists(#addedAt, :now), #updatedAt = :now"
    )
    gone = [k for k in OPTIONAL_ATTRS if k not in item]
    if gone:
        expression += " REMOVE " + ", ".join(f"#{k}" for k in gone)
        names.update({f"#{k}": k for k in gone})
    result = table.update_item(
        Key={"PK": f"USER#{slug}", "SK": f"TRACK#{item['id']}"},
        UpdateExpression=expression,
        ExpressionAttributeNames={**names, "#addedAt": "addedAt", "#updatedAt": "updatedAt"},
        ExpressionAttributeValues=values,
        ReturnValues="ALL_NEW",
    )
    return result.get("Attributes", item)


def art_version(data):
    """"<when>-<hash of the image>": the time says which is newest, the hash names the image
    (the same for every song of an album given the same cover)."""
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    return f"{now}-{hashlib.sha256(data).hexdigest()[:12]}"


def index_file(s3, table, bucket, key, slug, size, path, replace_art=False):
    """Index a local copy of the MP3 at `key`: save its cover art and upsert its TRACK item.

    Covers are shared per album, so an existing one is kept unless `replace_art` (the cover
    was just changed in the app). Replacing one also records `artVer` on the song, so apps that
    keep covers know to fetch it again; ordinary re-indexing leaves `artVer` alone.
    """
    meta = read_tags(path, key)

    art = art_ver = None
    if meta["art"]:
        art = art_key(slug, key, meta)
        if replace_art or not _object_exists(s3, bucket, art):
            data, mime = meta["art"]
            s3.put_object(
                Bucket=bucket, Key=art, Body=data, ContentType=mime,
                CacheControl="private,max-age=31536000",
            )
        if replace_art:
            art_ver = art_version(meta["art"][0])

    attrs = build_item(slug, key, size, meta, art)
    if art_ver:
        attrs["artVer"] = art_ver
    item = save_item(table, slug, attrs)
    log.info("indexed %s -> %s (%s / %s)", key, item["id"], item["artist"], item["title"])
    return item


def _upsert(s3, table, bucket, key, slug, size):
    with tempfile.NamedTemporaryFile(suffix=".mp3") as tmp:
        s3.download_fileobj(bucket, key, tmp)
        tmp.flush()
        index_file(s3, table, bucket, key, slug, size, tmp.name)


def lambda_handler(event, context):
    s3, table = _clients()
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = unquote_plus(record["s3"]["object"]["key"])
        slug = parse_key(key)
        if slug is None:
            log.info("skipping non-library key %s", key)
            continue

        if record["eventName"].startswith("ObjectRemoved"):
            table.delete_item(Key={"PK": f"USER#{slug}", "SK": f"TRACK#{track_id(key)}"})
            log.info("removed %s", key)
        else:
            _upsert(s3, table, bucket, key, slug, record["s3"]["object"].get("size", 0))
    return {"ok": True}
