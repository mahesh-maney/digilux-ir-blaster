"""Handler-level and shared-module coverage tests.

Run: ./.venv/bin/python tests/test_handlers.py
Covers branches the other suites leave open: dictionary reads, pagination
token edges, response envelopes, audit and the
catalog/codes/learn handler branches.
"""
import base64
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
    CODES_TABLE="codes", BUTTONS_TABLE="buttons", MANUFACTURERS_TABLE="ir-manufacturers", CONFLICTS_TABLE="conflicts",
    SUBMISSIONS_TABLE="submissions",
    AUDIT_TABLE="audit", IDEMPOTENCY_TABLE="idem", RATE_LIMIT_TABLE="rate",
    LOG_LEVEL="ERROR", PAGINATION_SECRET="pag",
    PAGINATION_KEY_ID="k1",
    RATE_LIMIT_ENABLED="false", AUDIT_ENABLED="true", VERIFY_CONTROLLER="false",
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


def event(method="GET", path="/api/v1/ir/codes", resource="/api/v1/ir/codes",
          body=None, groups="controller:learn", sub="ctrl-1", headers=None, query=None):
    return {
        "httpMethod": method,
        "path": path,
        "resource": resource,
        "headers": {"Content-Type": "application/json", **(headers or {})},
        "body": json.dumps(body) if body is not None else None,
        "queryStringParameters": query,
        "requestContext": {"requestId": "req-1", "authorizer": {"claims": {
            "sub": sub, "cognito:username": sub, "cognito:groups": groups}}},
    }


with mock_aws():
    client = boto3.client("dynamodb", region_name="ap-south-1")
    for name, keys in (
        ("codes", [("catalog_key", "HASH"), ("sk", "RANGE")]),
        ("conflicts", [("conflict_id", "HASH")]),
        ("audit", [("record_type", "HASH"), ("sk", "RANGE")]),
        ("idem", [("pk", "HASH"), ("sk", "RANGE")]),
        ("rate", [("pk", "HASH"), ("sk", "RANGE")]),
        ("buttons", [("button_id", "HASH")]),
        ("ir-manufacturers", [("pk", "HASH"), ("sk", "RANGE")]),
    ):
        client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a, _ in keys],
            BillingMode="PAY_PER_REQUEST",
        )
    client.create_table(
        TableName="submissions",
        KeySchema=[{"AttributeName": "submission_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                              for a in ("submission_id", "review_status", "queued_at",
                                        "user_id", "catalog_key")],
        GlobalSecondaryIndexes=[
            {"IndexName": "status-index", "KeySchema": [
                {"AttributeName": "review_status", "KeyType": "HASH"},
                {"AttributeName": "queued_at", "KeyType": "RANGE"}],
             "Projection": {"ProjectionType": "ALL"}},
            {"IndexName": "user-index", "KeySchema": [
                {"AttributeName": "user_id", "KeyType": "HASH"},
                {"AttributeName": "catalog_key", "KeyType": "RANGE"}],
             "Projection": {"ProjectionType": "ALL"}},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    res = boto3.resource("dynamodb", region_name="ap-south-1")

    import importlib

    import ir_shared.audit as audit
    import ir_shared.button_dictionary as bdict
    import ir_shared.device_types as device_types
    import ir_shared.dictionary as dictionary
    import ir_shared.idempotency as idem
    import ir_shared.errors as errors
    import ir_shared.ir_code as ir_code
    import ir_shared.pagination as pagination
    import ir_shared.ratelimit as rl
    import ir_shared.repository as repo
    import ir_shared.response as response
    import ir_shared.validators as validators
    from _callers import as_caller

    for mod in (audit, bdict, dictionary, idem, pagination, rl, repo, response):
        importlib.reload(mod)

    audit._ddb = res
    dictionary._cache.clear()

    # ══ dictionary.py ═════════════════════════════════════════════════════
    buttons = res.Table("buttons")
    for i, (bid, cat, applies) in enumerate((
        ("POWER_ON", "COMMON", ["TV", "AC"]),
        ("TURBO", "AC", ["AC"]),
        ("NETFLIX", "TV", ["TV"]),
    )):
        buttons.put_item(Item={"button_id": bid, "operation_id": i + 1,
                               "legacy_code": 30 + i,
                               "display_name": bid, "category": cat,
                               "applicable_device_types": applies, "is_active": True})
    buttons.put_item(Item={"button_id": "RETIRED", "operation_id": 99,
                           "category": "TV", "applicable_device_types": ["TV"],
                           "is_active": False})
    buttons.put_item(Item={"button_id": "~DICTIONARY~", "applied_version": 1})

    check("dictionary supported accepts TV", dictionary.supported("Television"))
    check("dictionary supported rejects toaster", not dictionary.supported("toaster"))
    check("a firmware endpoint code is the device type",
          device_types.canonical("102") == "AMPLIFIER"
          and device_types.canonical(102) == "AMPLIFIER"
          and device_types.is_supported("102")
          and device_types.endpoint_type("102") == 102
          and device_types.is_supported("105")
          and not device_types.is_supported("106"))
    check("unsupported category raises",
          code_of(lambda: dictionary.for_device_type("TOASTER")) == "DEVICE_TYPE_NOT_FOUND")

    tv = dictionary.for_device_type("TV")
    check("dictionary returns applicable buttons",
          {b["button_name"] for b in tv} == {"POWER_ON", "NETFLIX"}, tv)
    check("button list carries only button_name and button_id",
          all(set(b) == {"button_name", "button_id"} for b in tv), tv)
    check("button_id is the legacy code",
          {b["button_name"]: b["button_id"] for b in tv}
          == {"POWER_ON": 30, "NETFLIX": 32}, tv)
    check("dictionary excludes inactive buttons",
          "RETIRED" not in {b["button_name"] for b in tv})
    dictionary._cache.clear()
    ac = dictionary.for_device_type("ac")
    check("dictionary applies COMMON across categories",
          {b["button_name"] for b in ac} == {"POWER_ON", "TURBO"}, ac)

    check("lookup finds an active button", dictionary.lookup("POWER_ON") is not None)
    check("lookup hides inactive buttons", dictionary.lookup("RETIRED") is None)
    check("lookup hides the control row", dictionary.lookup("~DICTIONARY~") is None)
    check("lookup of unknown returns None", dictionary.lookup("NOPE") is None)

    check("resolve returns the operation id",
          dictionary.resolve("POWER_ON", "TV")["operation_id"] == 1)
    check("resolve rejects an inapplicable button",
          code_of(lambda: dictionary.resolve("TURBO", "TV")) == "INVALID_BUTTON_ID")
    check("resolve rejects an unknown button",
          code_of(lambda: dictionary.resolve("NOPE", "TV")) == "INVALID_BUTTON_ID")

    # A row with no applicability list is skipped rather than guessed.
    buttons.put_item(Item={"button_id": "LEGACY", "operation_id": 50,
                           "category": "TV", "is_active": True})
    dictionary._cache.clear()
    check("row without applicability is skipped",
          "LEGACY" not in {b["button_name"] for b in dictionary.for_device_type("TV")})

    # ══ pagination.py ═════════════════════════════════════════════════════
    pagination._load_key = lambda kid: b"0" * 32
    q = {"manufacturer": "Sony"}
    tok = pagination.encode("models", q, {"catalog_key": "X", "sk": "Y"})
    check("token round-trips",
          pagination.decode(tok, "models", q)["sk"] == "Y")
    check("missing token returns None", pagination.decode(None, "models", q) is None)
    check("oversized token rejected",
          code_of(lambda: pagination.decode("v1.k1." + "A" * 3000, "models", q))
          == "INVALID_REQUEST")
    check("wrong version rejected",
          code_of(lambda: pagination.decode("v2.k1.aa.bb", "models", q))
          == "INVALID_REQUEST")
    check("wrong segment count rejected",
          code_of(lambda: pagination.decode("v1.k1.aa", "models", q))
          == "INVALID_REQUEST")
    check("empty cursor rejected",
          code_of(lambda: pagination.decode(
              pagination.encode("models", q, {}), "models", q)) == "INVALID_REQUEST")
    check("non-dict payload rejected",
          code_of(lambda: pagination.decode(
              "v1.k1." + base64.urlsafe_b64encode(b'["x"]').decode().rstrip("=") + ".sig",
              "models", q)) == "INVALID_REQUEST")
    check("unknown key id rejected",
          code_of(lambda: pagination.decode(
              "v1.k9.eyJhIjoxfQ.sig", "models", q)) == "INVALID_REQUEST")

    # No secret configured is a configuration fault.
    saved = os.environ.get("PAGINATION_SECRET")
    os.environ["PAGINATION_SECRET"] = ""
    importlib.reload(pagination)
    check("missing pagination secret is a config fault",
          code_of(lambda: pagination.decode(
              tok, "models", q)) in ("CONFIGURATION_ERROR", "INVALID_REQUEST"))
    # The real key loader against stored secrets. Dev stores the key as
    # unpadded base64url; strict decoding of that was a 500 on every request
    # that needed a next_token (GET /buttons in dev).
    import secrets as _secrets_mod
    sm = boto3.client("secretsmanager", region_name="ap-south-1")
    raw_key = _secrets_mod.token_bytes(32)
    padded_b64 = base64.urlsafe_b64encode(raw_key).decode()
    sm.create_secret(Name="pag-unpadded", SecretString=json.dumps({"k1": padded_b64.rstrip("=")}))
    sm.create_secret(Name="pag-padded", SecretString=json.dumps({"k1": padded_b64}))
    sm.create_secret(Name="pag-bad", SecretString=json.dumps({"k1": "@@@@"}))
    for name in ("pag-unpadded", "pag-padded"):
        os.environ["PAGINATION_SECRET"] = name
        importlib.reload(pagination)
        check(f"pagination key loads from {name}", pagination._load_key("k1") == raw_key)
    os.environ["PAGINATION_SECRET"] = "pag-unpadded"
    importlib.reload(pagination)
    bq = {"device_type": "TV", "limit": "10"}
    btok = pagination.encode("buttons", bq, {"offset": 10})
    check("token round-trips with an unpadded stored key",
          pagination.decode(btok, "buttons", {**bq, "next_token": btok}) == {"offset": 10})
    os.environ["PAGINATION_SECRET"] = "pag-bad"
    importlib.reload(pagination)
    check("unusable pagination key is a config fault",
          code_of(lambda: pagination._load_key("k1")) == "CONFIGURATION_ERROR")

    os.environ["PAGINATION_SECRET"] = saved or "pag"
    importlib.reload(pagination)
    pagination._load_key = lambda kid: b"0" * 32

    # ══ response.py ═══════════════════════════════════════════════════════
    env = response.ok({"x": 1}, "C", "m", request_id="r")
    env_body = json.loads(env["body"])
    check("ok envelope is success", env_body["success"] is True)
    check("ok envelope has no error or meta keys",
          "error" not in env_body and "meta" not in env_body, env_body)
    err = response.error(400, "INVALID_REQUEST", "bad", "r",
                         retryable=True, details={"f": "x"})
    err_body = json.loads(err["body"])
    check("error envelope is failure", err_body["success"] is False)
    check("error details and retryable are top level",
          err_body["details"] == {"f": "x"} and err_body["retryable"] is True, err_body)
    check("error message comes from the code mapping",
          err_body["code"] == errors.ERRORS["INVALID_REQUEST"].wire_code
          and err_body["message"] == errors.ERRORS["INVALID_REQUEST"].message, err_body)
    app_err = errors.AppError("INVALID_REQUEST", "internal context")
    check("a custom AppError message never reaches the wire message",
          app_err.message == errors.ERRORS["INVALID_REQUEST"].message
          and app_err.detail_message == "internal context")
    check("every error code has a standard message",
          all(spec.message.strip() for spec in errors.ERRORS.values()))
    wire_codes = [spec.wire_code for spec in errors.ERRORS.values()]
    check("every error has a DGIR### wire code",
          all(c.startswith("DGIR") and len(c) == 7 and c[4:].isdigit()
              for c in wire_codes), wire_codes)
    check("wire codes are unique", len(wire_codes) == len(set(wire_codes)), wire_codes)
    check("the wire code is the mapping's DGIR code",
          err_body["code"] == "DGIR001")
    lean = json.loads(response.error(400, "INVALID_REQUEST", "bad", "r")["body"])
    check("an error without details stays lean",
          "details" not in lean and "retryable" not in lean, lean)
    check("malformed JSON body raises",
          code_of(lambda: response.body({"body": "{nope"})) == "INVALID_REQUEST")
    check("non-object body raises",
          code_of(lambda: response.body({"body": "[1,2]"})) == "INVALID_REQUEST")
    check("base64 body is decoded",
          response.body({"body": base64.b64encode(b'{"a":1}').decode(),
                         "isBase64Encoded": True}) == {"a": 1})

    # ══ button_code payload ══════════════════════════════════════════════
    base = {"format": "DECODED", "protocol": "SAMSUNG32",
            "frequency_hz": 38000, "bit_length": 32, "data": "e0e040bf"}
    meta = {"vendor": "acme", "nested": {"a": 1}, "tags": ["x", "y"]}
    with_meta = ir_code.validate({**base, "metadata": meta})
    check("button_code is preserved as sent", with_meta["metadata"] == meta)
    check("metadata is part of identity",
          repo.code_hash(with_meta) != repo.code_hash(base))
    check("unknown fields are accepted (opaque payload)",
          ir_code.validate({**base, "extra": 1, "vendor_blob": "zz-h"})["extra"] == 1)
    check("metadata may be any JSON value (no validation)",
          ir_code.validate({**base, "metadata": [1]})["metadata"] == [1])
    check("empty button_code is rejected",
          code_of(lambda: ir_code.validate({})) == "INVALID_REQUEST")
    check("non-object button_code is rejected",
          code_of(lambda: ir_code.validate("E0E040BF")) == "INVALID_REQUEST")
    user = validators.identity(event(groups="controller:learn"))
    check("Cognito user may read and learn, whatever its groups",
          user["kind"] == "user" and user["roles"] == {"read", "learn"}, user)
    check("Cognito user has no controller id", user["controller_id"] is None, user)
    ctrl = validators.controller_identity("ctrl-1", "a" * 64)
    check("controller identity may read and learn",
          ctrl["kind"] == "controller" and ctrl["roles"] == {"read", "learn"}, ctrl)

    # ══ audit.py ══════════════════════════════════════════════════════════
    audit.record("SECURITY", "codes:download", "ACCESS_DENIED", actor="ctrl-1",
                 target="t", request_id="r1", details={"k": "v"})
    rows = res.Table("audit").scan()["Items"]
    check("audit writes a record", len(rows) == 1, rows)
    check("audit record is typed", rows[0]["record_type"] == "SECURITY")
    check("audit record expires", "expires_at" in rows[0])

    audit.config.AUDIT_ENABLED = False
    audit.record("SECURITY", "x", "y", actor="z")
    check("audit disabled writes nothing",
          len(res.Table("audit").scan()["Items"]) == 1)
    audit.config.AUDIT_ENABLED = True

    audit.config.AUDIT_TABLE = ""
    try:
        audit.record("SECURITY", "x", "y", actor="z")
        check("audit without a table raises", False)
    except RuntimeError:
        check("audit without a table raises", True)
    audit.config.AUDIT_TABLE = "audit"

    # ══ rate limiter branches ═════════════════════════════════════════════
    rl.config.RATE_LIMIT_ENABLED = False
    check("disabled limiter short-circuits",
          rl.check("p", "learn", limit=1, burst=1)["skipped"] is True)
    rl.config.RATE_LIMIT_ENABLED = True
    rl._ddb = boto3.resource("dynamodb", region_name="ap-south-1")
    rl.config.RATE_LIMIT_TABLE = ""
    check("limiter without a table fails closed",
          code_of(lambda: rl.check("p", "learn", limit=1, burst=1))
          == "SERVICE_UNAVAILABLE")
    rl.config.RATE_LIMIT_TABLE = "rate"

    # ══ handler branches ══════════════════════════════════════════════════
    import catalog.handler as catalog_h

    catalog_h = importlib.reload(catalog_h)
    sony_id = str(repo.ensure_manufacturer("Sony"))
    for path in ("manufacturers", "device-types", "models", "buttons"):
        ev = event(resource=f"/api/v1/ir/{path}",
                   query={"manufacturer": sony_id, "device_type": "101"})
        r = catalog_h.handler(ev, None)
        check(f"catalog {path} responds", r["statusCode"] == 200, r["statusCode"])

    r = catalog_h.handler(event(resource="/api/v1/ir/models",
                                query={"manufacturer": sony_id}), None)
    check("models without device_type is 400", r["statusCode"] == 400)
    # Firmware endpoint codes; STB and MEDIA have none and are not listed.
    endpoint_types = [
        {"id": 100, "name": "AC"},
        {"id": 102, "name": "AMPLIFIER"},
        {"id": 105, "name": "DTH"},
        {"id": 104, "name": "FAN"},
        {"id": 103, "name": "PROJECTOR"},
        {"id": 101, "name": "TV"},
    ]
    r = catalog_h.handler(event(resource="/api/v1/ir/device-types", query={}), None)
    body = json.loads(r["body"])
    check("device-types without manufacturer lists the firmware endpoint types",
          r["statusCode"] == 200
          and body["data"]["device_types"] == endpoint_types
          and body["data"]["next_token"] is None, body)
    r = catalog_h.handler(event(resource="/api/v1/ir/device-types",
                                query={"limit": "4"}), None)
    body = json.loads(r["body"])
    first, token = body["data"]["device_types"], body["data"]["next_token"]
    check("device-types without manufacturer pages with limit",
          r["statusCode"] == 200
          and first == endpoint_types[:4] and token, body)
    r = catalog_h.handler(event(resource="/api/v1/ir/device-types",
                                query={"limit": "4", "next_token": token}), None)
    body = json.loads(r["body"])
    check("device-types follows its next_token",
          r["statusCode"] == 200
          and body["data"]["device_types"] == endpoint_types[4:]
          and body["data"]["next_token"] is None, body)
    r = catalog_h.handler(event(resource="/api/v1/ir/buttons", query={}), None)
    check("buttons without device_type is 400", r["statusCode"] == 400)
    r = catalog_h.handler(event(resource="/api/v1/ir/buttons",
                                query={"device_type": "106"}), None)
    body = json.loads(r["body"])
    check("unknown device type says so and does not list the vocabulary",
          r["statusCode"] == 400
          and body["code"] == "DGIR006"
          and body["message"] == "This device type is not found"
          and "supported" not in (body.get("details") or {}), body)
    r = catalog_h.handler(event(resource="/api/v1/ir/buttons",
                                query={"device_type": "102"}), None)
    body = json.loads(r["body"])
    check("buttons accept the endpoint code as the device type",
          r["statusCode"] == 200
          and body["data"]["device_type"] == "AMPLIFIER", body)
    r = catalog_h.handler(event(resource="/api/v1/ir/models",
                                query={"manufacturer": sony_id,
                                       "device_type": "102"}), None)
    body = json.loads(r["body"])
    check("models accept the endpoint code and echo the name",
          r["statusCode"] == 200
          and body["data"]["device_type"] == "AMPLIFIER", body)
    r = catalog_h.handler(event(resource="/api/v1/ir/manufacturers",
                                query={"device_type": "101"}), None)
    body = json.loads(r["body"])
    check("manufacturers filtered by an endpoint code",
          r["statusCode"] == 200 and body["data"]["device_type"] == "TV", body)
    r = catalog_h.handler(event(resource="/api/v1/ir/manufacturers",
                                query={"device_type": "106"}), None)
    check("manufacturers with an unknown endpoint code is 400", r["statusCode"] == 400)
    r = catalog_h.handler(event(resource="/api/v1/ir/models",
                                query={"manufacturer": "999999",
                                       "device_type": "101"}), None)
    body = json.loads(r["body"])
    check("an unknown manufacturer id says so",
          r["statusCode"] == 400 and body["code"] == "DGIR007"
          and body["message"] == "This manufacturer is not found"
          and "supported" not in (body.get("details") or {}), body)
    r = catalog_h.handler(event(resource="/api/v1/ir/unknown"), None)
    check("unknown catalog route is 404", r["statusCode"] == 404)

    import codes.handler as codes_h

    codes_h = importlib.reload(codes_h)
    r = as_caller(codes_h)(event(query={"manufacturer": sony_id, "device_type": "101",
                                     "model_number": "Bravia"}), None)
    check("codes returns an empty list when no codes exist",
          r["statusCode"] == 200
          and json.loads(r["body"])["data"]["codes"] == [], r["body"])
    shaped = codes_h._shape([{"button_id": "TV_POWER", "operation_id": 1,
                              "legacy_code": 35,
                              "button_code": {"format": "DECODED", "data": "e0e040bf"},
                              "code_hash": "h", "namespace": "GENERAL"}])[0]
    check("code responses expose integer button_id and no legacy_code",
          shaped.get("button_id") == 35 and "legacy_code" not in shaped
          and shaped.get("button_name") == "TV_POWER", shaped)
    r = as_caller(codes_h)(event(method="POST", resource="/api/v1/ir/codes/download",
                              groups="ir:read",
                              body={"manufacturer": sony_id, "device_type": "101",
                                    "model_number": "Bravia"}), None)
    check("an app user may POST download (no codes -> 200 empty)",
          r["statusCode"] == 200
          and json.loads(r["body"])["data"]["total_codes"] == 0)
    r = as_caller(codes_h)(event(query={"manufacturer": sony_id}), None)
    check("codes missing fields is 400", r["statusCode"] == 400)

    import learn.handler as learn_h

    learn_h = importlib.reload(learn_h)
    good = {"manufacturer": "Sony", "device_type": "TV", "model_number": "Bravia",
            "button_id": "POWER_ON",
            "button_code": {"format": "DECODED", "protocol": "SAMSUNG32",
                            "frequency_hz": 38000, "bit_length": 32,
                            "data": "e0e040bf"}}
    import contextlib
    import io

    import ir_shared.applog as _applog

    _applog._MIN = 20
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                                  headers={"Idempotency-Key": "learn-key-1"},
                                  body=good), None)
    _applog._MIN = 40
    lines = [json.loads(x) for x in buf.getvalue().splitlines() if x.startswith("{")]
    check("learn records a submission (202)", r["statusCode"] == 202, r["statusCode"])
    learn_data = json.loads(r["body"])["data"]
    check("learn response has integer button_id and no legacy_code",
          "button_id" in learn_data and "legacy_code" not in learn_data, learn_data)
    submitted = [x for x in lines if x.get("message") == "code submitted for review"]
    check("learn logs the submission with ids and counts, no code",
          len(submitted) == 1 and submitted[0]["user_id"] == "ctrl-1"
          and submitted[0]["device_count"] == 1
          and "e0e040bf" not in buf.getvalue().lower(), submitted)
    check("learn emits the CodeSubmitted metric",
          any("CodeSubmitted" in x and "_aws" in x for x in lines))
    learn_audit = [a for a in res.Table("audit").scan()["Items"]
                   if a["action"] == "codes:learn" and a["outcome"] == "SUBMITTED"]
    check("learn is audited as SUBMITTED with the submission id",
          len(learn_audit) == 1 and learn_audit[0]["actor"] == "ctrl-1"
          and len(learn_audit[0]["details"]["submission_id"]) == 32
          and learn_audit[0]["details"]["review_status"] == "PENDING", learn_audit)
    check("learn wrote nothing to the master table",
          res.Table("codes").scan()["Count"] == 0)
    sub_rows = [i for i in res.Table("submissions").scan()["Items"] if "review_status" in i]
    check("learn wrote one PENDING submission",
          [i["review_status"] for i in sub_rows] == ["PENDING"], sub_rows)

    # A retry must carry the identical payload; a different canonical form is
    # a legitimate 409 (payload fingerprint mismatch), covered in test_idempotency.
    r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                              headers={"Idempotency-Key": "learn-key-1"},
                              body=json.loads(json.dumps(good))), None)
    check("learn replays the stored outcome", r["statusCode"] == 202, r["statusCode"])
    check("a replay does not count again",
          [i["submission_count"] for i in res.Table("submissions").scan()["Items"]
           if "review_status" in i] == [1])

    check("learn without a namespace is GENERAL (response and submission)",
          json.loads(r["body"])["data"]["namespace"] == "GENERAL"
          and [i["namespace"] for i in res.Table("submissions").scan()["Items"]
               if "review_status" in i] == ["GENERAL"])
    tagged = {**good, "button_code": {**good["button_code"], "data": "e0e0807f"},
              "namespace": " acme "}
    r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                              headers={"Idempotency-Key": "learn-key-ns"}, body=tagged), None)
    check("learn with a namespace stores it upper-case", r["statusCode"] == 202
          and json.loads(r["body"])["data"]["namespace"] == "ACME"
          and any(i.get("namespace") == "ACME" for i in res.Table("submissions").scan()["Items"]),
          r["body"])
    r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                              headers={"Idempotency-Key": "learn-key-ns"},
                              body={**tagged, "namespace": "BETA"}), None)
    check("same idempotency key with another namespace is not replayed",
          r["statusCode"] == 409, (r["statusCode"], r["body"]))
    r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                              headers={"Idempotency-Key": "learn-key-1"},
                              body={**good, "namespace": "GENERAL"}), None)
    check("an explicit GENERAL replays an untagged learn (same fingerprint)",
          r["statusCode"] == 202, (r["statusCode"], r["body"]))
    for bad in ("has space", "a#b", "x" * 65, 12):
        r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                                  headers={"Idempotency-Key": "learn-key-bad"},
                                  body={**good, "namespace": bad}), None)
        check(f"learn refuses namespace {bad!r}", r["statusCode"] == 400, r["body"])
    r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                              body=good), None)
    check("learn without an idempotency key is 400", r["statusCode"] == 400)
    r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                              groups="ir:read", body={**good, "device_id": "dev-1"},
                              headers={"Idempotency-Key": "learn-key-2"}), None)
    check("a signed-in user may learn with a device_id",
          r["statusCode"] == 202, r.get("statusCode"))

    # ══ learn failure release ═════════════════════════════════════════════
    import ir_shared.errors as errors

    learn_h = importlib.reload(learn_h)
    body2 = {"manufacturer": "Sony", "device_type": "TV", "model_number": "Bravia",
             "button_id": "NETFLIX",
             "button_code": {"format": "DECODED", "protocol": "SAMSUNG32",
                             "frequency_hz": 38000, "bit_length": 32,
                             "data": "e0e0e01f"}}
    r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                              headers={"Idempotency-Key": "learn-key-9"},
                              body=body2), None)
    check("learn accepts a valid submission", r["statusCode"] == 202, r["statusCode"])

    # A failed mutation releases the claim so a corrected retry can proceed.
    import ir_shared.idempotency as _idem

    released = []
    _idem.fail = lambda *a, **k: released.append(a)
    _idem.claim = lambda *a, **k: {"state": "NEW"}
    _idem.complete = lambda *a, **k: None
    import ir_shared.submissions as _subs

    def _boom(**kwargs):
        raise errors.AppError("INTERNAL_SERVER_ERROR")
    _subs_record = _subs.record
    _subs.record = _boom
    learn_h = importlib.reload(learn_h)
    r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                              headers={"Idempotency-Key": "learn-key-11"},
                              body=body2), None)
    check("failed mutation releases the claim", len(released) == 1, released)
    check("failed mutation returns an error", r["statusCode"] == 500, r["statusCode"])

    def _explode(**kwargs):
        raise RuntimeError("boom")
    _subs.record = _explode
    learn_h = importlib.reload(learn_h)
    r = as_caller(learn_h)(event(method="POST", resource="/api/v1/ir/codes/learn",
                              headers={"Idempotency-Key": "learn-key-12"},
                              body=body2), None)
    check("unexpected mutation failure also releases the claim",
          len(released) == 2, released)
    _subs.record = _subs_record

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
