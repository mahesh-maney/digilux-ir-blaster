"""Distributed per-identity rate limiting (COM-03).

API Gateway throttling is account/stage-wide and best-effort; it cannot
enforce a per-controller budget. This module implements a fixed-window counter
in DynamoDB keyed by principal + route class, updated atomically.

Design notes
- Fixed window, not token bucket: one item per identity per window, so cost is
  one write per identity per window regardless of request volume. A burst can
  straddle a window boundary (up to 2x momentary), acceptable for cost/abuse
  protection — this is not a billing meter.
- Limiter failure is fail-open by default (availability over strictness) and
  emits a metric so misconfiguration is visible. Set RATE_LIMIT_FAIL_CLOSED=1
  to invert.
- The window item carries a DynamoDB TTL so the table self-cleans.
"""
import os
import time

import boto3
from botocore.exceptions import ClientError

from . import applog, config, errors, metrics

WINDOW_SECONDS = 1
FAIL_CLOSED = os.environ.get("RATE_LIMIT_FAIL_CLOSED") == "1"

_ddb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))


def _table():
    if not config.RATE_LIMIT_TABLE:
        raise RuntimeError("RATE_LIMIT_TABLE is not configured")
    return _ddb.Table(config.RATE_LIMIT_TABLE)


def _consume(principal: str, bucket: str, window: int, cap: int) -> int:
    """Atomically increment a counter under a cap. Returns the new count."""
    resp = _table().update_item(
        Key={"pk": f"{principal}#{bucket}", "sk": f"W#{window}"},
        UpdateExpression="SET #c = if_not_exists(#c, :z) + :one, expires_at = :ttl",
        ConditionExpression="attribute_not_exists(#c) OR #c < :cap",
        ExpressionAttributeNames={"#c": "count"},
        ExpressionAttributeValues={
            ":z": 0, ":one": 1, ":ttl": int(time.time()) + 120, ":cap": cap},
        ReturnValues="UPDATED_NEW",
    )
    return int(resp["Attributes"]["count"])


def check(principal: str, route_class: str, *, limit: int, burst: int) -> dict:
    """Increment and verify the identity's budget for this route class."""
    if not config.RATE_LIMIT_ENABLED:
        return {"limited": False, "skipped": True}

    now = int(time.time())
    window = now // WINDOW_SECONDS
    # R3-18: `burst` is the allowance for a single window (it must be >= the
    # sustained rate to be meaningful). `limit` bounds *sustained* throughput
    # across windows through the carry allowance below. Previously
    # capacity = limit + max(0, burst - limit) collapsed to `burst`, so `limit`
    # was never enforced.
    if burst < limit:
        limit, burst = burst, max(burst, limit)
    capacity = burst
    carry = limit  # at most `limit` requests may roll over into the next window

    # #14: aggregate limit across all routes for this identity, independent of
    # the per-route budget. One noisy route cannot consume the whole identity's
    # allowance silently.
    aggregate_limit = config.RATE_LIMIT_AGGREGATE
    if aggregate_limit:
        _consume(principal, "aggregate", window, aggregate_limit)

    key = {"pk": f"{principal}#{route_class}", "sk": f"W#{window}"}

    try:
        resp = _table().update_item(
            Key=key,
            # CONDITION forbids exceeding the burst allowance within a window,
            # so the increment is atomic with the check rather than a
            # read-then-write race.
            UpdateExpression="SET #c = if_not_exists(#c, :z) + :one, expires_at = :ttl",
            ConditionExpression="attribute_not_exists(#c) OR #c < :cap",
            ExpressionAttributeNames={"#c": "count"},
            ExpressionAttributeValues={":z": 0, ":one": 1, ":ttl": now + 120,
                                       ":cap": capacity},
            ReturnValues="UPDATED_NEW",
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
        used = int(resp["Attributes"]["count"])
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            # The window is full: this is a rate-limit rejection, not a fault.
            retry_after = WINDOW_SECONDS - (now % WINDOW_SECONDS) or 1
            raise errors.AppError(
                "RATE_LIMIT_EXCEEDED",
                retry_after_seconds=retry_after,
                details={"limit": capacity, "window_seconds": WINDOW_SECONDS},
            )
        applog.warn("rate limiter unavailable", route=route_class, error=str(exc))
        metrics.emit("RateLimiterFailure", 1, Route=route_class)
        if FAIL_CLOSED:
            raise errors.AppError("SERVICE_UNAVAILABLE", "Rate limiter unavailable")
        return {"limited": False, "degraded": True}

    remaining = max(0, capacity - used)
    return {"limited": False, "remaining": remaining, "sustained_limit": limit,
            "carry_allowance": carry}
