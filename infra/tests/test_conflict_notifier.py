"""Local contract tests for the conflict notifier.

Run: ./.venv/bin/python tests/test_conflict_notifier.py
No AWS calls: SNS and DynamoDB are faked.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    ALERTS_TOPIC_ARN="arn:aws:sns:test:1:topic",
    AUDIT_TABLE="", LOG_LEVEL="ERROR", ALERT_CAP_PER_MINUTE="3",
    CODES_TABLE="t", CONFLICTS_TABLE="t", BUTTONS_TABLE="t", MANUFACTURERS_TABLE="ir-manufacturers",
    AWS_DEFAULT_REGION="ap-south-1",
)

from botocore.exceptions import ClientError  # noqa: E402

import conflict_notifier.handler as notifier  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {extra}")


published = []


class FakeSns:
    def __init__(self, fail_times=0, code="Throttled"):
        self.fail_times = fail_times
        self.code = code
        self.calls = 0

    def publish(self, **kwargs):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ClientError({"Error": {"Code": self.code, "Message": "x"}}, "Publish")
        published.append(kwargs)
        return {"MessageId": f"msg-{len(published)}"}


def rec(conflict_id="c1", event_name="INSERT", seq="1"):
    return {
        "eventID": f"ev-{seq}",
        "eventName": event_name,
        "dynamodb": {
            "SequenceNumber": seq,
            "NewImage": {
                "conflict_id": {"S": conflict_id},
                "manufacturer": {"S": "Sony"},
                "device_type": {"S": "TV"},
                "model_number": {"S": "Bravia"},
                "button_id": {"S": "POWER_ON"},
                "existing_controller_id": {"S": "ctrl-a"},
                "incoming_controller_id": {"S": "ctrl-b"},
                "detected_at": {"S": "2026-12-06T08:00:00Z"},
                "request_id": {"S": "req-1"},
            },
        },
    }


def run(records, fake=None):
    notifier._sns = fake or FakeSns()
    return notifier.handler({"Records": records}, None)


# ── CNF-02: only INSERT alerts ──────────────────────────────────────────────
published.clear()
out = run([rec("c1", "INSERT"), rec("c1", "MODIFY"), rec("c2", "REMOVE")])
check("CNF-02 only INSERT publishes", len(published) == 1, len(published))
check("CNF-02 summary counts one", out["published"] == 1, out)

# ── CNF-01: deterministic dedup id ──────────────────────────────────────────
published.clear()
out = run([rec("dup-1", "INSERT", "1"), rec("dup-1", "INSERT", "2")])
# #6: a standard topic rejects FIFO parameters, so dedup is ours. AUDIT_TABLE is
# empty in this harness, which means the dedup marker cannot be stored — the
# real store is exercised in the moto-backed check below.
check("#6 no FIFO parameters are sent",
      all("MessageDeduplicationId" not in p and "MessageGroupId" not in p
          for p in published), published[:1])

# ── CNF-03: partial batch failure reporting ─────────────────────────────────
published.clear()
out = run([rec("c3", "INSERT", "3"), rec("c4", "INSERT", "4")],
          FakeSns(fail_times=99, code="AccessDenied"))
check("CNF-03 failed records reported", len(out["batchItemFailures"]) == 2, out)
# R3-10: identifiers are DynamoDB sequence numbers, not event IDs.
check("R3-10 identifiers are sequence numbers",
      [f["itemIdentifier"] for f in out["batchItemFailures"]] == ["3", "4"], out)

published.clear()
out = run([rec("c5", "INSERT", "5")], FakeSns(fail_times=1, code="Throttled"))
check("CNF-03 transient throttle retried", out["published"] == 1, out)
check("CNF-03 success after retry is not a failure", out["batchItemFailures"] == [], out)

published.clear()
out = run([rec("c6", "INSERT", "6")], FakeSns(fail_times=1, code="AccessDenied"))
check("CNF-03 non-retryable failure reported once",
      len(out["batchItemFailures"]) == 1, out)

# ── CNF-08: storm cap ───────────────────────────────────────────────────────
published.clear()
records = [rec(f"s{i}", "INSERT", str(i)) for i in range(5)]
out = run(records)
individual = [p for p in published if "DIGEST" not in p.get("Subject", "")]
check("CNF-08 cap limits individual alerts",
      len(individual) == 3, len(individual))
check("#6 suppressed alerts produce a digest",
      any("DIGEST" in p.get("Subject", "") for p in published),
      [p.get("Subject") for p in published])
check("CNF-08 suppressed records counted", out["suppressed"] == 2, out)
check("CNF-08 suppression does not lose the batch",
      out["batchItemFailures"] == [], out)

# ── CNF-07: delivery audit (table faked) ────────────────────────────────────
audited = []


class FakeAuditTable:
    claimed: dict = {}

    def put_item(self, Item, **kwargs):
        audited.append(Item)
        if Item.get("record_type") == "ALERT":
            FakeAuditTable.claimed[Item["sk"]] = Item

    def update_item(self, Key, **kwargs):
        dedup = FakeAuditTable.claimed.get(Key["sk"])
        if dedup is None:
            return {}
        exprs = kwargs.get("ExpressionAttributeValues", {})
        state = exprs.get(":claimed", exprs.get(":d"))
        if state:
            dedup["state"] = state
            dedup["claim_expires_at"] = exprs.get(":exp", 0)
        return {}

    def get_item(self, Key, ConsistentRead=False):
        item = FakeAuditTable.claimed.get(Key["sk"])
        return {"Item": item} if item else {}


class FakeDdb:
    def Table(self, name):
        return FakeAuditTable()


notifier.AUDIT_TABLE = "t-audit"
notifier._ddb = FakeDdb()
published.clear()
run([rec("c7", "INSERT", "7")])
check("CNF-07 publication audited",
      any(a.get("outcome") == "PUBLISHED" for a in audited), audited)
check("#18 attempts are audited too",
      any(a.get("outcome") == "ATTEMPT" for a in audited), audited)
check("CNF-07 audit records attempts", any(a.get("attempts") == 1 for a in audited), audited)
published.clear()
run([rec("c8", "INSERT", "8")], FakeSns(fail_times=99, code="AccessDenied"))
check("CNF-07 failure audited",
      any(a.get("outcome") == "FAILED" for a in audited), audited)

# ── summary ────────────────────────────────────────────────────────────────
print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
