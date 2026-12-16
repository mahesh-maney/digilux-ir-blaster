"""Tests for genuine-controller verification (registry.py).

Run: ./.venv/bin/python tests/test_registry.py
moto provides IoT things/certificates/policies and DynamoDB subscriptions.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
    LOG_LEVEL="ERROR", CODES_TABLE="a", CONFLICTS_TABLE="b", BUTTONS_TABLE="c", MANUFACTURERS_TABLE="ir-manufacturers",
    SUBSCRIPTIONS_TABLE="subs", CONTROLLER_THING_TYPES="digilux-network-controller",
    CERT_CACHE_SECONDS="0",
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
    iot = boto3.client("iot", region_name="ap-south-1")
    ddb = boto3.client("dynamodb", region_name="ap-south-1")

    ddb.create_table(
        TableName="subs",
        KeySchema=[{"AttributeName": "controllerId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "controllerId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    subs = boto3.resource("dynamodb", region_name="ap-south-1").Table("subs")

    import importlib

    import ir_shared.registry as registry

    registry = importlib.reload(registry)
    registry._iot = iot
    registry._ddb = boto3.resource("dynamodb", region_name="ap-south-1")

    # A thing type must exist before a thing can reference it.
    iot.create_thing_type(thingTypeName="digilux-network-controller")
    iot.create_thing_type(thingTypeName="digilux-zigbee-device")

    def make_controller(name, *, thing_type="digilux-network-controller",
                        cert=True, policy=True, active=True):
        kwargs = {}
        if thing_type:
            kwargs["thingTypeName"] = thing_type
        iot.create_thing(thingName=name, **kwargs)
        if not cert:
            return None
        created = iot.create_keys_and_certificate(setAsActive=active)
        cert_arn = created["certificateArn"]
        iot.attach_thing_principal(thingName=name, principal=cert_arn)
        if policy:
            iot.create_policy(
                policyName=f"pol-{name}",
                policyDocument='{"Version":"2012-10-17","Statement":[]}',
            )
            iot.attach_policy(policyName=f"pol-{name}", target=cert_arn)
        return cert_arn

    def subscribe(cid, status="ACTIVE", expires="2099-01-01T00:00:00Z"):
        subs.put_item(Item={"controllerId": cid, "status": status,
                            "subscriptionExpiresAt": expires})

    # ── happy path ─────────────────────────────────────────────────────────
    make_controller("ctrl-good")
    subscribe("ctrl-good")
    registry._cert_cache.clear()
    result = registry.verify("ctrl-good")
    check("active controller verified", result["registry"] == "ACTIVE"
          and result["entitlement"] == "ACTIVE", result)

    # ── registry failures ──────────────────────────────────────────────────
    registry._cert_cache.clear()
    check("unregistered thing rejected",
          code_of(lambda: registry.verify("nope")) == "CONTROLLER_NOT_AUTHORIZED")

    make_controller("ctrl-nocert", cert=False)
    subscribe("ctrl-nocert")
    registry._cert_cache.clear()
    reason = code_of(lambda: registry.verify("ctrl-nocert"))
    check("thing with no certificate rejected",
          reason == "CONTROLLER_NOT_AUTHORIZED", reason)

    make_controller("ctrl-nopolicy", policy=False)
    subscribe("ctrl-nopolicy")
    registry._cert_cache.clear()
    check("certificate with no policy rejected",
          code_of(lambda: registry.verify("ctrl-nopolicy")) == "CONTROLLER_NOT_AUTHORIZED")

    make_controller("ctrl-inactive", active=False)
    subscribe("ctrl-inactive")
    registry._cert_cache.clear()
    check("inactive certificate rejected",
          code_of(lambda: registry.verify("ctrl-inactive")) == "CONTROLLER_NOT_AUTHORIZED")

    make_controller("ctrl-wrongtype", thing_type="digilux-zigbee-device")
    subscribe("ctrl-wrongtype")
    registry._cert_cache.clear()
    check("wrong thing type rejected",
          code_of(lambda: registry.verify("ctrl-wrongtype")) == "CONTROLLER_NOT_AUTHORIZED")

    # A thing with no type set is accepted (documented pass-through caveat).
    make_controller("ctrl-untyped", thing_type=None)
    subscribe("ctrl-untyped")
    registry._cert_cache.clear()
    try:
        registry.verify("ctrl-untyped")
        check("untyped thing passes through (documented)", True)
    except Exception:
        check("untyped thing passes through (documented)", False)

    # ── entitlement failures ───────────────────────────────────────────────
    make_controller("ctrl-nosub")
    registry._cert_cache.clear()
    check("missing subscription rejected",
          code_of(lambda: registry.verify("ctrl-nosub")) == "CONTROLLER_NOT_AUTHORIZED")

    make_controller("ctrl-suspended")
    subscribe("ctrl-suspended", status="SUSPENDED")
    registry._cert_cache.clear()
    check("suspended subscription rejected",
          code_of(lambda: registry.verify("ctrl-suspended")) == "CONTROLLER_NOT_AUTHORIZED")

    make_controller("ctrl-expired")
    subscribe("ctrl-expired", expires="2000-01-01T00:00:00Z")
    registry._cert_cache.clear()
    check("expired subscription rejected",
          code_of(lambda: registry.verify("ctrl-expired")) == "CONTROLLER_NOT_AUTHORIZED")

    # ── failure detail names the side ──────────────────────────────────────
    registry._cert_cache.clear()
    try:
        registry.verify("ctrl-expired")
    except Exception as exc:
        details = getattr(exc, "details", {}) or {}
        check("rejection names the entitlement reason",
              "entitlement" in str(details.get("reason", "")), details)

    # ── cache behaviour ────────────────────────────────────────────────────
    registry.CERT_CACHE_SECONDS = 60
    registry._cert_cache.clear()
    registry._cert_status("ctrl-good")
    check("certificate status is cached",
          "ctrl-good" in registry._cert_cache)
    # A cached ACTIVE result is reused without a fresh registry call.
    calls = []
    original = registry._evaluate_thing
    registry._evaluate_thing = lambda cid, thing: calls.append(cid) or "ACTIVE"
    try:
        registry._cert_status("ctrl-good")
        check("cached status is reused", calls == [], calls)
    finally:
        registry._evaluate_thing = original

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
