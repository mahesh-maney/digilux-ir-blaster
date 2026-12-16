"""tools/seed_public_codes.py: load, resume, status and remove against moto.

Run: ./.venv/bin/python tests/test_seed_tool.py

Checks that seeding never overwrites or conflicts with an existing code, that
a re-run is a no-op, and that removal deletes only untouched seeded codes and
only the catalog entries with nothing left under them.
"""
import importlib.util
import json
import os
import sys
import tempfile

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


def raw(seed):
    return {"format": "RAW", "frequency_hz": 38000, "timing_unit": "us",
            "starts_with": "MARK", "data": [9000, 4500, 560 + seed, 1690, 560]}


def row(brand, dt, model, button, op, seed):
    return {"manufacturer": brand, "device_type": dt, "model_number": model,
            "button_id": button, "operation_id": op, "button_code": raw(seed),
            "source": {"db": "test"}}


class Args:
    yes = True
    limit = None


with mock_aws():
    ddb = boto3.client("dynamodb")
    for name, keys in (("digilux-ir-codes", [("catalog_key", "HASH"), ("sk", "RANGE")]),
                       ("digilux-ir-conflicts", [("conflict_id", "HASH")]),
                       ("digilux-ir-buttons", [("button_id", "HASH")]),
                       ("digilux-ir-manufacturers", [("pk", "HASH"), ("sk", "RANGE")])):
        ddb.create_table(TableName=name,
                         KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
                         AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                                               for a, _ in keys],
                         BillingMode="PAY_PER_REQUEST")

    spec = importlib.util.spec_from_file_location(
        "seed_tool", os.path.join(ROOT, "tools", "seed_public_codes.py"))
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    repo = tool.repository
    tool._check_account = lambda: "test"

    buttons = boto3.resource("dynamodb").Table("digilux-ir-buttons")
    for r in tool.BD.seed_records(1):
        buttons.put_item(Item=r)
    buttons.put_item(Item={"button_id": "~DICTIONARY~", "applied_version": 1})

    tmp = tempfile.mkdtemp()
    tool.PLAN, tool.MANIFEST, tool.REMOVED = (os.path.join(tmp, n) for n in
                                              ("plan.jsonl", "manifest.jsonl", "removed.jsonl"))
    rows = [row("Acme", "TV", "X1", "TV_POWER", 1, 1),
            row("Acme", "TV", "X1", "TV_VOLUME_UP", 3, 2),
            row("Acme", "TV", "X2", "TV_POWER", 1, 3),
            row("Acme", "TV", "X2", "TV_VOLUME_UP", 3, 4),
            row("Coolco", "AC", "C1", "TV_POWER", 1, 5),
            row("Coolco", "AC", "C1", "DTH_POWER", 6, 6)]
    with open(tool.PLAN, "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)

    # A controller already learned a DIFFERENT power code for Acme X1.
    repo.upsert_code(controller_id="ctrl-real", request_id="r1", manufacturer="Acme",
                     device_type="TV", model_number="X1", button_id="TV_POWER",
                     button_code=tool.ir_code.validate(raw(40)), operation_id=1)

    tool.load(Args())
    manifest = tool._manifest()
    check("load inserts every free button", len(manifest) == 5, len(manifest))
    check("load skips the button that already had a code",
          ("Acme", "X1", "TV_POWER") not in
          {(m["manufacturer"], m["model_number"], m["button_id"]) for m in manifest})
    real = repo.get_code("Acme", "TV", "X1", "TV_POWER")
    check("existing code untouched", real["first_learned_by"] == "ctrl-real"
          and int(real["submission_count"]) == 1)
    check("no conflict rows written",
          ddb.scan(TableName="digilux-ir-conflicts")["Count"] == 0)
    seeded = repo.get_code("Coolco", "AC", "C1", "DTH_POWER")
    check("seeded code attributed to the seed identity",
          seeded["first_learned_by"] == tool.SEED_ID and seeded["operation_id"] == 6)
    names, _ = repo.list_manufacturers()
    check("catalog lists both manufacturers", set(names) == {"ACME", "COOLCO"}, names)
    names, _ = repo.list_manufacturers(device_type="AC")
    check("catalog by type lists the seeded AC brand", names == ["COOLCO"], names)

    tool.load(Args())
    check("re-running load is a no-op", len(tool._manifest()) == 5)

    # Later a controller learns the SAME code as a seeded one: now confirmed.
    out = repo.upsert_code(controller_id="ctrl-2", request_id="r2", manufacturer="Acme",
                           device_type="TV", model_number="X2", button_id="TV_VOLUME_UP",
                           button_code=tool.ir_code.validate(raw(4)), operation_id=3)
    check("learning a seeded code is an UPDATE", out["action"] == "UPDATED")

    tool.status(Args())
    tool.remove(Args())

    check("untouched seeded codes deleted",
          repo.get_code("Coolco", "AC", "C1", "DTH_POWER") is None
          and repo.get_code("Acme", "TV", "X2", "TV_POWER") is None
          and repo.get_code("Acme", "TV", "X1", "TV_VOLUME_UP") is None)
    check("code learned since seeding kept",
          repo.get_code("Acme", "TV", "X2", "TV_VOLUME_UP") is not None)
    check("pre-existing learned code kept",
          repo.get_code("Acme", "TV", "X1", "TV_POWER")["first_learned_by"] == "ctrl-real")
    names, _ = repo.list_manufacturers()
    check("manufacturer with nothing left is removed", names == ["ACME"], names)
    check("its by-type entry is removed",
          repo.list_manufacturers(device_type="AC")[0] == [])
    models, _ = repo.list_models("Acme", "TV")
    check("models with real codes stay listed", sorted(models) == ["X1", "X2"], models)
    check("manifest keeps only the kept code", len(tool._manifest()) == 1)

    tool.remove(Args())
    check("removing again keeps the confirmed code",
          repo.get_code("Acme", "TV", "X2", "TV_VOLUME_UP") is not None)

print(f"{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
