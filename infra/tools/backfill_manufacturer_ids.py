"""Allocate stable manufacturer ids for every manufacturer that has codes.

The registry lives in its own table (`<prefix>-manufacturers`). Ids are also
allocated lazily: a master write calls `repository.note_manufacturer`, and the
catalog read path allocates any id it finds missing. This tool makes the
assignment for existing data deterministic (alphabetical, from the counter)
without waiting for a list request or a re-approval.

Usage:
    infra/.venv/bin/python infra/tools/backfill_manufacturer_ids.py --dry-run
    infra/.venv/bin/python infra/tools/backfill_manufacturer_ids.py --yes

Dry run is the default view; nothing is written without --yes.
"""
import argparse
import json
import os
import sys
from pathlib import Path

INFRA = Path(__file__).resolve().parents[1]
CONFIG = json.load(open(INFRA / "config" / "dev.json"))
PREFIX = CONFIG["namePrefix"]

os.environ.setdefault("AWS_REGION", CONFIG["region"])
os.environ.setdefault("AWS_DEFAULT_REGION", CONFIG["region"])
os.environ.update(
    CODES_TABLE=f"{PREFIX}-codes", BUTTONS_TABLE=f"{PREFIX}-buttons",
    CONFLICTS_TABLE=f"{PREFIX}-conflicts",
    MANUFACTURERS_TABLE=f"{PREFIX}-manufacturers", LOG_LEVEL="ERROR",
)
sys.path.insert(0, str(INFRA / "lambda"))

from ir_shared import repository  # noqa: E402


def manufacturers_with_codes() -> list[str]:
    """Every manufacturer in the catalog marker partition, sorted."""
    table = repository.codes_table()
    kwargs = {
        "KeyConditionExpression": "catalog_key = :pk AND begins_with(sk, :m)",
        "ExpressionAttributeValues": {
            ":pk": f"{repository.CATALOG_ROOT}#MANUFACTURERS",
            ":m": repository.REGISTRY_ITEM_PREFIX,
        },
    }
    found = []
    while True:
        resp = table.query(**kwargs)
        found.extend(i["brand"] for i in resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return sorted(set(found))


def backfill(write: bool) -> dict:
    names = manufacturers_with_codes()
    allocated, existing = 0, 0
    for name in names:
        current = repository.get_manufacturer(name)
        if current:
            existing += 1
            print(f"  {name}: {int(current['manufacturer_id'])} (existing)")
            continue
        if not write:
            print(f"  {name}: would allocate")
            continue
        new_id = repository.ensure_manufacturer(name)
        allocated += 1
        print(f"  {name}: {new_id} (allocated)")
    return {"manufacturers": len(names), "allocated": allocated, "existing": existing}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--yes", action="store_true",
                    help="write ids (without it, only reports)")
    args = ap.parse_args()
    print(f"account {CONFIG['account']} / {CONFIG['region']} / {PREFIX}")
    summary = backfill(write=args.yes)
    print(json.dumps(summary))
    if not args.yes:
        print("Dry run. Re-run with --yes to allocate the missing ids.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
