"""tools/backfill_manufacturer_ids.py against moto.

Run: ./.venv/bin/python tests/test_backfill_manufacturer_ids.py

Checks the deterministic alphabetical allocation, that the dry run writes
nothing, and that a second run allocates nothing and keeps the same ids.
"""
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.update(AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
                  AWS_DEFAULT_REGION="ap-south-1", AWS_REGION="ap-south-1")

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

PASS, FAIL = 0, []


def check(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append(f"{name} {extra}")


with mock_aws():
    client = boto3.client("dynamodb", region_name="ap-south-1")
    for name, keys in (
        ("digilux-ir-codes", [("catalog_key", "HASH"), ("sk", "RANGE")]),
        ("digilux-ir-manufacturers", [("pk", "HASH"), ("sk", "RANGE")]),
        ("digilux-ir-buttons", [("button_id", "HASH")]),
        ("digilux-ir-conflicts", [("conflict_id", "HASH")]),
    ):
        client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                                  for a, _ in keys],
            BillingMode="PAY_PER_REQUEST")

    codes = boto3.resource("dynamodb", region_name="ap-south-1").Table("digilux-ir-codes")
    for brand in ("COOLCO", "ACME"):
        codes.put_item(Item={"catalog_key": "~CATALOG~#MANUFACTURERS",
                             "sk": f"M#{brand}", "brand": brand})

    spec = importlib.util.spec_from_file_location(
        "backfill_manufacturer_ids",
        os.path.join(ROOT, "tools", "backfill_manufacturer_ids.py"))
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    repo = tool.repository

    check("markers are read alphabetically",
          tool.manufacturers_with_codes() == ["ACME", "COOLCO"])

    dry = tool.backfill(write=False)
    check("dry run allocates nothing",
          dry == {"manufacturers": 2, "allocated": 0, "existing": 0}, dry)
    check("dry run wrote no rows", repo.get_manufacturer("ACME") is None)

    real = tool.backfill(write=True)
    check("backfill allocates one id per manufacturer",
          real == {"manufacturers": 2, "allocated": 2, "existing": 0}, real)
    acme = repo.get_manufacturer("ACME")
    coolco = repo.get_manufacturer("COOLCO")
    check("ids are alphabetical and start at 1",
          int(acme["manufacturer_id"]) == 1 and int(coolco["manufacturer_id"]) == 2,
          (acme, coolco))

    again = tool.backfill(write=True)
    check("a second run is a no-op",
          again == {"manufacturers": 2, "allocated": 0, "existing": 2}, again)
    check("ids did not change",
          int(repo.get_manufacturer("ACME")["manufacturer_id"]) == 1
          and int(repo.get_manufacturer("COOLCO")["manufacturer_id"]) == 2)

print(f"{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
raise SystemExit(1 if FAIL else 0)
