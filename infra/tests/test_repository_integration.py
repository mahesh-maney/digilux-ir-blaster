"""Repository integration tests against an in-process DynamoDB fake.

REP-11 asks for "real DynamoDB integration tests". Without LocalStack or a
live table this uses moto, which implements DynamoDB's actual condition and
transaction semantics — including the behaviour this file exists to pin down:
a conditional expression inside a transaction cancels the whole transaction.

Run: ./.venv/bin/python tests/test_repository_integration.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))

os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_ACCESS_KEY_ID="test",
    AWS_SECRET_ACCESS_KEY="test", CODES_TABLE="ir-codes",
    BUTTONS_TABLE="ir-buttons", MANUFACTURERS_TABLE="ir-manufacturers", CONFLICTS_TABLE="ir-conflicts",
    LOG_LEVEL="ERROR",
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


GOOD = {"format": "DECODED", "protocol": "SAMSUNG32", "frequency_hz": 38000,
        "bit_length": 32, "data": "e0e040bf", "repeat_count": 0}


def create_tables():
    ddb = boto3.client("dynamodb", region_name="ap-south-1")
    ddb.create_table(
        TableName="ir-codes",
        KeySchema=[{"AttributeName": "catalog_key", "KeyType": "HASH"},
                   {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "catalog_key", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName="ir-conflicts",
        KeySchema=[{"AttributeName": "conflict_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "conflict_id", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName="ir-manufacturers",
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                   {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


with mock_aws():
    create_tables()
    import importlib

    import ir_shared.repository as repo

    repo = importlib.reload(repo)

    def learn(code, button="POWER_ON", model="Bravia", controller="ctrl-1"):
        return repo.upsert_code(
            controller_id=controller, request_id=f"req-{button}",
            manufacturer="Sony", device_type="TV", model_number=model,
            button_id=button, button_code=code, operation_id=1,
        )

    # ── REP-01: the bug this file exists for ────────────────────────────────
    # A second model for the same brand must not be rejected as a conflict,
    # even though the manufacturer and device-type markers already exist.
    first = learn(GOOD, model="Bravia")
    second = learn(GOOD, model="X90J", button="POWER_OFF")
    check("first model inserts", first["action"] == "INSERTED", first)
    check("REP-01 second model of same brand inserts", second["action"] == "INSERTED",
          second)

    # A second button on the same model reuses the model-level markers.
    third = learn(GOOD, model="Bravia", button="VOLUME_UP")
    check("REP-01 second button on same model inserts", third["action"] == "INSERTED",
          third)

    # ── REP-11: classification through real semantics ───────────────────────
    again = learn(GOOD, model="Bravia")
    check("REP-11 same code classifies as UPDATED", again["action"] == "UPDATED",
          again)

    # ── conflict path ───────────────────────────────────────────────────────
    different = dict(GOOD, data="e0e0e01f")
    conflict = learn(different, model="Bravia")
    check("different code classifies as CONFLICT", conflict["action"] == "CONFLICT",
          conflict)

    # ── REP-04: retry deduplication ─────────────────────────────────────────
    repeat = learn(different, model="Bravia")
    check("REP-04 retry yields the same conflict id",
          repeat["conflict_id"] == conflict["conflict_id"],
          (conflict["conflict_id"], repeat["conflict_id"]))

    rows = repo.conflicts_table().scan()["Items"]
    check("REP-04 no duplicate conflict rows", len(rows) == 1, len(rows))

    # ── REP-07: structured storage ──────────────────────────────────────────
    stored = repo.get_code("Sony", "TV", "Bravia", "POWER_ON")
    check("REP-07 code stored as a structured map",
          isinstance(stored["button_code"], dict), type(stored["button_code"]))

    # ── REP-08: exact lookup ────────────────────────────────────────────────
    exact = repo.get_code("Sony", "TV", "Bravia", "POWER")
    check("REP-08 absent button returns nothing", exact is None, exact)
    exact = repo.get_code("Sony", "TV", "Bravia", "POWER_ON")
    check("REP-08 exact button returns the item", exact is not None)

    # ── REP-05: conflict evidence is consistent ─────────────────────────────
    check("REP-05 conflict rows carry the authoritative existing hash",
          all(r.get("existing_code_hash") for r in rows), rows[0])

    # ── REP-10: reconciliation repairs missing markers ──────────────────────
    codes = repo.codes_table()
    codes.delete_item(Key={"catalog_key": "~CATALOG~#SONY#TV", "sk": "M#X90J"})
    before = repo.list_models("Sony", "TV")[0]
    check("REP-10 marker removal hides the model", "X90J" not in before, before)
    result = repo.reconcile_catalog()
    after = repo.list_models("Sony", "TV")[0]
    check("REP-10 reconciliation restores the model", "X90J" in after, after)
    check("REP-10 reconciliation reports work", result["models_reconciled"] >= 1, result)
    check("REP-10 reconcile is idempotent",
          repo.reconcile_catalog()["models_reconciled"] >= 1)

    # ── CAT: manufacturers filtered by device type ───────────────────────────
    repo.upsert_code(controller_id="ctrl-1", request_id="req-ac",
                     manufacturer="Daikin", device_type="AC", model_number="FTKF35",
                     button_id="POWER_ON", button_code=GOOD, operation_id=1)
    check("all manufacturers listed without a filter",
          {"SONY", "DAIKIN"} <= set(repo.list_manufacturers()[0]))
    check("TV filter lists only TV manufacturers",
          repo.list_manufacturers(device_type="TV")[0] == ["SONY"],
          repo.list_manufacturers(device_type="TV"))
    check("AC filter lists only AC manufacturers",
          repo.list_manufacturers(device_type="air conditioner")[0] == ["DAIKIN"],
          repo.list_manufacturers(device_type="AC"))
    check("type with no codes lists nothing",
          repo.list_manufacturers(device_type="FAN")[0] == [])
    codes.delete_item(Key={"catalog_key": "~CATALOG~#~TYPE~#AC", "sk": "M#DAIKIN"})
    check("by-type marker removal hides the manufacturer",
          repo.list_manufacturers(device_type="AC")[0] == [])
    repo.reconcile_catalog()
    check("reconciliation restores the by-type marker",
          repo.list_manufacturers(device_type="AC")[0] == ["DAIKIN"])

    # ── manufacturer ids: allocated on write, stable, self-healing ──────────
    sony = repo.get_manufacturer("Sony")
    check("a master write allocated a manufacturer id",
          sony and int(sony["manufacturer_id"]) >= 1, sony)
    check("ensure is idempotent for the same name",
          repo.ensure_manufacturer("SONY") == int(sony["manufacturer_id"]))
    fresh = repo.ensure_manufacturer("Brand New")
    check("a new name gets a fresh id",
          fresh > int(sony["manufacturer_id"]), (fresh, sony["manufacturer_id"]))
    ids = repo.manufacturer_ids(["Sony", "Daikin"])
    check("ids map back by name",
          set(ids) == {"Sony", "Daikin"} and all(isinstance(v, int) for v in ids.values()),
          ids)
    healed = repo.manufacturer_ids(["Never Seen"])
    check("a read allocates a missing id", isinstance(healed["Never Seen"], int), healed)
    check("an id resolves back to its name",
          repo.manufacturer_name(int(sony["manufacturer_id"])) == "SONY"
          and repo.manufacturer_name(int(ids["Daikin"])) == "DAIKIN")
    check("an unknown id resolves to nothing", repo.manufacturer_name(999999) is None)

    # ── button_code metadata is part of the code identity ───────────────────
    meta_learn = lambda meta, rid: repo.upsert_code(
        controller_id="ctrl-meta", request_id=rid, manufacturer="Meta",
        device_type="TV", model_number="M1", button_id="POWER_ON",
        button_code={**GOOD, "metadata": meta}, operation_id=1)
    first_meta = meta_learn({"a": 1, "keep": "x"}, "meta-1")
    second_meta = meta_learn({"a": 2, "b": 3}, "meta-2")
    stored = repo.get_code("Meta", "TV", "M1", "POWER_ON")
    check("a different metadata payload is a CONFLICT (metadata is identity)",
          first_meta["action"] == "INSERTED" and second_meta["action"] == "CONFLICT",
          (first_meta, second_meta))
    check("the master keeps the first metadata payload",
          stored["button_code"]["metadata"] == {"a": 1, "keep": "x"},
          stored["button_code"].get("metadata"))
    check("metadata changes the code hash",
          stored["code_hash"] == repo.code_hash({**GOOD, "metadata": {"a": 1, "keep": "x"}})
          and stored["code_hash"] != repo.code_hash(GOOD))
    same_meta = meta_learn({"a": 1, "keep": "x"}, "meta-3")
    check("identical payload again is an UPDATE",
          same_meta["action"] == "UPDATED", same_meta)

    # ── REP-09: distinct identifiers stay distinct ──────────────────────────
    check("REP-09 'A_B' and 'A B' are different identities",
          repo.normalize("A_B") != repo.normalize("A B"),
          (repo.normalize("A_B"), repo.normalize("A B")))
    check("REP-09 case and spacing collapse",
          repo.normalize("Sony  Corp") == repo.normalize("SONY CORP"))

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
