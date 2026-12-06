"""Durable idempotency (LRN-05, LRN-06, LRN-07, LRN-08, LRN-17).

Protocol, per (principal, route, Idempotency-Key):

  1. CLAIM   conditional PutItem, attribute_not_exists — status IN_PROGRESS,
             carrying a payload fingerprint.
  2. MUTATE  run the business operation exactly once.
  3. COMPLETE update the record with the outcome (HTTP status, app code, body)
             so a replay returns the original result without re-mutating.

Replay handling:
  - COMPLETE + same fingerprint  -> return the stored outcome (no mutation)
  - COMPLETE + different payload -> 409 IDEMPOTENCY_KEY_CONFLICT
  - IN_PROGRESS                  -> 409, retryable (concurrent duplicate)
  - FAILED                       -> the mutation did not complete; a retry is
                                   allowed to claim again

Keys are hashed before storage, so key length/charset cannot affect the key
space; the raw key is validated separately (LRN-17). Records expire after
IDEMPOTENCY_TTL_SECONDS via DynamoDB TTL.
"""
import hashlib
import json
import os
import time

import boto3
from botocore.exceptions import ClientError

from . import config, errors, metrics

TTL_SECONDS = int(os.environ.get("IDEMPOTENCY_TTL_SECONDS", "86400"))
# R3-05: how long a claim may block retries before it is considered abandoned.
LEASE_SECONDS = int(os.environ.get("IDEMPOTENCY_LEASE_SECONDS", "15"))
_ddb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))


def _table():
    if not config.IDEMPOTENCY_TABLE:
        raise RuntimeError("IDEMPOTENCY_TABLE is not configured")
    return _ddb.Table(config.IDEMPOTENCY_TABLE)


def fingerprint(payload) -> str:
    """Stable hash of the semantically significant request fields."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _key(principal: str, route: str, idem_key: str) -> dict:
    digest = hashlib.sha256(idem_key.encode("utf-8")).hexdigest()
    return {"pk": f"{principal}#{route}", "sk": f"IDEM#{digest}"}


def claim(principal: str, route: str, idem_key: str, payload_fingerprint: str) -> dict:
    """Return {'state': 'NEW'} or {'state': 'REPLAY', 'outcome': {...}}.

    Raises IDEMPOTENCY_KEY_CONFLICT / SERVICE_UNAVAILABLE as appropriate.
    """
    key = _key(principal, route, idem_key)
    now = int(time.time())

    try:
        _table().put_item(
            Item={
                **key,
                "status": "IN_PROGRESS",
                "fingerprint": payload_fingerprint,
                "created_at": now,
                "lease_expires_at": now + LEASE_SECONDS,
                "expires_at": now + TTL_SECONDS,
            },
            ConditionExpression="attribute_not_exists(pk)",
        )
        return {"state": "NEW"}
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise errors.AppError("SERVICE_UNAVAILABLE", "Idempotency store unavailable")

    existing = _table().get_item(Key=key, ConsistentRead=True).get("Item")
    if not existing:
        # Expired between the conditional put and this read; treat as new.
        return {"state": "NEW"}

    if existing.get("fingerprint") != payload_fingerprint:
        raise errors.AppError(
            "IDEMPOTENCY_KEY_CONFLICT",
            details={"reason": "payload differs from the original request"},
        )

    status = existing.get("status")
    if status == "COMPLETE":
        return {"state": "REPLAY",
                "outcome": json.loads(existing.get("outcome", "{}"))}

    if status == "IN_PROGRESS":
        # R3-05: a claim is a LEASE. If the process that claimed it died (timeout,
        # cold-stop, OOM) the row would otherwise block every retry forever.
        # A crashed claim must be reclaimable after the lease, otherwise one
        # Lambda timeout permanently poisons that idempotency key.
        lease = int(existing.get("lease_expires_at") or 0)
        if lease and lease > int(time.time()):
            raise errors.AppError(
                "SERVICE_UNAVAILABLE",
                "An identical request is still being processed",
                retry_after_seconds=max(1, lease - int(time.time())),
            )
        # Lease expired: take it over atomically so only one retry proceeds.
        try:
            _table().update_item(
                Key=key,
                UpdateExpression="SET lease_expires_at = :l, fingerprint = :f",
                # #3: reclaim only an IN_PROGRESS claim whose lease has actually
                # expired AND whose fingerprint matches. Without the fingerprint
                # condition two different payloads could each reclaim the same
                # key and both proceed, defeating deduplication.
                ConditionExpression="#s = :inprog AND lease_expires_at <= :now AND fingerprint = :f",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":l": int(time.time()) + LEASE_SECONDS,
                    ":f": payload_fingerprint,
                    ":now": int(time.time()),
                    ":inprog": "IN_PROGRESS",
                },
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise errors.AppError(
                    "SERVICE_UNAVAILABLE",
                    "An identical request is being processed",
                    retry_after_seconds=1,
                )
            raise
        metrics.emit("IdempotencyReclaimed", 1, Route=route)
        return {"state": "NEW"}
    if status == "FAILED":
        # #1 (round 5): FAILED recovery must be concurrency-safe. Two retries
        # arriving together would both read FAILED and both proceed, mutating
        # twice. Reclaim with a condition that only one can win.
        try:
            _table().update_item(
                Key=key,
                UpdateExpression="SET #s = :inprog, lease_expires_at = :l",
                ConditionExpression="#s = :failed AND fingerprint = :f",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":inprog": "IN_PROGRESS",
                    ":failed": "FAILED",
                    ":f": payload_fingerprint,
                    ":l": int(time.time()) + LEASE_SECONDS,
                },
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise errors.AppError(
                    "SERVICE_UNAVAILABLE",
                    "A retry of this request is already in progress",
                    retry_after_seconds=1,
                )
            raise
        metrics.emit("IdempotencyReclaimed", 1, Route=route)
        return {"state": "NEW"}

    # Any other state is a corrupted record; treat it as a retryable fault
    # rather than silently treating it as new.
    raise errors.AppError("SERVICE_UNAVAILABLE",
                          "Idempotency record is in an unexpected state")


def completion_item(principal: str, route: str, idem_key: str,
                    outcome: dict, payload_fingerprint: str) -> dict:
    """The full record to write when a request completes (#3).

    This is a Put, so it REPLACES the item claimed earlier. It must therefore
    carry `fingerprint`: without it the next retry compares None against the
    request fingerprint and reports IDEMPOTENCY_KEY_CONFLICT — turning every
    legitimate replay into a 409.
    """
    key = _key(principal, route, idem_key)
    now = int(time.time())
    return {
        **key,
        "status": "COMPLETE",
        "fingerprint": payload_fingerprint,
        "outcome": json.dumps(outcome, default=str),
        "created_at": now,
        "completed_at": now,
        "expires_at": now + TTL_SECONDS,
    }


def complete(principal: str, route: str, idem_key: str, outcome: dict) -> None:
    key = _key(principal, route, idem_key)
    try:
        _table().update_item(
            Key=key,
            UpdateExpression="SET #s = :s, outcome = :o, completed_at = :t",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":s": "COMPLETE",
                ":o": json.dumps(outcome, default=str),
                ":t": int(time.time()),
            },
        )
    except ClientError:
        # Losing the completion marker degrades a replay to a duplicate-safe
        # 409 rather than corrupting data; the mutation already succeeded.
        from . import applog

        applog.error("idempotency completion failed", route=route)


def fail(principal: str, route: str, idem_key: str) -> None:
    """Mark the claim FAILED so a legitimate retry is not locked out."""
    key = _key(principal, route, idem_key)
    try:
        _table().update_item(
            Key=key,
            UpdateExpression="SET #s = :s, lease_expires_at = :zero",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": "FAILED", ":zero": 0},
        )
    except ClientError:
        from . import applog

        applog.warn("idempotency failure marker could not be written", route=route)
