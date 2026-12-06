"""POST /api/v1/ir/... and GET /api/v1/ir/...

Conflict audit stream consumer. Every new row in the conflicts table is a
rejected conflicting upload — publish a RED ALERT to SNS.

Deliberately independent of SQS: the platform's SQS consumer mappings have a
history of being left disabled, which would silently stall alerts.
"""
import json
import os

import boto3

from ir_shared import metrics

TOPIC_ARN = os.environ["ALERTS_TOPIC_ARN"]
_sns = boto3.client("sns", region_name=os.environ.get("AWS_REGION", "ap-south-1"))


def _str(value):
    return list(value.values())[0] if isinstance(value, dict) else value


def handler(event, context):
    published = 0
    for record in event.get("Records", []):
        if record.get("eventName") not in ("INSERT", "MODIFY"):
            continue
        new = record.get("dynamodb", {}).get("NewImage") or {}
        _sns.publish(
            TopicArn=TOPIC_ARN,
            Subject="IR RED ALERT: code conflict",
            Message=json.dumps(
                {
                    "severity": "RED",
                    "conflict_id": _str(new.get("conflict_id", {})),
                    "manufacturer": _str(new.get("manufacturer", {})),
                    "device_type": _str(new.get("device_type", {})),
                    "model_number": _str(new.get("model_number", {})),
                    "button_id": _str(new.get("button_id", {})),
                    "existing_controller_id": _str(new.get("existing_controller_id", {})),
                    "incoming_controller_id": _str(new.get("incoming_controller_id", {})),
                    "detected_at": _str(new.get("detected_at", {})),
                    "request_id": _str(new.get("request_id", {})),
                },
                indent=2,
            ),
        )
        metrics.emit("CodeConflict", 1)
        published += 1
    return {"published": published}
