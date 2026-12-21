"""Full wipe of IR-Blaster feature data in the dev account.

Dry-run by default: prints the row count per table only. Pass --yes to delete.

Wipes every IR-Blaster table so the final button mapping can be reimported
cleanly by the next deploy's bootstrap:

  digilux-ir-buttons       (dictionary + control/alias/counter rows)
  digilux-ir-manufacturers (manufacturer registry)
  digilux-ir-codes         (approved master rows + catalog markers)
  digilux-ir-submissions   (pending/rejected/approved submission rows)
  digilux-ir-conflicts     (conflict rows)
  digilux-ir-audit         (audit rows)
  digilux-ir-idempotency   (idempotency rows)
  digilux-ir-ratelimit     (rate-limit counters)

This tool NEVER touches platform tables (digilux_controller_subscriptions,
digilux_device_data, digilux_device_inventory). It refuses to run unless the
credentials belong to the dev account in config/dev.json.

    infra/.venv/bin/python infra/tools/reset_dev_data.py          # dry run
    infra/.venv/bin/python infra/tools/reset_dev_data.py --yes    # delete ALL
"""
import argparse
import json
import os
import sys

import boto3

INFRA = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = json.load(open(os.path.join(INFRA, "config", "dev.json")))
REGION = CONFIG["region"]
PREFIX = CONFIG["namePrefix"]
TABLES = [
    f"{PREFIX}-buttons",
    f"{PREFIX}-manufacturers",
    f"{PREFIX}-codes",
    f"{PREFIX}-submissions",
    f"{PREFIX}-conflicts",
    f"{PREFIX}-audit",
    f"{PREFIX}-idempotency",
    f"{PREFIX}-ratelimit",
]


def check_account() -> None:
    account = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
    if account != CONFIG["account"]:
        sys.exit(
            f"Refusing: credentials are for account {account}, expected dev {CONFIG['account']}."
        )


def scan_all(table):
    start = None
    while True:
        kwargs = {}
        if start:
            kwargs["ExclusiveStartKey"] = start
        resp = table.scan(**kwargs)
        yield from resp.get("Items", [])
        start = resp.get("LastEvaluatedKey")
        if not start:
            return


def _keys(table):
    return [k["AttributeName"] for k in table.key_schema]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--yes", action="store_true", help="actually delete every row")
    args = ap.parse_args()
    check_account()
    ddb = boto3.resource("dynamodb", region_name=REGION)
    for name in TABLES:
        table = ddb.Table(name)
        items = list(scan_all(table))
        print(f"{name}: {len(items)} rows")
        if not args.yes:
            continue
        deleted = 0
        keys = _keys(table)
        with table.batch_writer() as batch:
            for item in items:
                batch.delete_item(Key={k: item[k] for k in keys})
                deleted += 1
        print(f"{name}: deleted {deleted}")
    if not args.yes:
        print("dry run only; re-run with --yes to delete ALL IR-Blaster data")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
