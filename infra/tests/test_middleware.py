"""Local contract tests for the shared middleware.

Run:  ./.venv/bin/python tests/test_middleware.py
No AWS calls: repository, audit and rate limit are stubbed by the stubs below.
"""
import importlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))

os.environ.update(
    CODES_TABLE="t-codes", CONFLICTS_TABLE="t-conf", BUTTONS_TABLE="t-btn",
    AUDIT_TABLE="t-audit", RATE_LIMIT_TABLE="t-rate", RESPONSE_ENCRYPTION="off",
    RATE_LIMIT_ENABLED="false", AUDIT_ENABLED="false", LOG_LEVEL="ERROR",
)

import ir_shared.audit as audit          # noqa: E402
import ir_shared.ratelimit as ratelimit  # noqa: E402
import ir_shared.repository as repo      # noqa: E402
import ir_shared.applog as applog        # noqa: E402

audit.record = lambda *a, **k: None
ratelimit.check = lambda *a, **k: {"limited": False}

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {extra}")


def event(method="GET", path="/api/v1/ir/codes", resource="/api/v1/ir/codes",
          body=None, groups="ir:read", sub="ctrl-1", headers=None, query=None):
    return {
        "httpMethod": method,
        "path": path,
        "resource": resource,
        "headers": {"Content-Type": "application/json", **(headers or {})},
        "body": json.dumps(body) if body is not None else None,
        "queryStringParameters": query,
        "requestContext": {
            "requestId": "req-1",
            "authorizer": {"claims": {"sub": sub, "cognito:username": sub,
                                      "cognito:groups": groups}},
        },
    }


# ── authorization ────────────────────────────────────────────────────────────

codes = importlib.import_module("codes.handler")
learn = importlib.import_module("learn.handler")
catalog = importlib.import_module("catalog.handler")


def invoke(mod, ev):
    return mod.handler(ev, None)


r = codes.handler(event(), None)
check("read allowed with ir:read", r["statusCode"] != 403, r["statusCode"])

r = invoke(codes, event(groups=""))
check("read denied without role -> 403", r["statusCode"] == 403, r.get("statusCode"))

r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn",
                        body={"manufacturer": "Sony"}, groups="ir:read",
                        headers={"Idempotency-Key": "k1"}))
check("learn denied for read-only role", r["statusCode"] == 403, r.get("statusCode"))

r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn",
                        body={}, sub=None))
check("missing identity -> 401", r["statusCode"] == 401, r.get("statusCode"))

# ── validation ───────────────────────────────────────────────────────────────
repo.list_codes = lambda *a, **k: [
    {"button_id": "POWER_ON", "operation_id": 1, "button_code": "X", "code_hash": "h"}
]
r = invoke(codes, event(query={"manufacturer": "Sony", "device_type": "TV",
                               "model_number": "Bravia"}))
check("valid download -> 200", r["statusCode"] == 200, r.get("statusCode"))

r = invoke(codes, event(query={"manufacturer": "Sony"}))
check("missing fields -> 400", r["statusCode"] == 400, r.get("statusCode"))

r = invoke(codes, event(query={"manufacturer": "Sony", "device_type": "TV",
                               "model_number": "Bravia", "button_id": "bad id"}))
check("invalid button format -> 400", r["statusCode"] == 400, r.get("statusCode"))

bad = event(method="POST", resource="/api/v1/ir/codes/download", body={})
bad["body"] = "{not json"
r = invoke(codes, bad)
check("malformed JSON -> 400", r["statusCode"] == 400, r.get("statusCode"))

r = invoke(catalog, event(resource="/api/v1/ir/buttons",
                          query={"device_type": "TV", "limit": "999"}))
check("limit over max -> 400", r["statusCode"] == 400, r.get("statusCode"))

r = invoke(catalog, event(resource="/api/v1/ir/buttons", query={}))
check("buttons without device_type -> 400", r["statusCode"] == 400, r.get("statusCode"))

# ── conflict path ────────────────────────────────────────────────────────────
repo.upsert_code = lambda **k: {"action": "CONFLICT", "conflict_id": "C-1"}
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "k1"},
                        body={"manufacturer": "Sony", "device_type": "TV",
                              "model_number": "Bravia", "button_id": "POWER_ON",
                              "button_code": "AAA"}))
check("conflict -> 409", r["statusCode"] == 409, r.get("statusCode"))
check("conflict body has RED severity", "RED" in r["body"])

repo.upsert_code = lambda **k: {"action": "INSERTED", "operation_id": 1}
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "k1"},
                        body={"manufacturer": "Sony", "device_type": "TV",
                              "model_number": "Bravia", "button_id": "POWER_ON",
                              "button_code": "AAA"}))
check("insert -> 201", r["statusCode"] == 201, r.get("statusCode"))

repo.upsert_code = lambda **k: {"action": "INSERTED", "operation_id": 1}
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        body={"manufacturer": "Sony"}))
check("learn without Idempotency-Key -> 400", r["statusCode"] == 400, r.get("statusCode"))

# ── rate limit + Retry-After ─────────────────────────────────────────────────
import ir_shared.errors as errors


def _limited(*a, **k):
    raise errors.AppError("RATE_LIMIT_EXCEEDED")


ratelimit.check = _limited
r = invoke(codes, event(query={"manufacturer": "Sony", "device_type": "TV",
                               "model_number": "Bravia"}))
check("rate limited -> 429", r["statusCode"] == 429, r.get("statusCode"))
check("429 carries Retry-After", r["headers"].get("Retry-After") is not None,
      r["headers"])

# ── redaction ────────────────────────────────────────────────────────────────
redacted = applog.redact({"password": "p", "nested": {"button_code": "secret", "ok": 1}})
check("redacts password", redacted["password"] == "<redacted>")
check("redacts nested button_code", redacted["nested"]["button_code"] == "<redacted>")
check("keeps non-sensitive", redacted["nested"]["ok"] == 1)

# ── summary ──────────────────────────────────────────────────────────────────
print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
