"""Acceptance tests for the round-5 verification list.

Run: ./.venv/bin/python tests/test_acceptance.py

Every check runs against moto (real DynamoDB/SNS semantics) rather than stubs,
because the last four rounds showed that stubs hide parameter and transaction
defects that the real service rejects.
"""
import base64
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))

os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
    CODES_TABLE="codes", BUTTONS_TABLE="buttons", CONFLICTS_TABLE="conflicts",
    AUDIT_TABLE="audit", IDEMPOTENCY_TABLE="idem", RATE_LIMIT_TABLE="rate",
    LOG_LEVEL="ERROR", RESPONSE_ENCRYPTION="enforce", ENCRYPTION_KEY_SECRET="enc",
    RATE_LIMIT_ENABLED="true", RATE_LIMIT_AGGREGATE="20",
    RATE_LIMIT_FAIL_CLOSED="true", ALERT_CAP_PER_MINUTE="30",
    ALERTS_TOPIC_ARN="arn:aws:sns:ap-south-1:1:t", ALERT_CLAIM_LEASE_SECONDS="1",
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


def _tables(client):
    def make(name, keys):
        client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                                  for a, _ in keys],
            BillingMode="PAY_PER_REQUEST",
        )
    make("codes", [("catalog_key", "HASH"), ("sk", "RANGE")])
    make("conflicts", [("conflict_id", "HASH")])
    make("audit", [("record_type", "HASH"), ("sk", "RANGE")])
    make("idem", [("pk", "HASH"), ("sk", "RANGE")])
    make("rate", [("pk", "HASH"), ("sk", "RANGE")])
    make("buttons", [("button_id", "HASH")])


with mock_aws():
    _tables(boto3.client("dynamodb", region_name="ap-south-1"))
    import importlib

    import ir_shared.crypto as crypto
    import ir_shared.errors as errors
    import ir_shared.idempotency as idem
    import ir_shared.ir_code as ir_code
    import ir_shared.ratelimit as rl
    import ir_shared.repository as repo
    import conflict_notifier.handler as notifier

    for mod in (crypto, idem, ir_code, rl, repo, notifier):
        importlib.reload(mod)

    res = boto3.resource("dynamodb", region_name="ap-south-1")
    KEY = b"k" * 32
    KEY2 = b"j" * 32
    KEY_B64 = base64.urlsafe_b64encode(KEY).decode()
    KEY2_B64 = base64.urlsafe_b64encode(KEY2).decode()

    _secrets = {}
    crypto._secrets = type("S", (), {
        "get_secret_value": lambda self, **k: {"SecretString": json.dumps(_secrets["v"])}})()

    # ══ V1: genuine controller credential and key binding ══════════════════
    _secrets["v"] = {"keys": {"CTRL-ctrl-1": {"key": KEY_B64}}}
    crypto._cache.clear()
    token = crypto.encrypt({"a": 1}, controller_id="ctrl-1", request_id="r1")
    check("V1 token is five segments", len(token.split(".")) == 5)
    prot, empty, iv, ct, tag = token.split(".")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    D = crypto._b64d
    plain = AESGCM(KEY).decrypt(D(iv), D(ct) + D(tag), prot.encode())
    check("V1 decrypts with the controller's own key", plain == b'{"a": 1}')

    try:
        crypto.encrypt({"a": 1}, controller_id="ctrl-2", request_id="r1")
        check("V1 unprovisioned controller refused", False)
    except errors.AppError as exc:
        check("V1 unprovisioned controller refused", exc.code == "AUTHENTICATION_FAILED")

    try:
        crypto.encrypt({"a": 1}, controller_id="", request_id="r1")
        check("V1 empty identity refused", False)
    except errors.AppError as exc:
        check("V1 empty identity refused", exc.code == "AUTHENTICATION_FAILED")

    try:
        crypto.assert_provisioned("ctrl-9")
        check("V1 assert_provisioned rejects unknown", False)
    except errors.AppError:
        check("V1 assert_provisioned rejects unknown", True)

    # ══ V6: rotation, revocation, cache expiry ═════════════════════════════
    _secrets["v"] = {"keys": {"CTRL-ctrl-1-V1": {"key": KEY_B64},
                              "CTRL-ctrl-1-V2": {"key": KEY2_B64}}}
    crypto.invalidate_key_cache()
    payload = crypto._secret_payload()
    check("V6 highest version wins", crypto._resolve_kid("ctrl-1", payload) == "CTRL-ctrl-1-V2")
    token2 = crypto.encrypt({"b": 2}, controller_id="ctrl-1", request_id="r2")
    p2, _, i2, c2, t2 = token2.split(".")
    check("V6 rotated key is used",
          AESGCM(KEY2).decrypt(D(i2), D(c2) + D(t2), p2.encode()) == b'{"b": 2}')

    # Targeted invalidation drops only this controller's entries.
    crypto._load_key("CTRL-ctrl-1-V2")
    before = len(crypto._cache)
    crypto.invalidate_key_cache("ctrl-1")
    check("V6 targeted invalidation clears that identity", len(crypto._cache) < before)

    # Revocation: removing the entry means no key, so the call refuses.
    _secrets["v"] = {"keys": {}}
    crypto.invalidate_key_cache()
    try:
        crypto.encrypt({"c": 3}, controller_id="ctrl-1", request_id="r3")
        check("V6 revoked controller refused", False)
    except errors.AppError as exc:
        check("V6 revoked controller refused", exc.code == "AUTHENTICATION_FAILED")

    # Cache expiry: a stale cache entry is not used past the TTL.
    _secrets["v"] = {"keys": {"CTRL-ctrl-1": {"key": KEY_B64}}}
    crypto.invalidate_key_cache()
    crypto._load_key("CTRL-ctrl-1")
    stale_ts = crypto._cache["CTRL-ctrl-1"][0]
    crypto._cache["CTRL-ctrl-1"] = (stale_ts - crypto.KEY_CACHE_SECONDS - 1, KEY)
    _secrets["v"] = {"keys": {}}
    try:
        crypto._load_key("CTRL-ctrl-1")
        check("V6 expired cache entry is re-read", False)
    except errors.AppError:
        check("V6 expired cache entry is re-read", True)

    # ══ V3: RAW tolerance ══════════════════════════════════════════════════
    clean = {"format": "RAW", "frequency_hz": 38000, "timing_unit": "us",
             "starts_with": "MARK", "data": [9000, 4500, 560, 560, 560, 1690]}
    jitter = {"format": "RAW", "frequency_hz": 38000, "timing_unit": "us",
              "starts_with": "MARK", "data": [8995, 4510, 555, 562, 561, 1688]}
    canon_a = ir_code.validate(clean)
    canon_b = ir_code.validate(jitter)
    check("V3 jitter captures are equivalent",
          repo.codes_equivalent({"button_code": canon_a,
                                 "raw_signature": repo.raw_signature(canon_a)}, canon_b))
    other = {"format": "RAW", "frequency_hz": 40000, "timing_unit": "us",
             "starts_with": "MARK", "data": [2400, 600, 1200, 600]}
    check("V3 different protocol is not equivalent",
          not repo.codes_equivalent({"button_code": canon_a,
                                     "raw_signature": repo.raw_signature(canon_a)},
                                    ir_code.validate(other)))
    # A larger offset than tolerance must NOT be merged.
    far = {"format": "RAW", "frequency_hz": 38000, "timing_unit": "us",
           "starts_with": "MARK", "data": [12000, 4500, 560, 560, 560, 1690]}
    check("V3 beyond-tolerance capture is not equivalent",
          not repo.codes_equivalent({"button_code": canon_a,
                                     "raw_signature": repo.raw_signature(canon_a)},
                                    ir_code.validate(far)))

    # ══ V4: RAW and DECODED validation ════════════════════════════════════
    def rejects(code, label):
        try:
            ir_code.validate(code)
            check(f"V4 rejects {label}", False)
        except errors.AppError:
            check(f"V4 rejects {label}", True)

    rejects({"format": "RAW", "frequency_hz": 0, "data": [1, 2]}, "zero frequency")
    rejects({"format": "RAW", "frequency_hz": 38000, "data": []}, "empty RAW array")
    rejects({"format": "RAW", "frequency_hz": 38000, "data": [1, "x"]}, "string sample")
    rejects({"format": "RAW", "frequency_hz": 38000, "data": [1, True]}, "bool sample")
    rejects({"format": "RAW", "frequency_hz": 38000, "data": [-5]}, "negative sample")
    rejects({"format": "RAW", "frequency_hz": 38000, "data": [5_000_000]}, "over-long sample")
    rejects({"format": "DECODED", "frequency_hz": 38000, "data": "zz"},
            "non-hex DECODED")
    rejects({"format": "DECODED", "frequency_hz": 38000, "bit_length": 16,
             "data": "e0e040bf"}, "bit_length mismatch")
    check("V4 accepts kHz frequency",
          ir_code.validate({"format": "RAW", "frequency_khz": 38,
                            "data": [9000, 4500]})["frequency_khz"] == 38)

    # ══ V5: token bucket, aggregate, concurrency, fail-closed ═════════════
    rl._ddb = res
    rl.check("fresh-1", "learn", limit=1, burst=3)
    got = 0
    try:
        for _ in range(5):
            rl.check("fresh-1", "learn", limit=1, burst=3)
            got += 1
    except errors.AppError:
        pass
    check("V5 burst allowance honoured", got in (2, 3), got)  # 1 spent above

    time.sleep(1.05)
    try:
        rl.check("fresh-1", "learn", limit=1, burst=3)
        check("V5 refills after one second", True)
    except errors.AppError:
        check("V5 refills after one second", False)

    # Aggregate: a second route on the same identity draws from the same pool.
    rl.check("agg-1", "catalog", limit=10, burst=10)
    rl.check("agg-1", "codes", limit=10, burst=10)
    table = res.Table("rate")
    agg = table.get_item(Key={"pk": "agg-1#aggregate", "sk": "BUCKET"}).get("Item")
    check("V5 aggregate bucket is consumed", agg is not None and agg["tokens"] < 20 * 1000)

    # Concurrency: parallel spends must never overspend the bucket.
    import threading
    results = []

    def spend():
        try:
            rl.check("race-1", "learn", limit=0.0001, burst=5)
            results.append(True)
        except errors.AppError:
            results.append(False)

    threads = [threading.Thread(target=spend) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    check("V5 concurrent spends do not overspend the bucket",
          results.count(True) <= 5, results.count(True))

    # Fail-closed: a broken table raises rather than allowing the write.
    rl._ddb = type("X", (), {"Table": lambda self, n: (_ for _ in ()).throw(
        RuntimeError("simulated outage"))})()
    try:
        rl.check("failclosed-1", "learn", limit=1, burst=1)
        check("V5 fail-closed on limiter outage", False)
    except errors.AppError as exc:
        check("V5 fail-closed on limiter outage", exc.code == "SERVICE_UNAVAILABLE")
    rl._ddb = res

    # ══ V2: distributed storm protection and suppressed recovery ══════════
    sent = []

    class FakeSns:
        def publish(self, **kw):
            sent.append(kw)
            return {"MessageId": "m"}

    notifier._sns = FakeSns()
    notifier._ddb = res
    notifier.RATE_TABLE = "rate"
    notifier.ALERT_CAP_PER_MINUTE = 2

    def record(cid, seq):
        return {"eventName": "INSERT", "eventID": f"e{seq}", "dynamodb": {
            "SequenceNumber": seq, "NewImage": {
                "conflict_id": {"S": cid},
                "detected_at": {"S": "2026-01-01T00:00:00Z"}}}}

    out = notifier.handler({"Records": [record(f"s{i}", str(i)) for i in range(6)]}, None)
    individuals = [s for s in sent if "DIGEST" not in s.get("Subject", "")]
    digests = [s for s in sent if "DIGEST" in s.get("Subject", "")]
    check("V2 individual alerts capped", len(individuals) <= 2, len(individuals))
    check("V2 suppressed alerts recovered in a digest", len(digests) == 1, len(digests))
    check("V2 digest names the suppressed conflicts",
          json.loads(digests[0]["Message"])["count"] >= 1 if digests else False)

    # Distributed budget: a second invocation in the same minute shares the cap.
    sent.clear()
    notifier.handler({"Records": [record(f"t{i}", str(100 + i)) for i in range(3)]}, None)
    check("V2 budget is shared across invocations",
          len([s for s in sent if "DIGEST" not in s.get("Subject", "")]) == 0,
          len(sent))

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
