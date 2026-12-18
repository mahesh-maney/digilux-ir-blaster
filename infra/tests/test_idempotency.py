"""Tests for durable idempotency state transitions (idempotency.py).

Run: ./.venv/bin/python tests/test_idempotency.py
"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
    LOG_LEVEL="ERROR", CODES_TABLE="a", CONFLICTS_TABLE="b", BUTTONS_TABLE="c", MANUFACTURERS_TABLE="ir-manufacturers",
    IDEMPOTENCY_TABLE="idem", IDEMPOTENCY_LEASE_SECONDS="60", IDEMPOTENCY_TTL_SECONDS="3600",
)

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {extra}")


def code_of(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "code", type(exc).__name__)
    return None


with mock_aws():
    boto3.client("dynamodb", region_name="ap-south-1").create_table(
        TableName="idem",
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                   {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                              {"AttributeName": "sk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    import importlib

    import ir_shared.config as config
    import ir_shared.idempotency as idem

    idem = importlib.reload(idem)
    idem._ddb = boto3.resource("dynamodb", region_name="ap-south-1")
    config.IDEMPOTENCY_TABLE = "idem"

    P, R, K = "ctrl-1", "learn", "key-000001"
    FP = idem.fingerprint({"a": 1})
    FP2 = idem.fingerprint({"a": 2})

    # ── first claim ────────────────────────────────────────────────────────
    first = idem.claim(P, R, K, FP)
    check("first claim is NEW", first["state"] == "NEW", first)

    # ── duplicate while in progress (lease live) ───────────────────────────
    check("concurrent duplicate is refused",
          code_of(lambda: idem.claim(P, R, K, FP)) == "SERVICE_UNAVAILABLE")

    # ── different payload with the same key ────────────────────────────────
    check("key reuse with different payload is a conflict",
          code_of(lambda: idem.claim(P, R, K, FP2)) == "IDEMPOTENCY_KEY_CONFLICT")

    # ── completion and replay ──────────────────────────────────────────────
    idem.complete(P, R, K, {"status": 201, "code": "IR_CODE_INSERTED"})
    replay = idem.claim(P, R, K, FP)
    check("completed request replays", replay["state"] == "REPLAY", replay)
    check("replayed outcome is preserved",
          replay["outcome"]["status"] == 201, replay["outcome"])

    # ── replay does not mutate state ───────────────────────────────────────
    again = idem.claim(P, R, K, FP)
    check("replay is stable across retries", again["outcome"] == replay["outcome"])

    # ── FAILED recovery (concurrency-safe) ─────────────────────────────────
    K2 = "key-000002"
    idem.claim(P, R, K2, FP)
    idem.fail(P, R, K2)
    recovered = idem.claim(P, R, K2, FP)
    check("FAILED claim can be retried", recovered["state"] == "NEW", recovered)
    # After recovery the claim is IN_PROGRESS again.
    check("recovered claim is in progress",
          code_of(lambda: idem.claim(P, R, K2, FP)) == "SERVICE_UNAVAILABLE")

    # Two retries of a FAILED claim: only one may win.
    K3 = "key-000003"
    idem.claim(P, R, K3, FP)
    idem.fail(P, R, K3)
    first_win = idem.claim(P, R, K3, FP)
    check("first FAILED recovery wins", first_win["state"] == "NEW")
    check("second FAILED recovery is refused",
          code_of(lambda: idem.claim(P, R, K3, FP)) == "SERVICE_UNAVAILABLE")

    # ── FAILED with a different payload is still a conflict ────────────────
    K4 = "key-000004"
    idem.claim(P, R, K4, FP)
    idem.fail(P, R, K4)
    check("FAILED claim with different payload conflicts",
          code_of(lambda: idem.claim(P, R, K4, FP2)) == "IDEMPOTENCY_KEY_CONFLICT")

    # ── lease expiry reclaims an abandoned IN_PROGRESS claim ───────────────
    K5 = "key-000005"
    idem.claim(P, R, K5, FP)
    table = boto3.resource("dynamodb", region_name="ap-south-1").Table("idem")
    key = idem._key(P, R, K5)
    table.update_item(
        Key=key,
        UpdateExpression="SET lease_expires_at = :past",
        ExpressionAttributeValues={":past": int(time.time()) - 1},
    )
    reclaimed = idem.claim(P, R, K5, FP)
    check("expired lease is reclaimed", reclaimed["state"] == "NEW", reclaimed)

    # ── a live lease is not stolen ─────────────────────────────────────────
    K6 = "key-000006"
    idem.claim(P, R, K6, FP)
    check("live lease is not reclaimed",
          code_of(lambda: idem.claim(P, R, K6, FP)) == "SERVICE_UNAVAILABLE")

    # ── scoping ────────────────────────────────────────────────────────────
    other = idem.claim("ctrl-2", R, K, FP)
    check("idempotency is scoped per principal", other["state"] == "NEW")
    other_route = idem.claim(P, "catalog", K, FP)
    check("idempotency is scoped per route", other_route["state"] == "NEW")

    # ── completion_item shape ──────────────────────────────────────────────
    item = idem.completion_item(P, R, "key-000099", {"status": 200}, FP)
    check("completion item is COMPLETE", item["status"] == "COMPLETE")
    check("completion item carries a TTL", "expires_at" in item)
    check("completion item stores the outcome", "outcome" in item)
    # A completion Put replaces the claimed item, so it MUST carry the
    # fingerprint or every later retry becomes a spurious 409.
    check("completion item preserves the fingerprint", item["fingerprint"] == FP)

    # ── an unexpected state is a retryable fault, not silent success ───────
    key7 = idem._key(P, R, "key-000007")
    table.put_item(Item={**key7, "status": "WAT", "fingerprint": FP,
                         "expires_at": int(time.time()) + 3600})
    check("unknown status is a service fault",
          code_of(lambda: idem.claim(P, R, "key-000007", FP)) == "SERVICE_UNAVAILABLE")

    # ── missing configuration fails loudly ─────────────────────────────────
    config.IDEMPOTENCY_TABLE = ""
    check("missing table raises a deployment fault",
          code_of(lambda: idem.claim(P, R, "key-000008", FP)) == "RuntimeError")
    config.IDEMPOTENCY_TABLE = "idem"

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
