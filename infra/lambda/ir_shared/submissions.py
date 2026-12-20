"""Learned-code submissions: the review queue in front of the master table.

A learn never touches the master (codes) table (it only checks it, read-only,
to see whether the button is already approved). It records a submission here;
a reviewer approves or rejects it, and only an approval writes the master.

Item (table {prefix}-submissions, PK submission_id)
    submission_id   hash of catalog key + button + user_id. One row per user
                    per model+button: the same user learning again overwrites
                    this row; a different user gets a different row.
    review_status   PENDING | REJECTED. There is no APPROVED row: approval
                    writes the master and deletes this item.
    queued_at       when the row last entered PENDING (GSI sort key)
    catalog_key, sk the master-table key the code would be written to
    manufacturer, device_type, model_number
    button_id       the dictionary button; until approval this is the learned
                    name (or the button its alias maps to)
    learned_button_id   the name the controller sent, kept for the audit trail
    button_status   KNOWN | NEW_BUTTON at learn time (approve re-checks it)
    operation_id    absent while the button is NEW_BUTTON
    button_decision on approval: AS_LEARNED | CORRECTED | DEVICE_TYPE_ADDED |
                    NEW_BUTTON_CREATED
    button_code, code_hash   the whole payload as sent; code_hash covers every
                    field including metadata
    namespace       GENERAL or a custom tag from the learn; on approval, the
                    namespace written to the master code
    user_id         Cognito sub of the user whose row this is
    first_submitted_at, last_submitted_at
    submission_count    every accepted learn from this user for this button
    device_count, devices_sample   distinct device ids seen (sample bounded)
    reviewed_by, reviewed_by_name, reviewed_at, review_note
    master_action   on approval: INSERTED | ALREADY_MASTER | REPLACED
    last_rejection  {by, at, reason} kept when a rejected code is re-learned
    expires_at      TTL, set per final status from config; absent = kept

GSI status-index: PK review_status, SK queued_at — lists a status, oldest first,
without a Scan.
GSI user-index:   PK user_id, SK catalog_key — download's fallback lookup of a
user's PENDING rows for one model.

Status changes
    learn (new tuple)           -> PENDING (insert)
    learn (row PENDING)         -> overwrite payload, count++, refresh queued_at
    learn (row REJECTED)        -> overwrite, PENDING again, last_rejection kept
    approve                     writes master and DELETES the row
    reject                      PENDING -> REJECTED
"""
import hashlib
import json
import os
import time

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from . import applog, device_types, errors, repository
from .validators import GENERAL_NAMESPACE

STATUS_INDEX = "status-index"
USER_INDEX = "user-index"
STATUSES = ("PENDING", "REJECTED")

# Learn retries a status change that raced another write this many times.
_LEARN_ATTEMPTS = 3
# Device ids kept on a submission row; device_count stays exact up to it.
DEVICE_SAMPLE = 50

_ddb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))


def table_name() -> str:
    name = os.environ.get("SUBMISSIONS_TABLE", "")
    if not name:
        raise errors.AppError("CONFIGURATION_ERROR", "SUBMISSIONS_TABLE is not set")
    return name


def _table():
    return _ddb.Table(table_name())


def retention_days(status: str) -> int | None:
    """Days a row in `status` is kept, from SUBMISSION_RETENTION_DAYS.

    The variable is the JSON of config/<env>.json `submissionRetentionDays`,
    e.g. {"REJECTED": 90}. null, a missing status, or 0 means "keep". PENDING
    rows never expire.
    """
    if status == "PENDING":
        return None
    raw = os.environ.get("SUBMISSION_RETENTION_DAYS", "")
    if not raw:
        return None
    try:
        days = json.loads(raw).get(status)
    except (ValueError, AttributeError):
        applog.error("SUBMISSION_RETENTION_DAYS is not a JSON object")
        return None
    if days in (None, 0):
        return None
    return int(days)


def _expiry(status: str) -> int | None:
    days = retention_days(status)
    return int(time.time()) + days * 86400 if days else None


def submission_id(ck: str, sk: str, user_id: str) -> str:
    """Row identity: one submission per user per model+button."""
    return hashlib.sha256(f"{ck}|{sk}|{user_id}".encode()).hexdigest()[:32]


def _cancelled(exc: ClientError) -> bool:
    return exc.response["Error"]["Code"] in (
        "TransactionCanceledException", "ConditionalCheckFailedException",
        "TransactionConflictException")


def _master_absent_check(ck: str, sk: str) -> dict:
    """Transaction guard: an approval must not land between the read and the
    write. If the master exists the transaction cancels and the learn reports
    the already-approved reply instead of recording a duplicate row."""
    return {"ConditionCheck": {
        "TableName": repository.CODES_TABLE,
        "Key": {"catalog_key": ck, "sk": sk},
        "ConditionExpression": "attribute_not_exists(catalog_key)",
    }}


# ── learn ─────────────────────────────────────────────────────────────────────

def record(*, user_id: str, manufacturer: str, device_type: str,
           model_number: str, button_id: str, button_code, operation_id,
           idem: dict | None = None, completion=None,
           namespace: str = GENERAL_NAMESPACE, learned_button_id: str | None = None,
           button_status: str = "KNOWN", legacy_code: int | None = None,
           device_id: str | None = None, device_verified: bool | None = None,
           device_thing_name: str | None = None,
           device_site_id: str | None = None) -> dict:
    """Record (or overwrite) a learned code for this user. Never writes the
    master table.

    Same user + model + button overwrites the existing row with the latest
    payload; a REJECTED row is reopened to PENDING (last_rejection kept). If a
    master code already exists for the button, nothing is written and
    {"already_approved": True} is returned.

    `completion(result) -> idempotency payload` builds the outcome stored for
    the Idempotency-Key; it is written in the same transaction as the
    submission, so a retry can neither double-count nor lose the outcome.
    """
    ck = repository.catalog_key(manufacturer, device_type, model_number)
    sk = repository.item_sk(button_id)
    sid = submission_id(ck, sk, user_id)
    canonical_device = repository.canonical_device_type(device_type)
    brand = repository.normalize(manufacturer)
    code_hash = repository.code_hash(button_code)

    for _ in range(_LEARN_ATTEMPTS):
        if repository.get_code(manufacturer, device_type, model_number, button_id):
            return {"already_approved": True}

        current = _table().get_item(Key={"submission_id": sid},
                                    ConsistentRead=True).get("Item")
        now = repository._now()
        items = []

        if current is None:
            devices = [device_id] if device_id else []
            fields = repository._ddb_number({
                "submission_id": sid,
                "catalog_key": ck, "sk": sk,
                "manufacturer": manufacturer,
                "device_type": canonical_device,
                "brand": brand,
                "model_number": model_number, "button_id": button_id,
                "learned_button_id": learned_button_id or button_id,
                "button_status": button_status,
                "button_code": button_code,
                "code_hash": code_hash,
                "namespace": namespace,
                "user_id": user_id,
                "first_submitted_by": user_id,
                "last_submitted_by": user_id,
                "first_submitted_at": now,
                "last_submitted_at": now,
                "queued_at": now,
                "review_status": "PENDING",
                "submission_count": 1,
                "device_count": len(devices),
                "devices_sample": list(devices),
            })
            if operation_id is not None:
                fields["operation_id"] = operation_id
            if legacy_code is not None:
                fields["legacy_code"] = legacy_code
            for key, value in (
                    ("device_id", device_id),
                    ("device_verified", device_verified),
                    ("device_thing_name", device_thing_name),
                    ("device_site_id", device_site_id)):
                if value is not None:
                    fields[key] = value
            result = {"submission_id": sid, "review_status": "PENDING",
                      "reopened": False, "submission_count": 1,
                      "device_count": len(devices)}
            items.append({"Put": {
                "TableName": table_name(), "Item": fields,
                "ConditionExpression": "attribute_not_exists(submission_id)",
            }})
        else:
            previous = current.get("review_status")
            reopened = previous == "REJECTED"
            prev_devices = list(current.get("devices_sample") or [])
            device_count = int(current.get("device_count", 0))
            new_device = bool(device_id) and device_id not in prev_devices
            if new_device:
                device_count += 1
            devices = list(prev_devices)
            if new_device and len(devices) < DEVICE_SAMPLE:
                devices.append(device_id)
            result = {"submission_id": sid, "review_status": "PENDING",
                      "reopened": reopened,
                      "submission_count": int(current.get("submission_count", 0)) + 1,
                      "device_count": device_count}

            fields = {
                "catalog_key": ck, "sk": sk,
                "manufacturer": manufacturer,
                "device_type": canonical_device,
                "brand": brand,
                "model_number": model_number, "button_id": button_id,
                "learned_button_id": learned_button_id or button_id,
                "button_status": button_status,
                "button_code": button_code,
                "code_hash": code_hash,
                "namespace": namespace,
                "user_id": user_id,
                "last_submitted_by": user_id,
                "last_submitted_at": now,
                "queued_at": now,
                "device_count": device_count,
                "devices_sample": devices,
            }
            optional = {
                "operation_id": operation_id,
                "legacy_code": legacy_code,
                "device_id": device_id,
                "device_verified": device_verified,
                "device_thing_name": device_thing_name,
                "device_site_id": device_site_id,
            }
            removes = ["reviewed_by", "reviewed_by_name", "reviewed_at",
                       "review_note", "master_action", "expires_at",
                       "superseded_by", "superseded_at"]
            for attr, value in optional.items():
                if value is None:
                    removes.append(attr)
                else:
                    fields[attr] = value
            if reopened:
                fields["last_rejection"] = {
                    "by": current.get("reviewed_by"),
                    "at": current.get("reviewed_at"),
                    "reason": current.get("review_note"),
                }

            names, values, sets = {}, {":one": 1, ":prev": previous}, []
            for index, (attr, value) in enumerate(fields.items()):
                name, placeholder = f"#f{index}", f":v{index}"
                names[name] = attr
                values[placeholder] = repository._ddb_number(value)
                sets.append(f"{name} = {placeholder}")
            names["#s"] = "review_status"
            sets.append("#s = :pending")
            values[":pending"] = "PENDING"
            expression = "SET " + ", ".join(sets) + " ADD submission_count :one"
            if removes:
                remove_names = []
                for index, attr in enumerate(removes):
                    alias = f"#r{index}"
                    names[alias] = attr
                    remove_names.append(alias)
                expression += " REMOVE " + ", ".join(remove_names)
            items.append({"Update": {
                "TableName": table_name(), "Key": {"submission_id": sid},
                "UpdateExpression": expression,
                "ConditionExpression": "#s = :prev",
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values,
            }})

        items.append(_master_absent_check(ck, sk))
        if idem and completion:
            from . import idempotency

            items.append({"Put": {
                "TableName": os.environ.get("IDEMPOTENCY_TABLE", ""),
                "Item": idempotency.completion_item(
                    idem["principal"], idem["route"], idem["key"],
                    completion(result), idem["fingerprint"]),
            }})

        try:
            _ddb.meta.client.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if _cancelled(exc):
                # An approval may have landed; report it rather than retrying.
                if repository.get_code(manufacturer, device_type, model_number,
                                       button_id):
                    return {"already_approved": True}
                continue  # another learn changed the row; re-read
            raise
        result["completion_recorded"] = bool(idem and completion)
        return result

    raise errors.AppError("SERVICE_UNAVAILABLE",
                          "The submission is being updated; retry the request")


def list_pending_for_user(user_id: str, catalog_key_value: str,
                          button_id: str | None = None) -> list[dict]:
    """A user's PENDING rows for one model (download fallback)."""
    condition = (Key("user_id").eq(user_id)
                 & Key("catalog_key").eq(catalog_key_value))
    flt = Attr("review_status").eq("PENDING")
    if button_id:
        flt = flt & Attr("sk").eq(repository.item_sk(button_id))
    kwargs = {"IndexName": USER_INDEX, "KeyConditionExpression": condition,
              "FilterExpression": flt}
    items: list[dict] = []
    while True:
        resp = _table().query(**kwargs)
        items.extend(resp.get("Items", []))
        start = resp.get("LastEvaluatedKey")
        if not start:
            return items
        kwargs["ExclusiveStartKey"] = start


# ── review reads ──────────────────────────────────────────────────────────────

def get(sid: str) -> dict:
    item = _table().get_item(Key={"submission_id": sid}, ConsistentRead=True).get("Item")
    if not item:
        raise errors.AppError("SUBMISSION_NOT_FOUND", details={"submission_id": sid})
    return item


def list_by_status(status: str, limit: int, start: dict | None = None,
                   brand: str | None = None, device_type: str | None = None):
    """One page of a status, oldest first. Filters apply within the page, so
    a filtered page can hold fewer than `limit` rows; follow next_token."""
    kwargs = {"IndexName": STATUS_INDEX,
              "KeyConditionExpression": Key("review_status").eq(status),
              "Limit": limit}
    flt = None
    if brand:
        flt = Attr("brand").eq(brand)
    if device_type:
        cond = Attr("device_type").eq(device_type)
        flt = cond if flt is None else flt & cond
    if flt is not None:
        kwargs["FilterExpression"] = flt
    if start:
        kwargs["ExclusiveStartKey"] = start
    resp = _table().query(**kwargs)
    return resp.get("Items", []), resp.get("LastEvaluatedKey")


def masters_for(items: list[dict]) -> dict:
    """Current master code for each submission's model+button, keyed by
    (catalog_key, sk). BatchGet, at most 100 keys per call."""
    keys = list({(i["catalog_key"], i["sk"]) for i in items})
    found = {}
    for start in range(0, len(keys), 100):
        request = {repository.CODES_TABLE: {
            "Keys": [{"catalog_key": ck, "sk": sk} for ck, sk in keys[start:start + 100]],
            "ConsistentRead": True}}
        while request:
            resp = repository._ddb.batch_get_item(RequestItems=request)
            for item in resp.get("Responses", {}).get(repository.CODES_TABLE, []):
                found[(item["catalog_key"], item["sk"])] = item
            request = resp.get("UnprocessedKeys") or None
    return found


def compare(item: dict, master: dict | None) -> str:
    """NO_MASTER | SAME_AS_MASTER | DIFFERS_FROM_MASTER."""
    if not master:
        return "NO_MASTER"
    if repository.codes_equivalent(master, item.get("button_code")):
        return "SAME_AS_MASTER"
    return "DIFFERS_FROM_MASTER"


# ── review writes ─────────────────────────────────────────────────────────────

def namespace_of(item: dict | None) -> str:
    """A code's namespace; rows written before namespaces existed are GENERAL."""
    return (item or {}).get("namespace") or GENERAL_NAMESPACE


def _master_item(item: dict, reviewer: dict, now: str, sid: str,
                 replacing: dict | None, namespace: str) -> dict:
    master = {
        "catalog_key": item["catalog_key"], "sk": item["sk"],
        "manufacturer": item["manufacturer"], "device_type": item["device_type"],
        "brand": item["brand"], "model_number": item["model_number"],
        "button_id": item["button_id"], "operation_id": item["operation_id"],
        "code_hash": item["code_hash"],
        "button_code": item["button_code"],
        "namespace": namespace,
        # User ids are recorded for auditing (first learner, latest learner).
        "created_by_user_id": item.get("user_id") or item.get("first_submitted_by"),
        "first_learned_by": item.get("first_submitted_by"),
        "last_learned_by": item.get("last_submitted_by"),
        "submission_count": item.get("submission_count", 1),
        "created_at": item.get("first_submitted_at", now), "updated_at": now,
        "approved_submission_id": sid,
        "approved_by": reviewer["principal"], "approved_at": now,
    }
    for source, target in (
            ("device_id", "created_by_device_id"),
            ("device_verified", "device_verified"),
            ("device_thing_name", "device_thing_name"),
            ("device_site_id", "device_site_id")):
        if item.get(source) is not None:
            master[target] = item[source]
    if item.get("legacy_code") is not None:
        master["legacy_code"] = item["legacy_code"]
    if replacing:
        master["replaced_code_hash"] = replacing.get("code_hash")
    return master


def _button_decision(item: dict, button_id: str | None, new_button: dict | None,
                     add_device_type: bool, reviewer: dict, sid: str, now: str):
    """The dictionary button an approval writes the code under.

    Returns (button_id, operation_id, decision, buttons-table writes,
    legacy_code). The writes join the approval transaction, so a new button,
    an alias or an added device type exists exactly when the master code does.
    """
    from . import dictionary

    learned = item.get("learned_button_id") or item["button_id"]
    device_type = item["device_type"]
    principal = reviewer["principal"]

    def remember(target):
        # Map the learned name only when it isn't itself a dictionary button.
        if learned != target and dictionary.lookup(learned) is None:
            return [dictionary.alias_write(learned, target, principal, sid, now)]
        return []

    if new_button:
        name = new_button.get("button_id") or item["button_id"]
        if device_type not in new_button["device_types"]:
            raise errors.AppError(
                "INVALID_REQUEST",
                f"new_button.device_types must include this code's device type {device_type}",
                details={"field": "new_button.device_types", "device_type": device_type})
        op_id, writes = dictionary.new_button_writes(
            name, new_button["display_name"], new_button["device_types"], principal, sid, now)
        return name, op_id, "NEW_BUTTON_CREATED", writes + remember(name), None

    if button_id:
        entry = dictionary.lookup(button_id)
        if entry is None:
            raise errors.AppError("INVALID_BUTTON_ID", f"Unknown button_id: {button_id}",
                                  details={"button_id": button_id,
                                           "hint": "Use new_button to add it"})
        writes = []
        decision = "CORRECTED" if entry["button_id"] != learned else "AS_LEARNED"
        if not dictionary._applies(entry, device_type):
            if not add_device_type:
                raise errors.AppError(
                    "INVALID_BUTTON_ID",
                    f"{button_id} is not for device type {device_type}",
                    details={"button_id": button_id, "device_type": device_type,
                             "applicable_device_types": entry.get("applicable_device_types"),
                             "hint": "Approve with add_device_type=true to extend it"})
            writes.append({"Update": {
                "TableName": repository.BUTTONS_TABLE, "Key": {"button_id": entry["button_id"]},
                "UpdateExpression": "SET applicable_device_types = list_append("
                                    "applicable_device_types, :dt), updated_by = :by,"
                                    " updated_at = :t",
                "ConditionExpression": "operation_id = :op AND "
                                       "NOT contains(applicable_device_types, :d)",
                "ExpressionAttributeValues": {":dt": [device_type], ":d": device_type,
                                              ":by": principal, ":t": now,
                                              ":op": entry["operation_id"]}}})
            decision = "DEVICE_TYPE_ADDED"
        return (entry["button_id"], int(entry["operation_id"]), decision,
                writes + remember(entry["button_id"]),
                entry.get("legacy_code"))

    known = dictionary.classify(item["button_id"], device_type)
    if known["status"] != dictionary.KNOWN:
        raise errors.AppError("BUTTON_DECISION_REQUIRED", details={
            "submission_id": sid, "learned_button_name": learned,
            "device_type": device_type,
            "hint": "Approve with button_id (an existing button), button_id plus "
                    "add_device_type=true, or new_button {display_name, device_types}"})
    decision = "AS_LEARNED" if known["button_id"] == learned else "CORRECTED"
    return (known["button_id"], known["operation_id"], decision, [],
            known.get("legacy_code"))


def approve(sid: str, reviewer: dict, note: str | None, replace_master: bool,
            namespace: str | None = None, button_id: str | None = None,
            new_button: dict | None = None, add_device_type: bool = False,
            manufacturer: str | None = None, device_type: str | None = None,
            model_number: str | None = None) -> dict:
    """PENDING -> master written, submission row DELETED, in one transaction.

    The master code's namespace is `namespace` when the reviewer gives one;
    otherwise the submission's (INSERTED, REPLACED) or the master's own
    (ALREADY_MASTER: approving the same code again doesn't re-tag it).
    The applied namespace is also recorded in the response item.

    Optional `manufacturer`, `device_type` and `model_number` are approval-time
    corrections: the master, its catalog markers and the response carry the
    corrected values, while the submitted row is what the device sent. The
    original values are returned under "corrections" for the audit trail.

    Returns {"master_action": INSERTED | ALREADY_MASTER | REPLACED,
             "previous_master": item or None, "submission": response item,
             "corrections": {field: {"from": ..., "to": ...}}}.
    """
    item = get(sid)
    if item["review_status"] != "PENDING":
        raise errors.AppError("SUBMISSION_ALREADY_REVIEWED",
                              details={"submission_id": sid,
                                       "review_status": item["review_status"],
                                       "reviewed_by": item.get("reviewed_by"),
                                       "reviewed_at": item.get("reviewed_at")})

    original = {"manufacturer": item.get("manufacturer"),
                "device_type": item.get("device_type"),
                "model_number": item.get("model_number")}
    updates = {}
    if manufacturer is not None and manufacturer.strip() != item.get("manufacturer"):
        updates["manufacturer"] = manufacturer.strip()
    if device_type is not None:
        canonical = device_types.canonical(device_type)
        if not device_types.is_supported(canonical):
            raise errors.AppError("DEVICE_TYPE_NOT_FOUND",
                                  details={"field": "device_type",
                                           "device_type": device_type})
        if canonical != item.get("device_type"):
            updates["device_type"] = canonical
    if model_number is not None and model_number.strip() != item.get("model_number"):
        updates["model_number"] = model_number.strip()
    corrections = {}
    if updates:
        item = {**item, **updates}
        item["catalog_key"] = repository.catalog_key(
            item["manufacturer"], item["device_type"], item["model_number"])
        item["brand"] = repository.normalize(item["manufacturer"])
        for field in ("manufacturer", "device_type", "model_number"):
            if item.get(field) != original[field]:
                corrections[field] = {"from": original[field], "to": item.get(field)}

    now = repository._now()
    target, op_id, decision, button_writes, legacy = _button_decision(
        item, button_id, new_button, add_device_type, reviewer, sid, now)
    item_hash = item.get("code_hash") or repository.code_hash(item.get("button_code"))
    # From here on the submission is the code under its approved button.
    item = {**item, "button_id": target, "sk": repository.item_sk(target),
            "operation_id": op_id, "legacy_code": legacy}

    key = {"catalog_key": item["catalog_key"], "sk": item["sk"]}
    master = repository.codes_table().get_item(Key=key, ConsistentRead=True).get("Item")
    relation = compare(item, master)
    if relation == "DIFFERS_FROM_MASTER" and not replace_master:
        raise errors.AppError("MASTER_CODE_EXISTS", details={
            "submission_id": sid,
            "submitted_code": item["button_code"],
            "master_code": master.get("button_code"),
            "master_approved_by": master.get("approved_by"),
            "master_approved_at": master.get("approved_at") or master.get("created_at"),
            "hint": "Approve again with replace_master=true to replace it, "
                    "or reject this submission"})

    action = {"NO_MASTER": "INSERTED", "SAME_AS_MASTER": "ALREADY_MASTER",
              "DIFFERS_FROM_MASTER": "REPLACED"}[relation]
    applied = namespace or namespace_of(master if action == "ALREADY_MASTER" else item)
    reviewed_name = reviewer.get("email") or reviewer.get("username", "")
    # Approval removes the transactional row: no APPROVED rows are kept.
    transact = [{
        "Delete": {
            "TableName": table_name(), "Key": {"submission_id": sid},
            "ConditionExpression": "#s = :pending AND code_hash = :h",
            "ExpressionAttributeNames": {"#s": "review_status"},
            "ExpressionAttributeValues": {":pending": "PENDING", ":h": item_hash},
        }
    }] + button_writes

    if action == "INSERTED":
        transact.append({"Put": {
            "TableName": repository.CODES_TABLE,
            "Item": _master_item(item, reviewer, now, sid, None, applied),
            "ConditionExpression": "attribute_not_exists(catalog_key)"}})
        for marker_key, marker in repository._catalog_markers(
                item["manufacturer"], item["device_type"], item["model_number"]):
            transact.append({"Put": {"TableName": repository.CODES_TABLE,
                                     "Item": {**marker_key, **marker}}})
    elif action == "ALREADY_MASTER":
        transact.append({"Update": {
            "TableName": repository.CODES_TABLE, "Key": key,
            "UpdateExpression": "SET updated_at = :t, last_learned_by = :c,"
                                " approved_by = :by, approved_at = :t,"
                                " approved_submission_id = :sid, #ns = :ns",
            "ConditionExpression": "code_hash = :h",
            "ExpressionAttributeNames": {"#ns": "namespace"},
            "ExpressionAttributeValues": {":t": now, ":c": item.get("last_submitted_by"),
                                          ":by": reviewer["principal"], ":sid": sid,
                                          ":h": master["code_hash"], ":ns": applied}}})
    else:
        replacement = _master_item(item, reviewer, now, sid, master, applied)
        replacement["created_at"] = master.get("created_at", now)
        transact.append({"Put": {
            "TableName": repository.CODES_TABLE, "Item": replacement,
            "ConditionExpression": "code_hash = :h",
            "ExpressionAttributeValues": {":h": master["code_hash"]}}})

    try:
        _ddb.meta.client.transact_write_items(TransactItems=transact)
    except ClientError as exc:
        if not _cancelled(exc):
            raise
        return _explain_lost_race(sid, exc)

    # The master write has committed. Give the manufacturer its stable id (the
    # first sighting of a brand usually happens here); a registry failure must
    # not fail the approval, the catalog read path heals it.
    repository.note_manufacturer(item["manufacturer"])

    updated = {
        **item,
        "review_status": "APPROVED",
        "reviewed_by": reviewer["principal"],
        "reviewed_by_name": reviewed_name,
        "reviewed_at": now,
        "review_note": note or "",
        "master_action": action,
        "namespace": applied,
        "button_status": "KNOWN",
        "button_decision": decision,
    }
    for stale in ("expires_at", "superseded_by", "superseded_at"):
        updated.pop(stale, None)
    return {"master_action": action,
            "previous_master": master if action == "REPLACED" else None,
            "button_decision": decision, "submission": updated,
            "corrections": corrections}


def _explain_lost_race(sid: str, exc: ClientError):
    """The transaction lost a race: another reviewer decided first, the master
    changed, or the submitting user re-learned the button."""
    item = get(sid)
    if item["review_status"] != "PENDING":
        raise errors.AppError("SUBMISSION_ALREADY_REVIEWED",
                              details={"submission_id": sid,
                                       "review_status": item["review_status"],
                                       "reviewed_by": item.get("reviewed_by"),
                                       "reviewed_at": item.get("reviewed_at")})
    applog.warn("approve lost a race on the master", submission_id=sid,
                error=str(exc))
    raise errors.AppError("SERVICE_UNAVAILABLE",
                          "The master code, the submission or the button dictionary "
                          "changed during approval; review and retry")


def reject(sid: str, reviewer: dict, reason: str) -> dict:
    """PENDING -> REJECTED. The master table is not touched."""
    now = repository._now()
    values = {":pending": "PENDING", ":rejected": "REJECTED",
              ":by": reviewer["principal"], ":name": reviewer.get("email") or reviewer.get("username", ""),
              ":t": now, ":reason": reason}
    sets = ["#s = :rejected", "reviewed_by = :by", "reviewed_by_name = :name",
            "reviewed_at = :t", "review_note = :reason"]
    expires = _expiry("REJECTED")
    if expires:
        values[":exp"] = expires
        sets.append("expires_at = :exp")
    try:
        _table().update_item(
            Key={"submission_id": sid},
            UpdateExpression="SET " + ", ".join(sets),
            ConditionExpression="attribute_exists(submission_id) AND #s = :pending",
            ExpressionAttributeNames={"#s": "review_status"},
            ExpressionAttributeValues=values)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        item = get(sid)  # raises SUBMISSION_NOT_FOUND when absent
        raise errors.AppError("SUBMISSION_ALREADY_REVIEWED",
                              details={"submission_id": sid,
                                       "review_status": item["review_status"],
                                       "reviewed_by": item.get("reviewed_by"),
                                       "reviewed_at": item.get("reviewed_at")})
    return get(sid)
