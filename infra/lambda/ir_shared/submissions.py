"""Learned-code submissions: the review queue in front of the master table.

A learn never touches the master (codes) table (it only checks it, read-only,
to see whether the button is already approved). It records a submission here;
a reviewer approves or rejects it, and only an approval writes the master.

Item (table {prefix}-submissions, PK submission_id)
    submission_id   hash of catalog key + sk + user_id. One row per user
                    per model+button: the same user learning again overwrites
                    this row; a different user gets a different row.
    review_status   PENDING | REJECTED. There is no APPROVED row: approval
                    writes the master and deletes this item.
    catalog_key, sk the master-table key the code would be written to
    manufacturer, device_type, model_number
    button_name     the mapped button (canonical string key)
    button_id       integer SA irCodeValue; absent while the button is unknown
    button_decision on approval: AS_LEARNED | CORRECTED | DEVICE_TYPE_ADDED |
                    NEW_BUTTON_CREATED
    button_code, code_hash   the whole payload as sent; code_hash covers every
                    field including metadata
    namespace       GENERAL or a custom tag from the learn; on approval, the
                    namespace written to the master code
    user_id         Cognito sub of the user whose row this is
    first_submitted_at, last_submitted_at
    submission_count    every accepted learn from this user for this button
    device_id, device_verified, device_thing_name   best-effort ownership info
    reviewed_by, reviewed_by_name, reviewed_at, review_note
    master_action   on approval: INSERTED | ALREADY_MASTER | REPLACED
    last_rejection  {by, at, reason} kept when a rejected code is re-learned
    expires_at      TTL, set per final status from config; absent = kept

GSI status-index-v2: PK review_status, SK last_submitted_at — lists a status,
oldest first, without a Scan.
GSI user-index:   PK user_id, SK catalog_key — download's fallback lookup of a
user's PENDING rows for one model.

Status changes
    learn (new tuple)           -> PENDING (insert)
    learn (row PENDING)         -> overwrite payload, count++, refresh last_submitted_at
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

STATUS_INDEX = "status-index-v2"
USER_INDEX = "user-index"
STATUSES = ("PENDING", "REJECTED")

# Learn retries a status change that raced another write this many times.
_LEARN_ATTEMPTS = 3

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


def manufacturer_name(item: dict) -> str:
    """Display/canonical name from a row storing integer manufacturer."""
    return item.get("brand") or repository.manufacturer_name(item.get("manufacturer")) \
        or str(item.get("manufacturer", ""))


def device_type_name(item: dict) -> str:
    """Canonical device-type name from a row storing integer endpoint code."""
    value = item.get("device_type")
    if isinstance(value, int) or str(value).isdigit():
        return device_types.from_endpoint_code(int(value)) or str(value)
    return repository.canonical_device_type(str(value))


# ── learn ─────────────────────────────────────────────────────────────────────

def record(*, user_id: str, manufacturer: str, device_type: str,
           model_number: str, button_name: str, button_code,
           button_id: int | None = None, manufacturer_id: int | None = None,
           idem: dict | None = None, completion=None,
           namespace: str = GENERAL_NAMESPACE,
           device_id: str | None = None, device_verified: bool | None = None,
           device_thing_name: str | None = None) -> dict:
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
    sk = repository.item_sk(button_name)
    sid = submission_id(ck, sk, user_id)
    canonical_device = repository.canonical_device_type(device_type)
    device_type_code = int(device_types.endpoint_type(canonical_device))
    brand = repository.normalize(manufacturer)
    if manufacturer_id is None:
        manufacturer_id = int(repository.ensure_manufacturer(manufacturer))
    else:
        manufacturer_id = int(manufacturer_id)
    code_hash = repository.code_hash(button_code)

    for _ in range(_LEARN_ATTEMPTS):
        if repository.get_code(manufacturer, device_type, model_number, button_name):
            return {"already_approved": True}

        current = _table().get_item(Key={"submission_id": sid},
                                    ConsistentRead=True).get("Item")
        now = repository._now()
        items = []

        if current is None:
            fields = repository._ddb_number({
                "submission_id": sid,
                "catalog_key": ck, "sk": sk,
                "manufacturer": manufacturer_id,
                "device_type": device_type_code,
                "brand": brand,
                "model_number": model_number, "button_name": button_name,
                "button_code": button_code,
                "code_hash": code_hash,
                "namespace": namespace,
                "user_id": user_id,
                "first_submitted_by": user_id,
                "last_submitted_by": user_id,
                "first_submitted_at": now,
                "last_submitted_at": now,
                "review_status": "PENDING",
                "submission_count": 1,
            })
            if button_id is not None:
                fields["button_id"] = int(button_id)
            for key, value in (
                    ("device_id", device_id),
                    ("device_verified", device_verified),
                    ("device_thing_name", device_thing_name)):
                if value is not None:
                    fields[key] = value
            result = {"submission_id": sid, "review_status": "PENDING",
                      "reopened": False, "submission_count": 1}
            items.append({"Put": {
                "TableName": table_name(), "Item": fields,
                "ConditionExpression": "attribute_not_exists(submission_id)",
            }})
        else:
            previous = current.get("review_status")
            reopened = previous == "REJECTED"
            result = {"submission_id": sid, "review_status": "PENDING",
                      "reopened": reopened,
                      "submission_count": int(current.get("submission_count", 0)) + 1}

            fields = {
                "catalog_key": ck, "sk": sk,
                "manufacturer": manufacturer_id,
                "device_type": device_type_code,
                "brand": brand,
                "model_number": model_number, "button_name": button_name,
                "button_code": button_code,
                "code_hash": code_hash,
                "namespace": namespace,
                "user_id": user_id,
                "last_submitted_by": user_id,
                "last_submitted_at": now,
            }
            optional = {
                "button_id": int(button_id) if button_id is not None else None,
                "device_id": device_id,
                "device_verified": device_verified,
                "device_thing_name": device_thing_name,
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
                                       button_name):
                    return {"already_approved": True}
                continue  # another learn changed the row; re-read
            raise
        result["completion_recorded"] = bool(idem and completion)
        return result

    raise errors.AppError("SERVICE_UNAVAILABLE",
                          "The submission is being updated; retry the request")


def list_pending_for_user(user_id: str, catalog_key_value: str,
                          button_name: str | None = None) -> list[dict]:
    """A user's PENDING rows for one model (download fallback)."""
    condition = (Key("user_id").eq(user_id)
                 & Key("catalog_key").eq(catalog_key_value))
    flt = Attr("review_status").eq("PENDING")
    if button_name:
        flt = flt & Attr("sk").eq(repository.item_sk(button_name))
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
    """One page of a status, oldest first (by last_submitted_at). Filters apply
    within the page, so a filtered page can hold fewer than `limit` rows;
    follow next_token."""
    kwargs = {"IndexName": STATUS_INDEX,
              "KeyConditionExpression": Key("review_status").eq(status),
              "Limit": limit}
    flt = None
    if brand:
        flt = Attr("brand").eq(brand)
    if device_type:
        canonical = repository.canonical_device_type(device_type)
        cond = Attr("device_type").eq(int(device_types.endpoint_type(canonical)))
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


def namespace_of(item: dict | None) -> str:
    """A code's namespace; rows written before namespaces existed are GENERAL."""
    return (item or {}).get("namespace") or GENERAL_NAMESPACE


# ── review writes ─────────────────────────────────────────────────────────────

def _master_item(item: dict, reviewer: dict, now: str,
                 replacing: dict | None, namespace: str) -> dict:
    master = {
        "catalog_key": item["catalog_key"], "sk": item["sk"],
        "manufacturer": int(item["manufacturer"]),
        "device_type": int(item["device_type"]),
        "brand": item["brand"], "model_number": item["model_number"],
        "button_name": item["button_name"],
        "code_hash": item["code_hash"],
        "button_code": item["button_code"],
        "namespace": namespace,
        # User ids are recorded for auditing (first learner, latest learner).
        "created_by_user_id": item.get("user_id") or item.get("first_submitted_by"),
        "first_learned_by": item.get("first_submitted_by"),
        "last_learned_by": item.get("last_submitted_by"),
        "submission_count": item.get("submission_count", 1),
        "created_at": item.get("first_submitted_at", now), "updated_at": now,
        "approved_by": reviewer["principal"], "approved_at": now,
    }
    if item.get("button_id") is not None:
        master["button_id"] = int(item["button_id"])
    if replacing:
        master["replaced_code_hash"] = replacing.get("code_hash")
    return master


def _button_decision(item: dict, button_name: str | None):
    """The mapped button an approval writes the code under.

    Returns (button_name, decision, button_id). Corrections may only choose
    one of the 232 mapped buttons (applicable to the device type).
    """
    from . import dictionary

    learned = item["button_name"]
    device_type = device_type_name(item)

    if button_name:
        entry = dictionary.lookup(button_name)
        if entry is None or not dictionary._applies(entry, device_type):
            raise errors.AppError("INVALID_BUTTON_ID",
                                  f"Unknown or inapplicable button_name: {button_name}",
                                  details={"button_name": button_name,
                                           "device_type": device_type})
        decision = "CORRECTED" if entry["button_name"] != learned else "AS_LEARNED"
        return entry["button_name"], decision, entry.get("button_id")

    known = dictionary.classify(learned, device_type)
    if known["status"] != dictionary.KNOWN:
        raise errors.AppError("BUTTON_DECISION_REQUIRED", details={
            "submission_id": item.get("submission_id"),
            "button_name": learned, "device_type": device_type,
            "hint": "Approve with button_name of a mapped button, or reject this submission."})
    decision = "AS_LEARNED" if known["button_name"] == learned else "CORRECTED"
    return known["button_name"], decision, known.get("button_id")


def approve(sid: str, reviewer: dict, note: str | None, replace_master: bool,
            namespace: str | None = None, button_name: str | None = None,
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

    current_manufacturer = manufacturer_name(item)
    current_device_type = device_type_name(item)
    original = {"manufacturer": current_manufacturer,
                "device_type": current_device_type,
                "model_number": item.get("model_number")}
    updates = {}
    new_manufacturer_name = current_manufacturer
    new_device_type_name = current_device_type
    if manufacturer is not None and manufacturer.strip() and \
            repository.normalize(manufacturer) != item.get("brand"):
        new_manufacturer_name = manufacturer.strip()
        updates["manufacturer"] = int(repository.ensure_manufacturer(new_manufacturer_name))
        updates["brand"] = repository.normalize(new_manufacturer_name)
    if device_type is not None:
        canonical = device_types.canonical(device_type)
        if not device_types.is_supported(canonical):
            raise errors.AppError("DEVICE_TYPE_NOT_FOUND",
                                  details={"field": "device_type",
                                           "device_type": device_type})
        if canonical != current_device_type:
            new_device_type_name = canonical
            updates["device_type"] = int(device_types.endpoint_type(canonical))
    if model_number is not None and model_number.strip() != item.get("model_number"):
        updates["model_number"] = model_number.strip()
    corrections = {}
    if updates:
        item = {**item, **updates}
        item["catalog_key"] = repository.catalog_key(
            new_manufacturer_name, new_device_type_name, item["model_number"])
        if "manufacturer" in updates:
            corrections["manufacturer"] = {"from": current_manufacturer,
                                           "to": new_manufacturer_name}
        if "device_type" in updates:
            corrections["device_type"] = {"from": current_device_type,
                                          "to": new_device_type_name}
        if "model_number" in updates:
            corrections["model_number"] = {"from": original["model_number"],
                                           "to": item["model_number"]}

    now = repository._now()
    target, decision, button_id_value = _button_decision(item, button_name)
    item_hash = item.get("code_hash") or repository.code_hash(item.get("button_code"))
    # From here on the submission is the code under its approved button.
    item = {**item, "button_name": target, "sk": repository.item_sk(target)}
    if button_id_value is None:
        item.pop("button_id", None)
    else:
        item["button_id"] = int(button_id_value)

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
    }]

    if action == "INSERTED":
        transact.append({"Put": {
            "TableName": repository.CODES_TABLE,
            "Item": _master_item(item, reviewer, now, None, applied),
            "ConditionExpression": "attribute_not_exists(catalog_key)"}})
        for marker_key, marker in repository._catalog_markers(
                item["manufacturer"], item["brand"], device_type_name(item),
                item["device_type"], item["model_number"]):
            transact.append({"Put": {"TableName": repository.CODES_TABLE,
                                     "Item": {**marker_key, **marker}}})
    elif action == "ALREADY_MASTER":
        transact.append({"Update": {
            "TableName": repository.CODES_TABLE, "Key": key,
            "UpdateExpression": "SET updated_at = :t, last_learned_by = :c,"
                                " approved_by = :by, approved_at = :t, #ns = :ns",
            "ConditionExpression": "code_hash = :h",
            "ExpressionAttributeNames": {"#ns": "namespace"},
            "ExpressionAttributeValues": {":t": now, ":c": item.get("last_submitted_by"),
                                          ":by": reviewer["principal"],
                                          ":h": master["code_hash"], ":ns": applied}}})
    else:
        replacement = _master_item(item, reviewer, now, master, applied)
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
    repository.note_manufacturer(item["brand"])

    updated = {
        **item,
        "review_status": "APPROVED",
        "reviewed_by": reviewer["principal"],
        "reviewed_by_name": reviewed_name,
        "reviewed_at": now,
        "review_note": note or "",
        "master_action": action,
        "namespace": applied,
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
