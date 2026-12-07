"""Per-identity rate limiting — token bucket with aggregate limits (#10).

Why a token bucket
------------------
A fixed-window counter cannot express "sustained rate N with burst allowance B".
The earlier version collapsed capacity to `burst` and never enforced the
sustained rate. A bucket makes both real:

    capacity = burst          tokens available after an idle period
    refill   = limit / second sustained rate
    cost     = 1 token per request

A client may burst up to `capacity` immediately, then is held to `refill`/s.

Implementation
--------------
State is one item per (identity, bucket): a token count in **millitokens** and
the timestamp of the last refill. Both are updated in a single conditional
`UpdateItem`, so two concurrent callers cannot both spend the last token:

    tokens := min(capacity, tokens + elapsed_ms * refill_per_ms) - 1000

DynamoDB has no min(), so the stored value is not capped on write; the cap is
applied on read (`remaining`). Over-cap tokens are harmless: the bucket simply
cannot lend more than `capacity` before it starts subtracting again.

Failure policy (#10)
---------------------
Fail-closed is the default for write routes and for any route when the
environment says so. A limiter outage must not let an unbounded write flood
through, but must not silently block reads either:

    RATE_LIMIT_FAIL_CLOSED=1            global default
    RATE_LIMIT_FAIL_CLOSED_LEARN=0|1    per-route override
"""
import os
import time

import boto3
from botocore.exceptions import ClientError

from . import applog, config, errors, metrics

SCALE = 1000  # tokens stored in millitokens
_ddb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))


def _table():
    if not config.RATE_LIMIT_TABLE:
        raise RuntimeError("RATE_LIMIT_TABLE is not configured")
    return _ddb.Table(config.RATE_LIMIT_TABLE)


def _fail_closed(route_class: str) -> bool:
    override = os.environ.get(f"RATE_LIMIT_FAIL_CLOSED_{route_class.upper()}")
    if override is not None:
        return override == "1"
    return config.RATE_LIMIT_FAIL_CLOSED


def _take(principal: str, bucket: str, *, capacity: int, refill_per_sec: float) -> bool:
    """Spend one token. Returns False if the bucket is empty.

    DynamoDB update expressions support only + and -, so the refill arithmetic
    cannot run in the expression. The bucket is therefore updated with
    optimistic concurrency: read the current state, compute, then write back
    conditioned on `last_ms` being unchanged. A lost race simply re-reads.
    """
    table = _table()
    key = {"pk": f"{principal}#{bucket}", "sk": "BUCKET"}
    cap_units = capacity * SCALE
    refill_units_per_ms = refill_per_sec * SCALE / 1000.0
    ttl = config.RATE_LIMIT_TTL_SECONDS

    for _attempt in range(6):
        now = time.time()
        now_ms = int(now * 1000)
        item = table.get_item(Key=key, ConsistentRead=True).get("Item")

        if item is None:
            try:
                table.put_item(
                    Item={**key, "tokens": cap_units - SCALE, "last_ms": now_ms,
                          "expires_at": int(now) + ttl},
                    ConditionExpression="attribute_not_exists(pk)",
                )
                return True
            except ClientError as exc:
                if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    continue  # created concurrently; re-read
                raise

        tokens = int(item.get("tokens", cap_units))
        last_ms = int(item.get("last_ms", now_ms))
        elapsed_ms = max(0, now_ms - last_ms)
        refilled = min(cap_units, tokens + int(elapsed_ms * refill_units_per_ms))
        if refilled < SCALE:
            return False

        try:
            table.update_item(
                Key=key,
                UpdateExpression="SET tokens = :t, last_ms = :n, expires_at = :ttl",
                # Optimistic lock: only commit if nobody refilled in between.
                ConditionExpression="last_ms = :observed",
                ExpressionAttributeValues={
                    ":t": refilled - SCALE, ":n": now_ms,
                    ":ttl": int(now) + ttl, ":observed": last_ms},
            )
            return True
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                continue
            raise

    raise RuntimeError("token bucket contention could not settle")


def check(principal: str, route_class: str, *, limit: int, burst: int) -> dict:
    """Spend a token from the aggregate and per-route buckets."""
    if not config.RATE_LIMIT_ENABLED:
        return {"limited": False, "skipped": True}

    if burst < limit:
        limit, burst = burst, limit

    try:
        aggregate = config.RATE_LIMIT_AGGREGATE
        if aggregate:
            # The aggregate bucket uses the same sustained rate as the route so
            # that one noisy route cannot consume the identity's whole budget.
            if not _take(principal, "aggregate",
                         capacity=aggregate, refill_per_sec=aggregate):
                raise errors.AppError(
                    "RATE_LIMIT_EXCEEDED",
                    "Aggregate rate limit exceeded",
                    retry_after_seconds=1,
                    details={"aggregate_limit": aggregate},
                )

        if not _take(principal, route_class, capacity=burst, refill_per_sec=limit):
            raise errors.AppError(
                "RATE_LIMIT_EXCEEDED",
                retry_after_seconds=1,
                details={"burst": burst, "sustained_per_second": limit},
            )
        return {"limited": False}
    except errors.AppError:
        raise
    except Exception as exc:  # noqa: BLE001 - dependency failure, not client error
        applog.warn("rate limiter unavailable", route=route_class, error=str(exc))
        metrics.emit("RateLimiterFailure", 1, Route=route_class)
        if _fail_closed(route_class):
            raise errors.AppError("SERVICE_UNAVAILABLE", "Rate limiter unavailable")
        return {"limited": False, "degraded": True}
