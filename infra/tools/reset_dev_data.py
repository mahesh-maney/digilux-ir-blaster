"""Clear stale IR test data in the dev account for the per-user schema.

Dry-run by default: prints row counts only. Pass --yes to delete.

Wipes:
  digilux-ir-submissions  (old content-addressed rows / marker rows)
  digilux-ir-codes        (old master rows + catalog markers)
  digilux-ir-conflicts    (old conflict rows)

Keeps: buttons dictionary, manufacturers registry, audit, idempotency, rate-limit.

    infra/.venv/bin/python infra/tools/reset_dev_data.py          # dry run
    infra/.venv/bin/python infra/tools/reset_dev_data.py --yes    # delete
"""
import argparse
import sys

import boto3

REGION = "ap-south-1"
TABLES = ["digilux-ir-submissions", "digilux-ir-codes", "digilux-ir-conflicts"]


def scan_all(table):
    start = None
    while True:
        kwargs = {}
        if start:
            kwargs["ExclusiveStartKey"] = start
        resp = table.scan(**kwargs)
        for item in resp.get("Items", []):
            yield item
        start = resp.get("LastEvaluatedKey")
        if not start:
            return


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--yes", action="store_true", help="actually delete rows")
    args = ap.parse_args()
    ddb = boto3.resource("dynamodb", region_name=REGION)
    for name in TABLES:
        table = ddb.Table(name)
        items = list(scan_all(table))
        print(f"{name}: {len(items)} rows")
        if not args.yes:
            continue
        deleted = 0
        with table.batch_writer() as batch:
            for item in items:
                batch.delete_item(Key={k: item[k] for k in _keys(table)})
                deleted += 1
        print(f"{name}: deleted {deleted}")
    if not args.yes:
        print("dry run only; re-run with --yes to delete")
    return 0


def _keys(table):
    key_schema = table.key_schema
    return [k["AttributeName"] for k in key_schema]


if __name__ == "__main__":
    raise SystemExit(main())
