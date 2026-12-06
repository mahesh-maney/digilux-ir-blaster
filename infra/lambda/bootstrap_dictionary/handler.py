"""One-shot custom resource: seed the button dictionary table.

Idempotent — existing rows are not overwritten, so dictionary edits are a
deliberate engineering action, never a side effect of a redeploy.
On Delete it returns success but removes nothing (dictionary is retained).
"""
import json
import os
import urllib.request

import boto3

from ir_shared.button_dictionary import BUTTONS

BUTTONS_TABLE = os.environ["BUTTONS_TABLE"]
_ddb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))


def handler(event, context):
    if event.get("RequestType") == "Delete":
        return _send(event, "SUCCESS", {"deleted": False})

    table = _ddb.Table(BUTTONS_TABLE)
    written = 0
    for button_id, (op_id, display, category) in BUTTONS.items():
        try:
            table.put_item(
                Item={
                    "button_id": button_id,
                    "operation_id": op_id,
                    "display_name": display,
                    "category": category,
                    "is_active": True,
                    "introduced_version": 1,
                },
                ConditionExpression="attribute_not_exists(button_id)",
            )
            written += 1
        except Exception as exc:  # conditional failure == already seeded
            if "ConditionalCheckFailed" not in str(exc):
                raise
    return _send(event, "SUCCESS", {"buttons_written": written, "total_defined": len(BUTTONS)})


def _send(event, status, data):
    body = json.dumps(
        {
            "Status": status,
            "Reason": "button dictionary seeded",
            "PhysicalResourceId": event.get("PhysicalResourceId", "ir-button-dictionary"),
            "StackId": event["StackId"],
            "RequestId": event["RequestId"],
            "LogicalResourceId": event["LogicalResourceId"],
            "Data": data,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        event["ResponseURL"], data=body, method="PUT",
        headers={"Content-Type": "", "Content-Length": str(len(body))},
    )
    urllib.request.urlopen(req, timeout=30)
    return data
