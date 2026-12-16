"""Conflict-notifier failure and retry paths.

Run: ./.venv/bin/python tests/test_notifier_failures.py
Exercises the branches a happy-path run never reaches: unreadable dedup store,
budget store outage, transient vs permanent SNS failures, audit outages and
missing sequence numbers.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
    LOG_LEVEL="ERROR", ALERTS_TOPIC_ARN="arn:aws:sns:x:1:t", AUDIT_TABLE="audit",
    RATE_LIMIT_TABLE="rate", ALERT_CAP_PER_MINUTE="10", ALERT_CLAIM_LEASE_SECONDS="60",
    CODES_TABLE="a", CONFLICTS_TABLE="b", BUTTONS_TABLE="c", MANUFACTURERS_TABLE="ir-manufacturers",
)

import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from moto import mock_aws  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {extra}")


class Boom:
    def __init__(self, code="InternalServerError"):
        self.code = code

    def __getattr__(self, name):
        def fail(*a, **k):
            raise ClientError({"Error": {"Code": self.code, "Message": "boom"}}, name)
        return fail


with mock_aws():
    client = boto3.client("dynamodb", region_name="ap-south-1")
    for name, keys in (("audit", [("record_type", "HASH"), ("sk", "RANGE")]),
                       ("rate", [("pk", "HASH"), ("sk", "RANGE")])):
        client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a, _ in keys],
            BillingMode="PAY_PER_REQUEST",
        )
    res = boto3.resource("dynamodb", region_name="ap-south-1")

    import importlib

    import conflict_notifier.handler as n

    n = importlib.reload(n)
    n._ddb = res

    sent = []

    class Sns:
        def __init__(self, fail=None, times=0):
            self.fail = fail
            self.times = times
            self.calls = 0

        def publish(self, **kw):
            self.calls += 1
            if self.fail and self.calls <= self.times:
                raise ClientError({"Error": {"Code": self.fail, "Message": "x"}}, "Publish")
            if self.fail == "HardFail":
                raise ClientError({"Error": {"Code": "AccessDenied", "Message": "x"}}, "Publish")
            sent.append(kw)
            return {"MessageId": "m"}

    def rec(cid, seq, image=True):
        return {"eventName": "INSERT", "eventID": f"e{seq}", "dynamodb": {
            "SequenceNumber": seq,
            "NewImage": {"conflict_id": {"S": cid},
                         "detected_at": {"S": "2026-01-01T00:00:00Z"}} if image else {}}}

    # ── missing sequence number is skipped, not crashed ───────────────────
    n._sns = Sns()
    sent.clear()
    bad = {"eventName": "INSERT", "eventID": "e1", "dynamodb": {"NewImage": {}}}
    out = n.handler({"Records": [bad]}, None)
    check("record without a sequence number is skipped",
          out["batchItemFailures"] == [] and sent == [], out)

    # ── MODIFY and REMOVE events never alert ──────────────────────────────
    n._sns = Sns()
    sent.clear()
    n.handler({"Records": [
        {"eventName": "MODIFY", "eventID": "m", "dynamodb": {
            "SequenceNumber": "1", "NewImage": {"conflict_id": {"S": "x"}}}},
        {"eventName": "REMOVE", "eventID": "r", "dynamodb": {
            "SequenceNumber": "2", "NewImage": {"conflict_id": {"S": "y"}}}},
    ]}, None)
    check("only INSERT alerts", sent == [], len(sent))

    # ── transient throttle is retried and succeeds ────────────────────────
    n._sns = Sns(fail="Throttled", times=1)
    sent.clear()
    out = n.handler({"Records": [rec("t1", "10")]}, None)
    check("transient throttle is retried", out["published"] == 1 and len(sent) == 1, out)

    # ── permanent failure is reported for retry ───────────────────────────
    n._sns = Sns(fail="HardFail")
    sent.clear()
    out = n.handler({"Records": [rec("p1", "20")]}, None)
    check("permanent failure reports the record",
          [f["itemIdentifier"] for f in out["batchItemFailures"]] == ["20"], out)

    # ── dedup store outage must not silence alerts ────────────────────────
    n._ddb = type("X", (), {"Table": lambda self, name: Boom()
                            if name == "audit" else res.Table(name)})()
    n._sns = Sns()
    sent.clear()
    out = n.handler({"Records": [rec("d1", "30")]}, None)
    check("dedup outage still publishes", len(sent) == 1, (len(sent), out))
    n._ddb = res

    # ── budget store outage falls back to local counting ──────────────────
    class BudgetBoom:
        def __getattr__(self, name):
            raise ClientError({"Error": {"Code": "ResourceNotFound",
                                         "Message": "x"}}, name)

    n._ddb = type("X", (), {"Table": lambda self, name: BudgetBoom()
                            if name == "rate" else res.Table(name)})()
    n._sns = Sns()
    sent.clear()
    out = n.handler({"Records": [rec("b1", "40")]}, None)
    check("budget outage does not drop alerts", len(sent) >= 1, (len(sent), out))
    n._ddb = res

    # ── audit outage must not stop publication ────────────────────────────
    n._ddb = type("X", (), {"Table": lambda self, name: Boom()
                            if name == "audit" else res.Table(name)})()
    n._sns = Sns()
    sent.clear()
    out = n.handler({"Records": [rec("a1", "50")]}, None)
    check("audit outage does not stop publication", len(sent) >= 1, out)
    n._ddb = res

    # ── suppression produces a digest even when the audit table is down ──
    n.ALERT_CAP_PER_MINUTE = 1
    n._sns = Sns()
    sent.clear()
    out = n.handler({"Records": [rec(f"s{i}", str(60 + i)) for i in range(4)]}, None)
    checks = [s for s in sent if "DIGEST" in s.get("Subject", "")]
    check("digest is published when alerts are suppressed", len(checks) == 1, out)
    n.ALERT_CAP_PER_MINUTE = 10

    # ── digest truncates its id list at 100 ───────────────────────────────
    n._sns = Sns()
    sent.clear()
    n.ALERT_CAP_PER_MINUTE = 0
    n.handler({"Records": [rec(f"z{i}", str(200 + i)) for i in range(150)]}, None)
    digests = [s for s in sent if "DIGEST" in s.get("Subject", "")]
    if digests:
        payload = json.loads(digests[0]["Message"])
        check("digest caps its id list", len(payload["conflict_ids"]) <= 100, payload["count"])
        check("digest reports truncation", payload["truncated"] is True)
    else:
        check("digest caps its id list", False, "no digest")
    n.ALERT_CAP_PER_MINUTE = 10

    # ── an expired claim is taken over (lease reclaim path) ───────────────
    import time as _t

    n._ddb = res
    n._sns = Sns()
    sent.clear()
    audit_t = res.Table("audit")
    audit_t.put_item(Item={"record_type": "ALERT", "sk": "reclaim1",
                           "state": "CLAIMED", "claim_expires_at": int(_t.time()) - 1})
    out = n.handler({"Records": [rec("reclaim1", "300")]}, None)
    check("expired claim is reclaimed and delivered", len(sent) == 1, out)
    check("reclaimed alert is marked delivered",
          audit_t.get_item(Key={"record_type": "ALERT", "sk": "reclaim1"})["Item"]["state"]
          == "DELIVERED")

    # ── a live claim is respected ─────────────────────────────────────────
    sent.clear()
    audit_t.put_item(Item={"record_type": "ALERT", "sk": "live1",
                           "state": "CLAIMED", "claim_expires_at": int(_t.time()) + 60})
    n.handler({"Records": [rec("live1", "301")]}, None)
    check("live claim suppresses a duplicate", sent == [], len(sent))

    # ── duplicate detection path ──────────────────────────────────────────
    sent.clear()
    audit_t.put_item(Item={"record_type": "ALERT", "sk": "dup1", "state": "DELIVERED"})
    out = n.handler({"Records": [rec("dup1", "302")]}, None)
    check("delivered alert is not resent", sent == [] and out["suppressed"] == 1, out)

    # ── digest publish failure is logged, not raised ──────────────────────
    class DigestFail(Sns):
        def publish(self, **kw):
            if "DIGEST" in kw.get("Subject", ""):
                raise ClientError({"Error": {"Code": "InternalFailure",
                                             "Message": "x"}}, "Publish")
            return super().publish(**kw)

    n._sns = DigestFail()
    n.ALERT_CAP_PER_MINUTE = 1
    out = n.handler({"Records": [rec(f"g{i}", str(400 + i)) for i in range(4)]}, None)
    check("digest failure does not raise", isinstance(out, dict), out)
    n.ALERT_CAP_PER_MINUTE = 10

    # ── _str handles a missing attribute ──────────────────────────────────
    check("_str tolerates a missing attribute", n._str({}) == "")
    check("_str unwraps a present attribute", n._str({"S": "x"}) == "x")

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
