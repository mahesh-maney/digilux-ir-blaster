"""Versioned dictionary migration + bootstrap (DIC-05, DIC-07, DIC-08).

Runs once per deploy as a custom resource. It is a *migration*, not a dump:

  - The definition and the deployed version are passed in as properties.
  - A control item records the currently applied dictionary version, so the run
    is recorded and a downgrade is refused.
  - IMMUTABILITY (DIC-07): if the table already has a row with the same
    operation_id under a different button_id, the migration ABORTS. It never
    silently rebinds a permanent ID.
  - INSERT-ONLY for existing buttons: a re-run does not overwrite live rows, so
    engineering edits are deliberate and never a deploy side effect.
  - DEACTIVATION (DIC-08): a button absent from the definition is marked
    `is_active=false`, never deleted. Clients may still reference it; the
    catalog stops offering it. Reactivation is the mirror operation.
  - An AUDIT record is written for every migration.

Rollback (`RequestType=Delete`) removes nothing: the dictionary is retained data.
"""
import json
import os
import time
import urllib.request

import boto3
from botocore.exceptions import ClientError

from ir_shared.button_dictionary import seed_records, validate_definition

BUTTONS_TABLE = os.environ["BUTTONS_TABLE"]
AUDIT_TABLE = os.environ.get("AUDIT_TABLE", "")
CONTROL_PK = "~DICTIONARY~"
_ddb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))


def handler(event, context):
    if event.get("RequestType") == "Delete":
        return _send(event, "SUCCESS", {"deleted": False})

    props = event.get("ResourceProperties") or {}
    target_version = int(props.get("DictionaryVersion", 1))

    # A developer-time guard that also runs at deploy time: a bad definition
    # fails the migration instead of writing a corrupt dictionary.
    try:
        validate_definition()
    except ValueError as exc:
        return _send(event, "FAILED", {"error": f"invalid definition: {exc}"})

    records = seed_records(target_version)
    table = _ddb.Table(BUTTONS_TABLE)

    current = _current_version(table)
    if current is not None and target_version < current:
        return _send(event, "FAILED", {
            "error": f"refusing downgrade from version {current} to {target_version}"})

    existing = _all_existing(table)

    # DIC-07: verify the operation_id mapping before writing anything.
    by_id = {int(r["operation_id"]): r["button_id"]
             for r in existing.values()}
    for record in records:
        bound = by_id.get(record["operation_id"])
        if bound is not None and bound != record["button_id"]:
            return _send(event, "FAILED", {
                "error": (f"operation_id {record['operation_id']} is bound to {bound}; "
                          f"definition attempts to bind it to {record['button_id']}. "
                          f"Permanent IDs are never rebound.")})

    inserted, reactivated, unchanged, failed = 0, 0, 0, 0
    defined_ids = set()
    for record in records:
        defined_ids.add(record["button_id"])
        prior = existing.get(record["button_id"])
        try:
            if prior is None:
                table.put_item(Item={**record,
                                     "created_at": _now()},
                               ConditionExpression="attribute_not_exists(button_id)")
                inserted += 1
            elif not prior.get("is_active", True):
                table.update_item(
                    Key={"button_id": record["button_id"]},
                    UpdateExpression="SET is_active = :t, reactivated_version = :v",
                    ExpressionAttributeValues={":t": True, ":v": target_version},
                )
                reactivated += 1
            else:
                unchanged += 1
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            failed += 1

    # DIC-08: defined-but-removed buttons are deactivated, never deleted.
    deactivated = 0
    for button_id, prior in existing.items():
        if button_id in defined_ids or not prior.get("is_active", True):
            continue
        if record_is_definition_row(prior):
            table.update_item(
                Key={"button_id": button_id},
                UpdateExpression="SET is_active = :f, deactivated_version = :v",
                ExpressionAttributeValues={":f": False, ":v": target_version},
            )
            deactivated += 1

    # #20: the control row is written LAST, after every button has been
    # applied. If the run dies midway the control version still shows the
    # previous value, so the retry re-applies idempotently rather than
    # believing a half-finished migration succeeded.
    _record_control(table, target_version, current)
    _audit(event, target_version, inserted, reactivated, deactivated, unchanged)

    return _send(event, "SUCCESS", {
        "dictionary_version": target_version,
        "previous_version": current,
        "inserted": inserted,
        "reactivated": reactivated,
        "deactivated": deactivated,
        "unchanged": unchanged,
        "conditional_races": failed,
        "total_defined": len(records),
    })


def record_is_definition_row(item: dict) -> bool:
    """Only dictionary rows are lifecycle-managed; never the control item."""
    return item.get("button_id") not in (None, CONTROL_PK)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _current_version(table):
    item = table.get_item(Key={"button_id": CONTROL_PK},
                          ConsistentRead=True).get("Item")
    return int(item["applied_version"]) if item and "applied_version" in item else None


def _record_control(table, version: int, previous) -> None:
    table.put_item(Item={
        "button_id": CONTROL_PK,
        "applied_version": version,
        "previous_version": previous if previous is not None else 0,
        "applied_at": _now(),
        "is_active": True,
    })


def _all_existing(table) -> dict:
    rows, start = {}, None
    while True:
        kwargs = {"ExclusiveStartKey": start} if start else {}
        resp = table.scan(**kwargs)
        for item in resp.get("Items", []):
            if item.get("button_id") == CONTROL_PK:
                continue
            rows[item["button_id"]] = item
        start = resp.get("LastEvaluatedKey")
        if not start:
            return rows


def _audit(event, version, inserted, reactivated, deactivated, unchanged) -> None:
    if not AUDIT_TABLE:
        return
    try:
        _ddb.Table(AUDIT_TABLE).put_item(Item={
            "record_type": "BUSINESS",
            "sk": f"{_now()}#dictionary-migration",
            "action": "dictionary:migrate",
            "outcome": "SUCCESS",
            "actor": "deploy",
            "target": f"dictionary-v{version}",
            "request_id": event.get("RequestId", ""),
            "details": {"version": version, "inserted": inserted,
                        "reactivated": reactivated, "deactivated": deactivated,
                        "unchanged": unchanged},
        })
    except ClientError:
        # A missing audit must not roll back a correct dictionary migration.
        pass


def _send(event, status, data):
    body = json.dumps({
        "Status": status,
        "Reason": data.get("error", "dictionary migration complete")[:1000],
        "PhysicalResourceId": event.get("PhysicalResourceId")
        or f"ir-button-dictionary-v{data.get('dictionary_version', 0)}",
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "Data": data,
    }).encode("utf-8")
    req = urllib.request.Request(
        event["ResponseURL"], data=body, method="PUT",
        headers={"Content-Type": "", "Content-Length": str(len(body))},
    )
    urllib.request.urlopen(req, timeout=30)
    return data
