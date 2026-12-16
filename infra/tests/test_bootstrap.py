"""Tests for the dictionary bootstrap custom resource (bootstrap_dictionary).

Run: ./.venv/bin/python tests/test_bootstrap.py

The handler runs behind the CDK `cr.Provider` framework, which reports to
CloudFormation itself. The contract pinned here:

  - success  -> returns {PhysicalResourceId, Data} with string values
  - failure  -> RAISES (the framework turns that into FAILED)
  - never    -> contacts ResponseURL (a second response would race the
                framework's SUCCESS and could hide a refused migration)

moto provides the buttons and audit tables.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_REGION="ap-south-1",
    AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
    BUTTONS_TABLE="buttons", MANUFACTURERS_TABLE="ir-manufacturers", AUDIT_TABLE="audit", STAGING_TABLE="",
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


def event(request_type, version, physical_id=None):
    ev = {
        "RequestType": request_type,
        "ResourceProperties": {"DictionaryVersion": str(version)},
        "StackId": "arn:aws:cloudformation:ap-south-1:0:stack/s/1",
        "RequestId": f"req-{request_type}-{version}",
        "LogicalResourceId": "DictionarySeed",
        # A real URL is present in the provider's payload. The handler must
        # ignore it; a urlopen here would fail the test via the guard below.
        "ResponseURL": "https://example.invalid/should-never-be-called",
    }
    if physical_id:
        ev["PhysicalResourceId"] = physical_id
    return ev


def raises(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return exc
    return None


with mock_aws():
    ddb = boto3.client("dynamodb", region_name="ap-south-1")
    ddb.create_table(
        TableName="buttons",
        KeySchema=[{"AttributeName": "button_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "button_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName="audit",
        KeySchema=[{"AttributeName": "record_type", "KeyType": "HASH"},
                   {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "record_type", "AttributeType": "S"},
                              {"AttributeName": "sk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    res = boto3.resource("dynamodb", region_name="ap-south-1")
    buttons, audit = res.Table("buttons"), res.Table("audit")

    import urllib.request

    def _forbidden(*_a, **_k):
        raise AssertionError("handler contacted ResponseURL")

    urllib.request.urlopen = _forbidden

    from bootstrap_dictionary import handler as h

    h._ddb = res

    # ── no self-reporting ─────────────────────────────────────────────────
    import inspect
    src = inspect.getsource(h)
    check("handler does not import urllib", "urllib" not in src)
    check("handler does not use ResponseURL",
          'event["ResponseURL"]' not in src and "event.get(\"ResponseURL\")" not in src)

    # ── create: seeds the dictionary, returns the provider shape ─────────
    out = h.handler(event("Create", 1), None)
    check("create returns a PhysicalResourceId",
          out.get("PhysicalResourceId") == h.PHYSICAL_ID, out)
    check("create returns Data", isinstance(out.get("Data"), dict), out)
    check("Data values are all strings",
          all(isinstance(v, str) for v in out["Data"].values()), out["Data"])
    check("Data reports 112 inserted", out["Data"].get("inserted") == "112", out["Data"])
    check("previous_version None is stringified to empty",
          out["Data"].get("previous_version") == "", out["Data"])
    check("no top-level Status/Reason leak into the response",
          "Status" not in out and "Reason" not in out, out)

    items = buttons.scan()["Items"]
    control = [i for i in items if i["button_id"] == h.CONTROL_PK]
    check("112 dictionary rows + 1 control row", len(items) == 113, len(items))
    check("control row records version 1",
          control and int(control[0]["applied_version"]) == 1, control)
    audits = audit.scan()["Items"]
    check("migration audit row written",
          any(a.get("action") == "dictionary:migrate" for a in audits), audits)

    # ── update, same version: idempotent, stable physical id ─────────────
    out = h.handler(event("Update", 1, physical_id=h.PHYSICAL_ID), None)
    check("re-run inserts nothing", out["Data"]["inserted"] == "0", out["Data"])
    check("re-run reports all unchanged", out["Data"]["unchanged"] == "112", out["Data"])
    check("update keeps the physical id (no replacement)",
          out["PhysicalResourceId"] == h.PHYSICAL_ID, out)

    out = h.handler(event("Update", 1, physical_id="ir-button-dictionary-v1"), None)
    check("legacy physical id is preserved on update",
          out["PhysicalResourceId"] == "ir-button-dictionary-v1", out)

    # ── downgrade is refused by RAISING ──────────────────────────────────
    buttons.put_item(Item={"button_id": h.CONTROL_PK, "applied_version": 2,
                           "previous_version": 1, "is_active": True})
    exc = raises(lambda: h.handler(event("Update", 1, h.PHYSICAL_ID), None))
    check("downgrade raises", isinstance(exc, h.MigrationError), repr(exc))
    check("downgrade message names both versions",
          exc is not None and "2" in str(exc) and "1" in str(exc), str(exc))
    control = buttons.get_item(Key={"button_id": h.CONTROL_PK})["Item"]
    check("refused downgrade leaves control row untouched",
          int(control["applied_version"]) == 2, control)
    buttons.put_item(Item={"button_id": h.CONTROL_PK, "applied_version": 1,
                           "previous_version": 0, "is_active": True})

    # ── DIC-07: rebinding a permanent operation_id is refused ────────────
    power_on = buttons.get_item(Key={"button_id": "TV_POWER"})["Item"]
    buttons.delete_item(Key={"button_id": "TV_POWER"})
    buttons.put_item(Item={**power_on, "button_id": "LEGACY_POWER"})
    before = len(buttons.scan()["Items"])
    exc = raises(lambda: h.handler(event("Update", 1, h.PHYSICAL_ID), None))
    check("operation_id rebind raises", isinstance(exc, h.MigrationError), repr(exc))
    check("rebind message names the conflict",
          exc is not None and "LEGACY_POWER" in str(exc), str(exc))
    check("refused rebind writes nothing",
          len(buttons.scan()["Items"]) == before
          and "Item" not in buttons.get_item(Key={"button_id": "TV_POWER"}), before)
    buttons.delete_item(Key={"button_id": "LEGACY_POWER"})
    buttons.put_item(Item=power_on)

    # ── invalid definition is refused by RAISING ─────────────────────────
    original = h.validate_definition

    def _bad():
        raise ValueError("duplicate operation_id 7")

    h.validate_definition = _bad
    try:
        exc = raises(lambda: h.handler(event("Update", 1, h.PHYSICAL_ID), None))
        check("invalid definition raises", isinstance(exc, h.MigrationError), repr(exc))
        check("invalid definition keeps the cause",
              exc is not None and "duplicate operation_id 7" in str(exc), str(exc))
    finally:
        h.validate_definition = original

    # ── unexpected DynamoDB error during promotion raises ────────────────
    buttons.delete_item(Key={"button_id": "TV_SOURCE"})
    real_table = h._ddb.Table

    class _Boom:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def put_item(self, **kwargs):
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException",
                                         "Message": "slow down"}}, "PutItem")

    h._ddb.Table = lambda name: _Boom(real_table(name))
    try:
        exc = raises(lambda: h.handler(event("Update", 1, h.PHYSICAL_ID), None))
        check("promotion failure raises", isinstance(exc, h.MigrationError), repr(exc))
        check("promotion failure names the button",
              exc is not None and "TV_SOURCE" in str(exc), str(exc))
    finally:
        h._ddb.Table = real_table

    # ── deactivation and reactivation (DIC-08) ───────────────────────────
    buttons.put_item(Item={"button_id": "RETIRED_X", "operation_id": 9999,
                           "is_active": True})
    out = h.handler(event("Update", 1, h.PHYSICAL_ID), None)
    check("missing row is restored", out["Data"]["inserted"] == "1", out["Data"])
    check("undefined button is deactivated", out["Data"]["deactivated"] == "1", out["Data"])
    retired = buttons.get_item(Key={"button_id": "RETIRED_X"})["Item"]
    check("deactivated, not deleted", retired.get("is_active") is False, retired)

    buttons.update_item(Key={"button_id": "TV_MUTE"},
                        UpdateExpression="SET is_active = :f",
                        ExpressionAttributeValues={":f": False})
    out = h.handler(event("Update", 1, h.PHYSICAL_ID), None)
    check("defined-but-inactive button is reactivated",
          out["Data"]["reactivated"] == "1", out["Data"])

    # ── rows added in review survive a deploy ────────────────────────────
    buttons.put_item(Item={"button_id": "HOTSTAR", "operation_id": 10000,
                           "display_name": "Hotstar", "category": "TV",
                           "applicable_device_types": ["TV"], "is_active": True,
                           "origin": "REVIEW"})
    buttons.put_item(Item={"button_id": "~ALIAS~#PWR", "target_button_id": "TV_POWER"})
    buttons.put_item(Item={"button_id": "~NEXT-OPERATION-ID~", "next_operation_id": 10001})
    out = h.handler(event("Update", 1, h.PHYSICAL_ID), None)
    check("a deploy deactivates no review button, alias or counter",
          out["Data"]["deactivated"] == "0" and out["Data"]["inserted"] == "0", out["Data"])
    check("the review button stays active",
          buttons.get_item(Key={"button_id": "HOTSTAR"})["Item"]["is_active"] is True)
    check("the alias and counter rows are untouched",
          buttons.get_item(Key={"button_id": "~ALIAS~#PWR"})["Item"] ==
          {"button_id": "~ALIAS~#PWR", "target_button_id": "TV_POWER"}
          and buttons.get_item(Key={"button_id": "~NEXT-OPERATION-ID~"})["Item"]
          ["next_operation_id"] == 10001)

    # A seed button may not take a name a reviewer already numbered.
    import ir_shared.button_dictionary as bd
    bd.BUTTONS["HOTSTAR"] = (150, "Hotstar", "TV")
    try:
        exc = raises(lambda: h.handler(event("Update", 2, h.PHYSICAL_ID), None))
    finally:
        del bd.BUTTONS["HOTSTAR"]
    check("seed renumbering a review button aborts",
          isinstance(exc, h.MigrationError) and "HOTSTAR" in str(exc), repr(exc))
    check("the review button keeps its operation_id",
          buttons.get_item(Key={"button_id": "HOTSTAR"})["Item"]["operation_id"] == 10000)

    # Seed operation_ids stay below the review range.
    from ir_shared.button_dictionary import REVIEW_OPERATION_ID_BASE, validate_definition
    try:
        validate_definition({"X": (REVIEW_OPERATION_ID_BASE, "X", "TV")})
        check("a seed operation_id in the review range is refused", False)
    except ValueError as err:
        check("a seed operation_id in the review range is refused", "review" in str(err), err)

    # ── delete removes nothing ───────────────────────────────────────────
    before = len(buttons.scan()["Items"])
    out = h.handler(event("Delete", 1, h.PHYSICAL_ID), None)
    check("delete keeps the physical id", out["PhysicalResourceId"] == h.PHYSICAL_ID, out)
    check("delete reports deleted=False", out["Data"].get("deleted") == "False", out)
    check("delete leaves the dictionary in place",
          len(buttons.scan()["Items"]) == before, before)

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
