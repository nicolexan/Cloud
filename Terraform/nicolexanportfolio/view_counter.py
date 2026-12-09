import boto3
import hashlib
import hmac
import json
import os
import time

from botocore.exceptions import ClientError

COUNTER_KEY = {"ID": "nicolexanportfolio"}
VISITOR_PREFIX = "visitor#"

dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
table = dynamodb.Table(os.environ.get("TABLE_NAME", "nicolexanportfolio-views"))

VISITOR_WINDOW_SECONDS = int(float(os.environ.get("VISITOR_WINDOW_HOURS", "24")) * 3600)
IP_HASH_SALT = os.environ.get("IP_HASH_SALT", "").encode()


def visitor_id(ip):
    """Salted HMAC of the IP so raw addresses are never stored."""
    digest = hmac.new(IP_HASH_SALT, ip.encode(), hashlib.sha256).hexdigest()
    return f"{VISITOR_PREFIX}{digest}"


def claim_visit(vid, now):
    """
    Record this visitor and return True if the visit should be counted:
    no marker exists, or the existing marker has expired. The conditional write is
    atomic, so concurrent requests from the same IP are counted once. The condition
    checks expires_at itself, so it doesn't matter when DynamoDB TTL actually deletes.
    """
    try:
        table.put_item(
            Item={"ID": vid, "expires_at": now + VISITOR_WINDOW_SECONDS},
            ConditionExpression="attribute_not_exists(ID) OR expires_at < :now",
            ExpressionAttributeValues={":now": now},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False  # seen within the window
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
    now = int(time.time())

    if claim_visit(visitor_id(ip), now):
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
