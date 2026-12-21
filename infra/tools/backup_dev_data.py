"""On-demand AWS DynamoDB backups for the dev IR-Blaster tables.

Creates one native DynamoDB backup per IR table before a wipe, waits until each
backup is AVAILABLE, and records the backup ARNs in a local manifest. No table
data leaves AWS.

    infra/.venv/bin/python infra/tools/backup_dev_data.py --yes
    infra/.venv/bin/python infra/tools/backup_dev_data.py --delete --yes
"""
import argparse
import json
import os
import sys
import time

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
MANIFEST_DIR = os.path.join(INFRA, ".local", "backups")


def check_account() -> None:
    account = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
    if account != CONFIG["account"]:
        sys.exit(
            f"Refusing: credentials are for account {account}, expected dev {CONFIG['account']}."
        )


def create_backups(yes: bool) -> int:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    if not yes:
        print("Would create on-demand backups:")
        for table in TABLES:
            print(f"  {table} -> {table}-pre-final-mapping-{stamp}")
        print("dry run only; re-run with --yes")
        return 0
    check_account()
    ddb = boto3.client("dynamodb", region_name=REGION)
    created = []
    for table in TABLES:
        name = f"{table}-pre-final-mapping-{stamp}"
        details = ddb.create_backup(TableName=table, BackupName=name)["BackupDetails"]
        created.append({"table": table, "backup_name": name,
                        "backup_arn": details["BackupArn"]})
        print(f"{table}: {details['BackupStatus']} {details['BackupArn']}", flush=True)
    for entry in created:
        while True:
            details = ddb.describe_backup(
                BackupArn=entry["backup_arn"]
            )["BackupDescription"]["BackupDetails"]
            status = details["BackupStatus"]
            if status == "AVAILABLE":
                entry["status"] = status
                entry["size_bytes"] = details.get("BackupSizeBytes")
                print(f"{entry['table']}: AVAILABLE ({entry.get('size_bytes', 0)} bytes)")
                break
            if status != "CREATING":
                raise SystemExit(f"backup failed for {entry['table']}: {status}")
            time.sleep(2)
    os.makedirs(MANIFEST_DIR, exist_ok=True)
    manifest = os.path.join(MANIFEST_DIR, f"ir-native-backups-{stamp}.json")
    with open(manifest, "w", encoding="utf-8") as fh:
        json.dump({"created_at_utc": stamp, "account": CONFIG["account"],
                   "region": REGION, "backups": created}, fh, indent=2)
    print(f"manifest: {manifest}")
    print("delete later with: infra/.venv/bin/python infra/tools/backup_dev_data.py --delete --yes")
    return 0


def delete_backups(yes: bool) -> int:
    if not os.path.isdir(MANIFEST_DIR):
        sys.exit("No backup manifest directory found.")
    manifests = sorted(f for f in os.listdir(MANIFEST_DIR)
                       if f.startswith("ir-native-backups-") and f.endswith(".json"))
    if not manifests:
        sys.exit("No backup manifests found.")
    paths = [os.path.join(MANIFEST_DIR, name) for name in manifests]
    entries = []
    for path in paths:
        entries.extend(json.load(open(path, encoding="utf-8")).get("backups", []))
    for entry in entries:
        print(f"  delete {entry['table']} {entry['backup_arn']}")
    if not yes:
        print("dry run only; re-run with --delete --yes")
        return 0
    check_account()
    ddb = boto3.client("dynamodb", region_name=REGION)
    for entry in entries:
        ddb.delete_backup(BackupArn=entry["backup_arn"])
        print(f"deleted {entry['backup_arn']}")
    for path in paths:
        os.remove(path)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--yes", action="store_true", help="perform the operation")
    ap.add_argument("--delete", action="store_true", help="delete backups from manifests")
    args = ap.parse_args()
    if args.delete:
        return delete_backups(args.yes)
    return create_backups(args.yes)


if __name__ == "__main__":
    raise SystemExit(main())
