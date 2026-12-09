import boto3
import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone

from botocore.exceptions import ClientError

REGION = "us-east-1"
COUNTER_KEY = {"ID": "nicolexanportfolio"}
VISITOR_PREFIX = "visitors/"

dynamodb = boto3.resource("dynamodb", region_name=REGION)
table = dynamodb.Table(os.environ.get("TABLE_NAME", "nicolexanportfolio-views"))
s3 = boto3.client("s3", region_name=REGION)

VISITOR_BUCKET = os.environ.get("VISITOR_BUCKET", "nicolexanportfolio-visitors")
VISITOR_WINDOW = timedelta(hours=float(os.environ.get("VISITOR_WINDOW_HOURS", "24")))
IP_HASH_SALT = os.environ.get("IP_HASH_SALT", "").encode()

# S3 conditional-write failures: someone else wrote the marker first.
CONDITIONAL_FAILURES = {"PreconditionFailed", "ConditionalRequestConflict", "412", "409"}


def visitor_key(ip):
    """Salted HMAC of the IP so raw addresses are never stored."""
    digest = hmac.new(IP_HASH_SALT, ip.encode(), hashlib.sha256).hexdigest()
    return f"{VISITOR_PREFIX}{digest}"


def claim_visit(key, now):
    """
    Record this visitor and return True if the visit should be counted:
    no marker exists, or the existing marker is older than the window.
    Conditional writes make sure concurrent requests from the same IP count once.
    """
    try:
        head = s3.head_object(Bucket=VISITOR_BUCKET, Key=key)
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
            raise
        head = None

    if head is not None and now - head["LastModified"] < VISITOR_WINDOW:
        return False  # seen within the window

    put_args = {"Bucket": VISITOR_BUCKET, "Key": key, "Body": b""}
    if head is None:
        put_args["IfNoneMatch"] = "*"  # only create if it still doesn't exist
    else:
        put_args["IfMatch"] = head["ETag"]  # only refresh the expired marker we just read

    try:
        s3.put_object(**put_args)
    except ClientError as e:
        if e.response["Error"]["Code"] in CONDITIONAL_FAILURES:
            return False  # a concurrent request already counted this visitor
        raise
    return True


def increment_views():
    response = table.update_item(
        Key=COUNTER_KEY,
        UpdateExpression="ADD #v :inc",
        ExpressionAttributeNames={"#v": "views"},
        ExpressionAttributeValues={":inc": 1},
        ReturnValues="UPDATED_NEW"
    )
    return int(response["Attributes"]["views"])


def current_views():
    item = table.get_item(Key=COUNTER_KEY).get("Item", {})
    return int(item.get("views", 0))


def lambda_handler(event, context):
    ip = (event or {}).get("requestContext", {}).get("http", {}).get("sourceIp", "unknown")
    now = datetime.now(timezone.utc)

    if claim_visit(visitor_key(ip), now):
        views = increment_views()
    else:
        views = current_views()

    return {
        "statusCode": 200,
        "headers": {
            "Content-Type": "application/json"
        },
        "body": json.dumps({"views": views})
    }
