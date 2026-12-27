"""Device ownership for app-invoked learns.

The Flutter app sends a `device_id`; the user is proven by the Cognito token.
Ownership is a best-effort lookup against the platform's device table and is
recorded, never used to reject a learn.

Source of truth: the platform device table (`DEVICE_DATA_TABLE`) — PK
`deviceId`, GSI `userId-index`.
The GSI is queried with the user's Cognito `sub` (which is the platform
`userId`), and the claimed deviceId is matched against the result.
"""
import os

import boto3
from boto3.dynamodb.conditions import Key

from . import applog

_ddb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))

DEVICE_DATA_TABLE = os.environ.get("DEVICE_DATA_TABLE", "device_data")
DEVICE_INVENTORY_TABLE = os.environ.get("DEVICE_INVENTORY_TABLE",
                                        "device_inventory")


def verify(user_id: str, device_id: str) -> dict:
    """Return {"verified", "thing_name"}; never raises."""
    result = {"verified": False, "thing_name": None}
    if not user_id or not device_id:
        return result
    try:
        table = _ddb.Table(DEVICE_DATA_TABLE)
        kwargs = {
            "IndexName": "userId-index",
            "KeyConditionExpression": Key("userId").eq(user_id),
        }
        while True:
            resp = table.query(**kwargs)
            for item in resp.get("Items", []):
                if str(item.get("deviceId")) == device_id:
                    result["verified"] = True
                    result["thing_name"] = item.get("thingName")
                    break
            if result["verified"] or "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    except Exception as exc:  # noqa: BLE001 - lookup failure must not fail learn
        applog.warn("device ownership lookup failed",
                    error=type(exc).__name__)
    if not result["thing_name"]:
        try:
            item = _ddb.Table(DEVICE_INVENTORY_TABLE).get_item(
                Key={"deviceId": device_id}).get("Item")
            if item:
                result["thing_name"] = item.get("thingName")
        except Exception:  # noqa: BLE001 - optional enrichment only
            pass
    return result
