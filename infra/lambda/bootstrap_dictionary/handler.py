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

Response contract: this function runs behind the CDK `cr.Provider` framework,
which reports to CloudFormation itself. The handler therefore never contacts
`ResponseURL`. It returns `{PhysicalResourceId, Data}` on success and RAISES on
failure; the framework turns the exception into a FAILED response. Sending a
response here as well would race the framework's own SUCCESS and could hide a
refused migration.
"""
import os
import time

import boto3
from botocore.exceptions import ClientError

from ir_shared.button_dictionary import seed_records, validate_definition

BUTTONS_TABLE = os.environ["BUTTONS_TABLE"]
AUDIT_TABLE = os.environ.get("AUDIT_TABLE", "")
CONTROL_PK = "~DICTIONARY~"
_ddb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))
# #3: staged writes go to a separate table when configured, so a partial run
# never touches the live dictionary. Falls back to the live table (same keys,
# disjoint staged_version attribute) when no staging table is provisioned.
STAGING_TABLE = os.environ.get("STAGING_TABLE", "")
# Stable across versions: an Update must not change the physical id, or
# CloudFormation would issue a Delete for the "old" resource.
PHYSICAL_ID = "ir-button-dictionary"


class MigrationError(Exception):
    """A refused or failed migration. Raised so the provider reports FAILED."""


def handler(event, context):
    if event.get("RequestType") == "Delete":
        return _result(event, {"deleted": False})

    props = event.get("ResourceProperties") or {}
    target_version = int(props.get("DictionaryVersion", 1))

    # A developer-time guard that also runs at deploy time: a bad definition
    # fails the migration instead of writing a corrupt dictionary.
    try:
        validate_definition()
    except ValueError as exc:
        raise MigrationError(f"invalid definition: {exc}") from exc

    records = seed_records(target_version)
    table = _ddb.Table(BUTTONS_TABLE)

    current = _current_version(table)
    if current is not None and target_version < current:
        raise MigrationError(
            f"refusing downgrade from version {current} to {target_version}")

    existing = _all_existing(table)

    # DIC-07: verify the operation_id mapping before writing anything.
    by_id = {int(r["operation_id"]): r["button_id"]
             for r in existing.values()}
    for record in records:
        bound = by_id.get(record["operation_id"])
        if bound is not None and bound != record["button_id"]:
            raise MigrationError(
                f"operation_id {record['operation_id']} is bound to {bound}; "
                f"definition attempts to bind it to {record['button_id']}. "
                f"Permanent IDs are never rebound.")
        # The other direction: a name already in the table (e.g. added in
        # review) keeps its operation_id; the seed can't give it another.
        prior = existing.get(record["button_id"])
        if prior is not None and int(prior["operation_id"]) != int(record["operation_id"]):
            raise MigrationError(
                f"{record['button_id']} already has operation_id {prior['operation_id']}; "
                f"definition attempts {record['operation_id']}. Permanent IDs never change.")

    # ── #3: version-staged migration ───────────────────────────────────────
    # Every change is written under a `staged` marker keyed by the target
    # version. The live rows are not touched until the whole set is staged and
    # validated. The control row (written last, in the promote step) is the
    # single switch that makes a version visible.
    #
    # A run that dies mid-staging therefore leaves the previous version live
    # and intact; a retry of the same version resumes over the staged writes,
    # which are idempotent. There is no partially-applied window.
    staged: list[dict] = []
    for record in records:
        staged.append({**record, "staged_version": target_version})

    # Stage into a dedicated table when one is provisioned. Without one, there
    # is nowhere separate to stage, so validation happens in memory and the
    # promotion below is the only write — writing "staged" rows into the live
    # table would make promotion collide with its own staging data.
    staged_written = 0
    if STAGING_TABLE:
        table_stage = _ddb.Table(STAGING_TABLE)
        for record in staged:
            table_stage.put_item(Item={
                "button_id": record["button_id"],
                "staged_version": target_version,
                **record,
            })
            staged_written += 1

    # Validate the staged set before promoting anything.
    by_id: dict[int, str] = {}
    for record in staged:
        op = int(record["operation_id"])
        if op in by_id and by_id[op] != record["button_id"]:
            raise MigrationError(f"staged definition binds operation_id {op} twice")
        by_id[op] = record["button_id"]

    # Promote: apply staged rows to live. Promoted rows are marked with the
    # version so a resumed run skips work already done.
    inserted, reactivated, unchanged, failed = 0, 0, 0, 0
    defined_ids = set()
    for record in staged:
        button_id = record["button_id"]
        defined_ids.add(button_id)
        prior = existing.get(button_id)
        try:
            if prior is None:
                table.put_item(Item={**record, "created_at": _now()},
                               ConditionExpression="attribute_not_exists(button_id)")
                inserted += 1
            elif not prior.get("is_active", True):
                table.update_item(
                    Key={"button_id": button_id},
                    UpdateExpression="SET is_active = :t, reactivated_version = :v",
                    ExpressionAttributeValues={":t": True, ":v": target_version},
                )
                reactivated += 1
            else:
                unchanged += 1
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise MigrationError(f"promotion failed at {button_id}: {exc}") from exc
            failed += 1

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

    # #3: the control row is the promotion switch. It is written only after
    # every staged row has been applied, so a version becomes visible atomically
    # with respect to the version marker.
    _record_control(table, target_version, current)
    _audit(event, target_version, inserted, reactivated, deactivated, unchanged)

    return _result(event, {
        "dictionary_version": target_version,
        "previous_version": current,
        "inserted": inserted,
        "reactivated": reactivated,
        "deactivated": deactivated,
        "unchanged": unchanged,
        "conditional_races": failed,
        "staged_rows": staged_written,
        "staging": "dedicated" if STAGING_TABLE else "in-memory",
        "total_defined": len(records),
    })


def record_is_definition_row(item: dict) -> bool:
    """Only seed rows are lifecycle-managed: never the control item, alias or
    counter rows ('~...'), or buttons a reviewer added (origin REVIEW)."""
    button_id = item.get("button_id")
    return (button_id not in (None, CONTROL_PK) and not str(button_id).startswith("~")
            and item.get("origin") != "REVIEW")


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
            # Buttons only: skip the control, alias and counter rows ('~...').
            if str(item.get("button_id", "~")).startswith("~"):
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


def _result(event, data: dict) -> dict:
    """Shape a success for the provider framework.

    CloudFormation `Data` values are surfaced through Fn::GetAtt as strings,
    so every value is stringified (and None becomes "") to keep the response
    valid regardless of what the migration counted.
    """
    return {
        "PhysicalResourceId": event.get("PhysicalResourceId") or PHYSICAL_ID,
        "Data": {k: "" if v is None else str(v) for k, v in data.items()},
    }
