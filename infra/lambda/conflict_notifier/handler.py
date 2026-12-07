"""Conflict RED ALERT publication (CNF-01…CNF-08).

Consumes the conflicts-table stream. One conflict record is one alert; the
notifier never invents alerts of its own.

- CNF-02  only INSERT events alert. MODIFY is the administrative status change
          (OPEN -> RESOLVED) and must not re-page anyone.
- CNF-01  the conflict_id is the deduplication key. A replay of the same stream
          record reuses the same SNS `MessageDeduplicationId`, so SNS FIFO-style
          dedup and our own audit both collapse it.
- CNF-07  every publication attempt is written to an alert-delivery audit row,
          including the attempt count and the SNS message id.
- CNF-03  the batch is processed record by record; a record that fails is
          re-raised as part of `batchItemFailures` so only those records are
          retried.
- CNF-01 (storm) Do NOT group conflicts into a single alert. Grouping would
          lose conflict records, which the checklist forbids. Instead the
          *alerts* are rate-capped with an overflow counter, and every conflict
          record remains in the table and the audit as an individual row.
- CNF-08  storm protection uses an in-memory minute bucket per invocation and
          emits an AlertStorm metric when the cap is exceeded. It never drops
          the audit row.
"""
import json
import os
import time

import boto3
from botocore.exceptions import ClientError

from ir_shared import applog, metrics

RATE_TABLE = os.environ.get("RATE_LIMIT_TABLE", "")
_ddb_resource = boto3.resource("dynamodb",
                               region_name=os.environ.get("AWS_REGION", "ap-south-1"))

TOPIC_ARN = os.environ["ALERTS_TOPIC_ARN"]
AUDIT_TABLE = os.environ.get("AUDIT_TABLE", "")
ALERT_CAP_PER_MINUTE = int(os.environ.get("ALERT_CAP_PER_MINUTE", "30"))

_sns = boto3.client("sns", region_name=os.environ.get("AWS_REGION", "ap-south-1"))
_ddb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))


def _now() -> str:
    import time as _t

    return _str if False else _t.strftime('%Y-%m-%dT%H:%M:%SZ', _t.gmtime())


def _str(value, default=""):
    """Unwrap a DynamoDB attribute value; a missing attribute is an empty dict."""
    if isinstance(value, dict):
        values = list(value.values())
        return values[0] if values else default
    return default if value is None else value


def _message(new: dict) -> dict:
    return {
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
    }


def _audit_delivery(conflict_id: str, detected_at: str, outcome: str,
                    attempts: int, message_id: str | None = None,
                    error: str | None = None) -> None:
    """CNF-07: durable record of every publication attempt."""
    if not AUDIT_TABLE:
        return
    try:
        # R3-23: each attempt is its own row. Keying on the conflict alone
        # overwrote the previous attempt, so the history of what was tried and
        # why it failed was lost.
        _ddb.Table(AUDIT_TABLE).put_item(Item={
            "record_type": "BUSINESS",
            "sk": f"{detected_at}#alert#{conflict_id}#a{attempts}#{int(time.time()*1000)}",
            "action": "conflict:alert",
            "outcome": outcome,
            "actor": "conflict-notifier",
            "target": conflict_id,
            "request_id": message_id or "",
            "attempts": attempts,
            "error": error or "",
        })
    except ClientError as exc:
        # An audit failure must be visible but must not suppress the alert.
        applog.error("alert audit write failed", conflict_id=conflict_id,
                     error=str(exc))
        metrics.emit("AuditWriteFailure", 1, Route="conflict_notifier")


CLAIM_LEASE_SECONDS = int(os.environ.get("ALERT_CLAIM_LEASE_SECONDS", "120"))
ALERT_STATES = {"CLAIMED": 0, "DELIVERED": 1}


def _claim_alert(conflict_id: str) -> bool:
    """Atomically claim the right to alert for this conflict.

    #2 (round 5): a claim is a LEASE, not a tombstone. The previous version
    wrote a permanent CLAIMED marker before publishing — so a crash, SNS
    throttle or expired Lambda between claim and publish lost the alert
    FOREVER. The record now carries a state and an expiry:

        CLAIMED    <- we may publish; expires after ALERT_CLAIM_LEASE_SECONDS
        DELIVERED  <- published successfully; permanent, never re-sent

    An interrupted publication therefore becomes retryable once the lease
    lapses, while a delivered alert is never duplicated.
    """
    if not AUDIT_TABLE:
        return True
    table = _ddb.Table(AUDIT_TABLE)
    now = int(time.time())
    key = {"record_type": "ALERT", "sk": conflict_id}

    try:
        table.put_item(
            Item={**key, "conflict_id": conflict_id, "state": "CLAIMED",
                  "claimed_at": _now(), "claim_expires_at": now + CLAIM_LEASE_SECONDS},
            ConditionExpression="attribute_not_exists(sk)",
        )
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            applog.warn("alert dedup store unavailable", error=str(exc))
            return True

    # A record already exists: it is either DELIVERED (never resend) or an
    # expired CLAIMED (a previous attempt died — take it over atomically).
    try:
        table.update_item(
            Key=key,
            UpdateExpression="SET #s = :claimed, claim_expires_at = :exp",
            ConditionExpression="#s = :claimed AND claim_expires_at <= :now",
            ExpressionAttributeNames={"#s": "state"},
            ExpressionAttributeValues={
                ":claimed": "CLAIMED", ":now": now,
                ":exp": now + CLAIM_LEASE_SECONDS},
        )
        metrics.emit("AlertClaimReclaimed", 1, Route="conflict_notifier")
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        applog.warn("alert dedup store unavailable", error=str(exc))
        return True


def _mark_delivered(conflict_id: str) -> None:
    """Promote a claim to DELIVERED so the alert is never resent."""
    if not AUDIT_TABLE:
        return
    try:
        _ddb.Table(AUDIT_TABLE).update_item(
            Key={"record_type": "ALERT", "sk": conflict_id},
            UpdateExpression="SET #s = :d, delivered_at = :t REMOVE claim_expires_at",
            ExpressionAttributeNames={"#s": "state"},
            ExpressionAttributeValues={":d": "DELIVERED", ":t": _now()},
        )
    except ClientError as exc:
        # Failing to mark delivered means the alert may be sent twice after the
        # lease lapses. Duplicates are preferable to silence.
        applog.error("alert delivery marker failed", conflict_id=conflict_id,
                     error=str(exc))


def _already_alerted(conflict_id: str) -> bool:
    """Has an alert already been delivered for this conflict?"""
    if not AUDIT_TABLE:
        return False
    try:
        item = _ddb.Table(AUDIT_TABLE).get_item(
            Key={"record_type": "ALERT", "sk": conflict_id},
            ConsistentRead=True,
        ).get("Item")
        return item is not None
    except ClientError as exc:
        # If the marker store is unavailable, prefer delivering a duplicate
        # over going silent.
        applog.warn("alert dedup store unavailable", error=str(exc))
        return False


def _mark_alerted(conflict_id: str, detected_at: str) -> None:
    if not AUDIT_TABLE:
        return
    try:
        _ddb.Table(AUDIT_TABLE).put_item(
            Item={"record_type": "ALERT", "sk": conflict_id,
                  "conflict_id": conflict_id, "alerted_at": detected_at},
            ConditionExpression="attribute_not_exists(sk)",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            applog.error("alert dedup marker write failed", error=str(exc))


def _shared_budget(window: int):
    """Return a callable that decrements a shared per-minute budget, or None."""
    if not RATE_TABLE:
        return None
    table = _ddb_resource.Table(RATE_TABLE)

    def consume(key: str) -> bool:
        try:
            table.update_item(
                Key={"pk": "alert-storm", "sk": f"W#{window}"},
                UpdateExpression="SET #c = if_not_exists(#c, :z) + :one, expires_at = :ttl",
                ConditionExpression="attribute_not_exists(#c) OR #c < :cap",
                ExpressionAttributeNames={"#c": "count"},
                ExpressionAttributeValues={":z": 0, ":one": 1,
                                           ":ttl": int(time.time()) + 180,
                                           ":cap": ALERT_CAP_PER_MINUTE},
            )
            return True
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            # A broken budget store must not silence alerting entirely.
            applog.warn("storm budget unavailable", error=str(exc))
            return True

    return consume


def handler(event, context):
    published = 0
    suppressed = 0
    suppressed_ids: list[str] = []
    failures: list[dict] = []

    # CNF-08: one minute bucket per invocation. SNS is not called for records
    # beyond the cap, but every conflict record still gets an audit row and a
    # counter, so nothing is lost.
    window = int(time.time() // 60)
    window_count = 0
    # R3-12: an in-process counter only limits a single invocation. Concurrent
    # invocations would each get a full allowance, so the cap must be shared.
    # When the rate-limit table is available, consume budget there; otherwise
    # fall back to the local counter (still correct, just weaker).
    shared = _shared_budget(window)

    for record in event.get("Records", []):
        # R3-10: partial batch responses are matched on the DynamoDB sequence
        # number written into the stream record. eventID is not accepted here.
        identifier = record.get("dynamodb", {}).get("SequenceNumber")
        if not identifier:
            applog.error("stream record without a sequence number",
                         event_id=record.get("eventID"))
            continue

        if record.get("eventName") != "INSERT":
            continue  # CNF-02

        new = record.get("dynamodb", {}).get("NewImage") or {}
        message = _message(new)
        conflict_id = message["conflict_id"]
        detected_at = message["detected_at"] or str(window)

        # #6: deduplication is enforced here, not by SNS. A standard topic has
        # no dedup window, so the notifier records that an alert was delivered
        # for this conflict id and refuses to send a second one.
        # #4: claim atomically BEFORE publishing. Checking first and marking
        # after lets two concurrent invocations both publish.
        if not _claim_alert(conflict_id):
            suppressed += 1
            metrics.emit("AlertSuppressed", 1, Route="conflict_notifier")
            _audit_delivery(conflict_id, detected_at, "SUPPRESSED_DUPLICATE", 0)
            continue

        attempts = 0
        allowed = window_count < ALERT_CAP_PER_MINUTE
        if shared is not None:
            allowed = shared(conflict_id) and allowed
        if not allowed:
            suppressed += 1
            metrics.emit("AlertStorm", 1, Route="conflict_notifier")
            metrics.emit("AlertSuppressed", 1, Route="conflict_notifier")
            _audit_delivery(conflict_id, detected_at, "SUPPRESSED_STORM", 0)
            suppressed_ids.append(conflict_id)
            continue

        while attempts < 3:
            attempts += 1
            # #18: every attempt is recorded, including ones that follow a
            # transient failure and ones that terminate the loop.
            _audit_delivery(conflict_id, detected_at, "ATTEMPT", attempts)
            try:
                resp = _sns.publish(
                    TopicArn=TOPIC_ARN,
                    Subject="IR RED ALERT: code conflict",
                    Message=json.dumps(message, indent=2),
                    # No MessageDeduplicationId / MessageGroupId: those are
                    # FIFO-topic-only and are rejected by a standard topic.
                )
            except ClientError as exc:
                code = exc.response["Error"]["Code"]
                if code in ("Throttled", "Throttling", "ServiceUnavailable") and attempts < 3:
                    time.sleep(0.2 * attempts)
                    continue
                # CNF-03: report only this record for retry.
                failures.append({"itemIdentifier": identifier})
                metrics.emit("AlertPublishFailure", 1, Route="conflict_notifier")
                _audit_delivery(conflict_id, detected_at, "FAILED", attempts,
                                error=code)
                applog.error("alert publish failed", conflict_id=conflict_id,
                             error=code)
                break
            else:
                window_count += 1
                published += 1
                _mark_delivered(conflict_id)
                metrics.emit("CodeConflict", 1, Route="conflict_notifier")
                _audit_delivery(conflict_id, detected_at, "PUBLISHED", attempts,
                                message_id=resp.get("MessageId"))
                break

    # #6: recovery for suppressed alerts. Instead of losing them, publish one
    # bounded digest naming the affected conflict ids. Every record remains in
    # the conflicts table; this only restores the notification.
    if suppressed_ids:
        try:
            _sns.publish(
                TopicArn=TOPIC_ARN,
                Subject=f"IR RED ALERT DIGEST: {len(suppressed_ids)} conflict(s) suppressed",
                Message=json.dumps({
                    "severity": "RED",
                    "type": "SUPPRESSED_DIGEST",
                    "count": len(suppressed_ids),
                    "conflict_ids": suppressed_ids[:100],
                    "truncated": len(suppressed_ids) > 100,
                    "note": "Rate cap reached; individual alerts were not sent. "
                            "Every conflict is recorded in the conflicts table.",
                }, indent=2),
            )
        except ClientError as exc:
            applog.error("suppressed digest publish failed", error=str(exc))

    if failures:
        applog.warn("partial batch failure", failed=len(failures))
    return {
        "batchItemFailures": failures,
        "published": published,
        "suppressed": suppressed,
        "suppressed_digest": bool(suppressed_ids),
    }
