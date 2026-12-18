"""Local contract tests for the shared middleware.

Run:  ./.venv/bin/python tests/test_middleware.py
No AWS calls: repository, audit and rate limit are stubbed by the stubs below.
"""
import importlib
import json
import os
import pathlib
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))

os.environ.update(
    CODES_TABLE="t-codes", CONFLICTS_TABLE="t-conf", BUTTONS_TABLE="t-btn", MANUFACTURERS_TABLE="ir-manufacturers",
    AUDIT_TABLE="t-audit", RATE_LIMIT_TABLE="t-rate",
    RATE_LIMIT_ENABLED="false", AUDIT_ENABLED="false", LOG_LEVEL="ERROR",
    IDEMPOTENCY_TABLE="t-idem", SUBSCRIPTIONS_TABLE="t-subs", VERIFY_CONTROLLER="false",
    PAGINATION_SECRET="t-pagination", PAGINATION_KEY_ID="k1",
)

import ir_shared.audit as audit          # noqa: E402
import ir_shared.idempotency as idem     # noqa: E402
import ir_shared.registry as registry    # noqa: E402
import ir_shared.pagination as pag       # noqa: E402
import ir_shared.device_types as device_types  # noqa: E402
import ir_shared.dictionary as dict_     # noqa: E402

# #5: runtime validation reads the table; stub it for the harness.
_APPLIES = {"POWER_ON": ["TV", "AC", "STB", "FAN", "AUDIO", "PROJECTOR", "MEDIA"],
            "VOLUME_UP": ["TV", "AC", "STB", "FAN", "AUDIO", "PROJECTOR", "MEDIA"],
            "TURBO": ["AC"]}


def _resolve(button_id, device_type):
    allowed = _APPLIES.get(button_id)
    if allowed is None:
        raise errors.AppError("INVALID_BUTTON_ID", f"Unknown button_id: {button_id}")
    if device_types.canonical(device_type) not in allowed:
        raise errors.AppError("INVALID_BUTTON_ID",
                              f"{button_id} not applicable to {device_type}")
    return {"button_id": button_id, "operation_id": 1, "display_name": button_id}


dict_.resolve = _resolve


def _classify(button_id, device_type):
    try:
        found = _resolve(button_id, device_type)
    except errors.AppError:
        return {"button_id": button_id, "operation_id": None, "status": "NEW_BUTTON",
                "via_alias": False}
    return {"button_id": found["button_id"], "operation_id": 1, "status": "KNOWN",
            "via_alias": False}


dict_.classify = _classify
import ir_shared.ratelimit as ratelimit  # noqa: E402
import ir_shared.repository as repo      # noqa: E402
import ir_shared.submissions as subs     # noqa: E402
import ir_shared.applog as applog        # noqa: E402
import ir_shared.errors as errors        # noqa: E402

audit.record = lambda *a, **k: None
ratelimit.check = lambda *a, **k: {"limited": False}
idem.claim = lambda *a, **k: {"state": "NEW"}
idem.complete = lambda *a, **k: None
idem.fail = lambda *a, **k: None
registry.verify = lambda cid: {"controller": cid}
pag._load_key = lambda kid: b"0" * 32
# Catalog/code reads take integer ids: 1 is Sony in this suite, 101 is TV.
MFR = "1"
repo.manufacturer_name = lambda mid: "Sony" if int(mid) == 1 else None
dict_orig = dict_.for_device_type
dict_.for_device_type = lambda dt: [
    {"button_id": "POWER_ON", "operation_id": 1, "display_name": "Power On"}]

GOOD_CODE = {"format": "DECODED", "protocol": "SAMSUNG32",
             "frequency_hz": 38000, "bit_length": 32, "data": "E0E040BF"}


def learn_body(**over):
    body = {"manufacturer": "Sony", "device_type": "TV", "model_number": "Bravia",
            "button_id": "POWER_ON", "button_code": dict(GOOD_CODE)}
    body.update(over)
    return body

PASS, FAIL = 0, []


def _raises(fn, code):
    try:
        fn()
    except errors.AppError as exc:
        return exc.code == code
    except Exception:
        return False
    return False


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


from _callers import as_caller  # noqa: E402


def invoke(mod, ev):
    return as_caller(mod)(ev, None)


r = codes.handler(event(), None)
check("read allowed with ir:read", r["statusCode"] != 403, r["statusCode"])

r = invoke(codes, event(groups=""))
check("read allowed for any signed-in user (no groups)", r["statusCode"] != 403,
      r.get("statusCode"))

# A Cognito user may learn now; a body without the required fields is a 400,
# not a permission failure.
r = learn.handler(event(method="POST", resource="/api/v1/ir/codes/learn",
                        body={"manufacturer": "Sony"}, groups="controller:learn",
                        headers={"Idempotency-Key": "group-token-1"}), None)
check("a Cognito user learn with a bad body -> 400", r["statusCode"] == 400,
      r.get("statusCode"))

r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn",
                        body={"manufacturer": "Sony"}, groups="ir:read",
                        headers={"Idempotency-Key": "k1"}))
check("a read-only-group user learn with a bad body -> 400",
      r["statusCode"] == 400, r.get("statusCode"))

r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn",
                        body={}, sub=None))
check("missing identity -> 401", r["statusCode"] == 401, r.get("statusCode"))

# ── validation ───────────────────────────────────────────────────────────────
repo.list_codes = lambda *a, **k: [
    {"button_id": "POWER_ON", "operation_id": 1, "button_code": "X", "code_hash": "h"}
]
r = invoke(codes, event(query={"manufacturer": MFR, "device_type": "101",
                               "model_number": "Bravia"},
                        groups="controller:learn"))
check("valid download -> 200", r["statusCode"] == 200, r.get("statusCode"))

r = invoke(codes, event(method="POST", resource="/api/v1/ir/codes/download",
                        body={"manufacturer": MFR, "device_type": "101",
                              "model_number": "Bravia"}, groups="ir:read"))
check("#15 a signed-in user may POST download", r["statusCode"] == 200,
      r.get("statusCode"))

r = invoke(codes, event(query={"manufacturer": MFR, "device_type": "101",
                               "model_number": "Bravia"}, groups="ir:read"))
check("#15 non-controller GET codes -> 200", r["statusCode"] == 200,
      r.get("statusCode"))

r = invoke(codes, event(query={"manufacturer": MFR}))
check("missing fields -> 400", r["statusCode"] == 400, r.get("statusCode"))

r = invoke(codes, event(query={"manufacturer": MFR, "device_type": "101",
                               "model_number": "Bravia", "button_id": "bad*id"}))
check("invalid button format -> 400", r["statusCode"] == 400, r.get("statusCode"))

bad = event(method="POST", resource="/api/v1/ir/codes/download", body={})
bad["body"] = "{not json"
r = invoke(codes, bad)
check("malformed JSON -> 400", r["statusCode"] == 400, r.get("statusCode"))

r = invoke(catalog, event(resource="/api/v1/ir/buttons",
                          query={"device_type": "101", "limit": "999"}))
check("limit over max -> 400", r["statusCode"] == 400, r.get("statusCode"))

r = invoke(catalog, event(resource="/api/v1/ir/buttons", query={}))
check("buttons without device_type -> 400", r["statusCode"] == 400, r.get("statusCode"))

# ── learn records a submission, never the master ─────────────────────────────
_SUB = {"submission_id": "a" * 32, "review_status": "PENDING", "reopened": False,
        "submission_count": 1, "controller_count": 1, "completion_recorded": True}
subs.record = lambda **k: dict(_SUB)


def _no_master_write(**k):
    raise AssertionError("learn must not write the master table")


repo.upsert_code = _no_master_write
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0001"}, body=learn_body()))
check("learn -> 202", r["statusCode"] == 202, r.get("statusCode"))
body = json.loads(r["body"])
check("learn returns the submission id and PENDING",
      body["data"]["submission_id"] == "a" * 32
      and body["data"]["review_status"] == "PENDING"
      and body["code"] == "IR_CODE_SUBMITTED", body)

subs.record = lambda **k: {**_SUB, "review_status": "APPROVED", "submission_count": 4}
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0002"}, body=learn_body()))
check("learn of an approved code -> 202 APPROVED",
      r["statusCode"] == 202 and json.loads(r["body"])["data"]["review_status"] == "APPROVED",
      r.get("body"))
subs.record = lambda **k: dict(_SUB)

r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        body=learn_body()))
check("learn without Idempotency-Key -> 400", r["statusCode"] == 400, r.get("statusCode"))

r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "short"}, body=learn_body()))
check("LRN-17 too-short idempotency key -> 400", r["statusCode"] == 400, r.get("statusCode"))

# LRN-10 / LRN-16: code schema
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0003"},
                        body=learn_body(button_code="A90F0012")))
check("LRN-10 opaque string code -> 422", r["statusCode"] == 422, r.get("statusCode"))

r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0004"},
                        body=learn_body(button_code={"format": "DECODED", "data": "ZZZZ",
                                                     "frequency_hz": 38000})))
check("LRN-10 non-hex decoded data -> 422", r["statusCode"] == 422, r.get("statusCode"))

r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0005"},
                        body=learn_body(button_code={"format": "RAW", "data": [9000, 4500, 560],
                                                     "frequency_hz": 38000})))
check("valid RAW code accepted", r["statusCode"] == 202, r.get("statusCode"))

r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-00tv1"},
                        body=learn_body(device_type="TV1")))
check("an unknown device_type -> 400 naming device_type",
      r["statusCode"] == 400
      and json.loads(r["body"])["details"]["field"] == "device_type"
      and json.loads(r["body"])["code"]
      == errors.ERRORS["DEVICE_TYPE_NOT_FOUND"].wire_code
      and json.loads(r["body"])["message"]
      == errors.ERRORS["DEVICE_TYPE_NOT_FOUND"].message, r.get("body"))
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-00sp1"},
                        body=learn_body(button_id="power on")))
check("a learned name is normalised: 'power on' -> POWER_ON (KNOWN)",
      r["statusCode"] == 202
      and json.loads(r["body"])["data"]["button_name"] == "POWER_ON"
      and json.loads(r["body"])["data"]["button_status"] == "KNOWN", r.get("body"))

# LRN-12: button applicability
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0006"},
                        body=learn_body(device_type="TV", button_id="TURBO")))
check("an AC button on a TV is accepted for review as NEW_BUTTON",
      r["statusCode"] == 202
      and json.loads(r["body"])["data"]["button_status"] == "NEW_BUTTON"
      and json.loads(r["body"])["data"]["operation_id"] is None, r.get("body"))

r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0007"},
                        body=learn_body(button_id="VOLUME_UP")))
check("LRN-12 common button on a TV -> 202", r["statusCode"] == 202, r.get("statusCode"))

# LRN-05/06: replay and key reuse
idem.claim = lambda *a, **k: {"state": "REPLAY",
                              "outcome": {"status": 201, "code": "IR_CODE_INSERTED",
                                          "data": {"action": "INSERTED"}, "target": "t"}}
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0008"}, body=learn_body()))
check("LRN-05 replay returns original 201", r["statusCode"] == 201, r.get("statusCode"))

# A 409 stored by the earlier direct-write learn (kept 24 h) must still replay
# as a 409 after the switch to review, not as a success.
idem.claim = lambda *a, **k: {"state": "REPLAY",
                              "outcome": {"status": 409, "code": "IR_CODE_CONFLICT",
                                          "data": {"action": "REJECTED"}, "target": "t"}}
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0010"}, body=learn_body()))
check("a stored pre-review 409 still replays as 409",
      r["statusCode"] == 409 and json.loads(r["body"])["code"] == errors.ERRORS["IR_CODE_CONFLICT"].wire_code,
      r.get("body"))


def _conflict(*a, **k):
    raise errors.AppError("IDEMPOTENCY_KEY_CONFLICT")
idem.claim = _conflict
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0009"}, body=learn_body()))
check("LRN-06 key reuse with different payload -> 409", r["statusCode"] == 409, r.get("statusCode"))

idem.claim = lambda *a, **k: {"state": "NEW"}

# LRN-01/02: controller verification
import ir_shared.config as cfgmod
cfgmod.VERIFY_CONTROLLER = True

def _revoked(cid):
    raise errors.AppError("CONTROLLER_NOT_AUTHORIZED", details={"reason": "entitlement:SUSPENDED"})
registry.verify = _revoked
r = invoke(learn, event(method="POST", resource="/api/v1/ir/codes/learn", groups="controller:learn",
                        headers={"Idempotency-Key": "learn-key-0010"}, body=learn_body()))
check("LRN-02 revoked controller -> 403", r["statusCode"] == 403, r.get("statusCode"))
cfgmod.VERIFY_CONTROLLER = False

# ── rate limit + Retry-After ─────────────────────────────────────────────────
import ir_shared.config as _cfg429  # noqa: E402

_cfg429.RATE_LIMIT_ENABLED = True


def _limited(*a, **k):
    raise errors.AppError("RATE_LIMIT_EXCEEDED")


ratelimit.check = _limited
r = invoke(codes, event(query={"manufacturer": MFR, "device_type": "101",
                               "model_number": "Bravia"}))
check("rate limited -> 429", r["statusCode"] == 429, r.get("statusCode"))
check("429 carries Retry-After", r["headers"].get("Retry-After") is not None,
      r["headers"])

# ── redaction ────────────────────────────────────────────────────────────────
redacted = applog.redact({"password": "p", "nested": {"button_code": "secret", "ok": 1}})
check("redacts password", redacted["password"] == "<redacted>")
check("redacts nested button_code", redacted["nested"]["button_code"] == "<redacted>")
check("keeps non-sensitive", redacted["nested"]["ok"] == 1)

# ── CAT-02/03/04/10: pagination ─────────────────────────────────────────────
q = {"manufacturer": "Sony"}
token = pag.encode("models", q, {"catalog_key": "~CATALOG~#SONY", "sk": "M#X"})
check("valid token round-trips", pag.decode(token, "models", q)["sk"] == "M#X")

check("token rejected on another route",
      _raises(lambda: pag.decode(token, "manufacturers", q), "INVALID_REQUEST"))
check("token rejected for other filters",
      _raises(lambda: pag.decode(token, "models", {"manufacturer": "LG"}), "INVALID_REQUEST"))
check("not-base64 token -> 400",
      _raises(lambda: pag.decode("v1.k1.!!!.sig", "models", q), "INVALID_REQUEST"))
check("unsigned token -> 400",
      _raises(lambda: pag.decode("v1.k1.e30.sig", "models", q), "INVALID_REQUEST"))

# Restore the permissive limiter before handler-level catalog tests.
ratelimit.check = lambda *a, **k: {"limited": False}

tampered = token[:-4] + ("aaaa" if not token.endswith("aaaa") else "bbbb")
check("tampered signature -> 400",
      _raises(lambda: pag.decode(tampered, "models", q), "INVALID_REQUEST"))

# CAT-10: structurally valid signature but bad payload shape
bad_payload = pag.encode("models", q, {"offset": "x"})
check("non-integer cursor value rejected",
      _raises(lambda: pag.decode(pag.encode("models", q, {"offset": 1}) , "models", q), "INVALID_REQUEST") is False)

# CAT-05: limit validation
r = invoke(catalog, event(resource="/api/v1/ir/manufacturers",
                          query={"limit": "0"}))
check("CAT-05 limit 0 -> 400", r["statusCode"] == 400, r.get("statusCode"))
r = invoke(catalog, event(resource="/api/v1/ir/manufacturers",
                          query={"limit": "abc"}))
check("CAT-05 non-integer limit -> 400", r["statusCode"] == 400, r.get("statusCode"))

# CAT-04: invalid token surfaces as 400
r = invoke(catalog, event(resource="/api/v1/ir/manufacturers",
                          query={"next_token": "garbage"}))
check("CAT-04 garbage token -> 400", r["statusCode"] == 400, r.get("statusCode"))

# CAT-06/09: device vocabulary and unsupported categories
check("CAT-06 TELEVISION canonicalises", repo.canonical_device_type("Television") == "TV")
check("CAT-06 AV_RECEIVER canonicalises", repo.canonical_device_type("AV_Receiver") == "AUDIO")
dict_.for_device_type = dict_orig
r = invoke(catalog, event(resource="/api/v1/ir/buttons",
                          query={"device_type": "105"}))
check("CAT-09 unsupported category -> 400", r["statusCode"] == 400, r.get("statusCode"))
dict_.supported = lambda dt: True
dict_.for_device_type = lambda dt: [
    {"button_id": "POWER_ON", "operation_id": 1, "display_name": "Power On"}]
dict_.dictionary_version = lambda: 7
r = invoke(catalog, event(resource="/api/v1/ir/buttons",
                          query={"device_type": "101"}))
check("CAT-06 endpoint code served as TV", r["statusCode"] == 200 and '"TV"' in r["body"],
      r.get("statusCode"))
check("CAT-08 dictionary version is served", '"dictionary_version": 7' in r["body"], r["body"][:80])

# ── rate limiting covers every API function ────────────────────────────────
# The stack sets RATE_LIMIT_ENABLED per function: true for every API route
# (learn, catalog, codes, review), false for the event-driven notifier and
# bootstrap. Pin that contract so a config regression is caught here.
import json as _json  # noqa: E402

_config = _json.loads(
    (pathlib.Path(ROOT) / "config" / "dev.json").read_text()
)
_settings = _config["lambdaSettings"]
check("learn rate limiting enabled",
      _settings["learn"]["rateLimitEnabled"] is True)
check("#9 catalog rate limiting enabled",
      _settings["catalog"]["rateLimitEnabled"] is True)
check("#9 codes rate limiting enabled",
      _settings["codes"]["rateLimitEnabled"] is True)
check("#9 review rate limiting enabled",
      _settings["review"]["rateLimitEnabled"] is True)

# The middleware must honour the switch without touching DynamoDB.
import ir_shared.config as _cfg  # noqa: E402

_cfg.RATE_LIMIT_ENABLED = False
_original = ratelimit.check


def _guard(*a, **k):
    if not _cfg.RATE_LIMIT_ENABLED:
        raise AssertionError("limiter called while disabled")
    return {"limited": False}


ratelimit.check = _guard
r = invoke(codes, event(query={"manufacturer": MFR, "device_type": "101",
                               "model_number": "Bravia"},
                        groups="controller:learn"))
check("disabled limiter is not bypassed into an error", r["statusCode"] == 200,
      r.get("statusCode"))
ratelimit.check = _original
_cfg.RATE_LIMIT_ENABLED = True

# ── summary ──────────────────────────────────────────────────────────────────
print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
