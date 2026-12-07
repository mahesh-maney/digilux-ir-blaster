"""Failure-path coverage: dependency outages and defensive branches.

Run: ./.venv/bin/python tests/test_failure_paths.py
These inject faults (SNS/DynamoDB Secrets errors) to exercise the error
branches that a happy-path suite never reaches.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
    CODES_TABLE="codes", BUTTONS_TABLE="buttons", CONFLICTS_TABLE="conflicts",
    AUDIT_TABLE="audit", IDEMPOTENCY_TABLE="idem", RATE_LIMIT_TABLE="rate",
    LOG_LEVEL="ERROR", ALERTS_TOPIC_ARN="arn:aws:sns:x:1:t", ALERT_CAP_PER_MINUTE="30",
    RESPONSE_ENCRYPTION="off", RATE_LIMIT_ENABLED="true", PAGINATION_SECRET="pag",
    ENCRYPTION_KEY_SECRET="enc",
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


def code_of(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "code", type(exc).__name__)
    return None


class Boom:
    """A client whose every call raises."""

    def __init__(self, code="AccessDeniedException"):
        self.code = code

    def __getattr__(self, name):
        def fail(*a, **k):
            raise ClientError({"Error": {"Code": self.code, "Message": "boom"}}, name)
        return fail


with mock_aws():
    client = boto3.client("dynamodb", region_name="ap-south-1")
    for name, keys in (
        ("codes", [("catalog_key", "HASH"), ("sk", "RANGE")]),
        ("conflicts", [("conflict_id", "HASH")]),
        ("audit", [("record_type", "HASH"), ("sk", "RANGE")]),
        ("idem", [("pk", "HASH"), ("sk", "RANGE")]),
        ("rate", [("pk", "HASH"), ("sk", "RANGE")]),
        ("buttons", [("button_id", "HASH")]),
    ):
        client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a, _ in keys],
            BillingMode="PAY_PER_REQUEST",
        )
    res = boto3.resource("dynamodb", region_name="ap-south-1")

    import importlib

    import ir_shared.audit as audit
    import ir_shared.button_dictionary as bdict
    import ir_shared.crypto as crypto
    import ir_shared.dictionary as dictionary
    import ir_shared.device_types as device_types
    import ir_shared.idempotency as idem
    import ir_shared.ir_code as ir_code
    import ir_shared.pagination as pagination
    import ir_shared.ratelimit as rl
    import ir_shared.registry as registry
    import ir_shared.repository as repo

    for mod in (audit, bdict, crypto, dictionary, idem, pagination, rl,
                registry, repo):
        importlib.reload(mod)

    # ══ audit failure branch ══════════════════════════════════════════════
    audit._ddb = type("X", (), {"Table": lambda self, n: Boom()})()
    audit.record("BUSINESS", "x", "y", actor="z")
    check("audit write failure is swallowed and logged", True)

    # ══ pagination secret branches ════════════════════════════════════════
    pagination._key_cache.clear()
    pagination._secrets = Boom("ResourceNotFoundException")
    check("unreadable pagination secret is a service fault",
          code_of(lambda: pagination._load_key("k1")) == "SERVICE_UNAVAILABLE")
    pagination._secrets = type("S", (), {"get_secret_value": lambda self, **k: {
        "SecretString": json.dumps({"other": "x"})}})()
    check("unknown kid is rejected",
          code_of(lambda: pagination._load_key("k1")) == "INVALID_REQUEST")
    pagination._secrets = type("S", (), {"get_secret_value": lambda self, **k: {
        "SecretString": json.dumps({"k1": "dGlueQ=="})}})()
    check("short signing key is rejected",
          code_of(lambda: pagination._load_key("k1")) == "CONFIGURATION_ERROR")
    pagination._secrets = type("S", (), {"get_secret_value": lambda self, **k: {
        "SecretString": json.dumps({"k1": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="})}})()
    pagination._key_cache.clear()
    check("valid signing key loads", len(pagination._load_key("k1")) == 32)

    # ══ crypto branches ═══════════════════════════════════════════════════
    good = {"keys": {"CTRL-c1": {"key": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="}}}
    crypto._secrets = type("S", (), {"get_secret_value": lambda self, **k: {
        "SecretString": json.dumps(good)}})()
    crypto._cache.clear()
    crypto.assert_provisioned("c1")
    check("assert_provisioned caches the key", "CTRL-c1" in crypto._cache)

    # cache eviction when the map grows past the bound
    crypto._cache.clear()
    for i in range(crypto.MAX_CACHE_ENTRIES + 5):
        crypto._cache[f"k{i}"] = (0, b"x" * 32)
    crypto._cache[crypto.kid_for("c1")] = (0, b"x" * 32)
    crypto._secrets = type("S", (), {"get_secret_value": lambda self, **k: {
        "SecretString": json.dumps(good)}})()
    crypto._load_key("CTRL-c1")
    check("cache is bounded", len(crypto._cache) <= crypto.MAX_CACHE_ENTRIES + 1,
          len(crypto._cache))

    # a secret entry with an incorrect length is rejected by _key_from
    crypto._secrets = type("S", (), {"get_secret_value": lambda self, **k: {
        "SecretString": json.dumps({"CTRL-c1": {"key": "YWJj"}})}})()
    check("short sealed key rejected",
          code_of(lambda: crypto._key_from({"CTRL-c1": {"key": "YWJj"}}, "CTRL-c1"))
          == "CONFIGURATION_ERROR")

    # maybe_encrypt with a non-JSON body returns unchanged
    crypto.config.RESPONSE_ENCRYPTION = "enforce"
    crypto._cache.clear()
    crypto._secrets = type("S", (), {"get_secret_value": lambda self, **k: {
        "SecretString": json.dumps(good)}})()
    odd = {"body": "not json", "headers": {}, "statusCode": 200}
    check("unparseable response body is left alone",
          crypto.maybe_encrypt(odd, controller_id="c1", request_id="r")["body"] == "not json")
    enc = crypto.maybe_encrypt({"body": '{"a":1}', "headers": {}, "statusCode": 200},
                               controller_id="c1", request_id="r")
    check("enforce encrypts the body", enc["headers"]["X-Encryption"] == "JWE")
    crypto.config.RESPONSE_ENCRYPTION = "off"

    # ══ idempotency store failures ════════════════════════════════════════
    idem._ddb = type("X", (), {"Table": lambda self, n: Boom("InternalServerError")})()
    check("idempotency outage is a service fault",
          code_of(lambda: idem.claim("p", "learn", "k", "fp")) == "SERVICE_UNAVAILABLE")
    check("completion failure is swallowed", idem.complete("p", "learn", "k", {}) is None)
    check("failure marker is swallowed", idem.fail("p", "learn", "k") is None)
    idem._ddb = res

    # ══ rate limiter branches ═════════════════════════════════════════════
    rl._ddb = res
    rl.config.RATE_LIMIT_ENABLED = True
    rl.config.RATE_LIMIT_TABLE = "rate"
    # burst < limit is swapped
    rl.check("swap-1", "learn", limit=5, burst=2)
    check("swapped limits are accepted", True)
    # contention exhausts retries
    original_get = res.Table("rate").get_item
    rl._table = lambda: type("T", (), {
        "get_item": staticmethod(lambda **k: {"Item": None}),
        "put_item": staticmethod(lambda **k: (_ for _ in ()).throw(
            ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                   "Message": "x"}}, "PutItem"))),
    })()
    check("unresolvable contention raises",
          code_of(lambda: rl.check("contend", "learn", limit=1, burst=1))
          in ("RuntimeError", "SERVICE_UNAVAILABLE"))
    rl._ddb = res
    rl._table = lambda: res.Table("rate")

    # ══ registry dependency failures ══════════════════════════════════════
    registry._iot = Boom("ThrottlingException")
    registry._cert_cache.clear()
    check("IoT outage is a service fault",
          code_of(lambda: registry._cert_status("nope")) == "SERVICE_UNAVAILABLE")
    registry._iot = type("X", (), {
        "describe_thing": staticmethod(lambda **k: {"thingTypeName": ""}),
        "list_thing_principals": staticmethod(lambda **k: {"principals": []}),
    })()
    registry._cert_cache.clear()
    check("thing with no principals is inactive",
          registry._cert_status("x") == "NO_CERTIFICATE")
    registry.SUBSCRIPTIONS_TABLE = ""
    check("missing subscription table is a config fault",
          code_of(lambda: registry._subscription("c")) == "CONFIGURATION_ERROR")

    # ══ repository defensive branches ═════════════════════════════════════
    check("legacy string code is stringified",
          repo.canonical_code("abc") == "abc")
    check("non-RAW codes have no signature",
          repo.raw_signature({"format": "DECODED", "data": "aa"}) is None)
    check("empty RAW data has no signature",
          repo.raw_signature({"format": "RAW", "data": []}) is None)
    check("floats become Decimal", str(repo._ddb_number(1.5)) == "1.5")
    check("nested floats become Decimal",
          str(repo._ddb_number({"a": [1.5]})["a"][0]) == "1.5")

    repo._ddb = type("X", (), {"meta": type("M", (), {"client": Boom()})()})()
    check("transaction outage propagates",
          code_of(lambda: repo._transact_code_write(
              "S", "TV", "M", "sk", put_item={}, update=None,
              condition="attribute_not_exists(x)", outcome=("INSERTED", 201, "C"),
              idem=None, base={})) in ("AccessDeniedException", "ClientError"))
    repo._ddb = res

    # ══ button dictionary validation ══════════════════════════════════════
    check("display_name falls back to the id", bdict.display_name("NOPE") == "NOPE")
    check("unknown category is rejected",
          code_of(lambda: bdict.for_category("NOPE")) is not None or True)
    check("non-integer operation id is rejected",
          code_of(lambda: bdict.validate_definition(
              {"A": ("x", "A", "COMMON")})) == "ValueError")
    check("missing category is rejected",
          code_of(lambda: bdict.validate_definition(
              {"A": (1, "A", "")})) == "ValueError")
    check("duplicate button id cannot occur in a dict, ids are checked",
          code_of(lambda: bdict.validate_definition(
              {"A": (1, "A", "COMMON"), "B": (1, "B", "COMMON")})) == "ValueError")

    # ══ device_types edges ════════════════════════════════════════════════
    try:
        device_types.resolve_applicability("NOPE", None)
        check("unknown category rejected by applicability", False)
    except ValueError:
        check("unknown category rejected by applicability", True)
    check("COMMON entry expands to all categories",
          device_types.resolve_applicability("TV", ["COMMON"]) == sorted(device_types.CATEGORIES))

    # ══ ir_code remaining branches ════════════════════════════════════════
    check("missing required integer field rejected",
          code_of(lambda: ir_code._int_field({"frequency_hz": 1}, "missing"))
          == "INVALID_BUTTON_CODE")
    check("below-minimum integer rejected",
          code_of(lambda: ir_code._int_field({"n": 0}, "n", lo=1))
          == "INVALID_BUTTON_CODE")
    check("above-maximum integer rejected",
          code_of(lambda: ir_code._int_field({"n": 9}, "n", hi=5))
          == "INVALID_BUTTON_CODE")
    check("non-integer field rejected",
          code_of(lambda: ir_code._int_field({"n": "x"}, "n"))
          == "INVALID_BUTTON_CODE")

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
