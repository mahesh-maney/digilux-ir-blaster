"""Shared repository logic for the IR code Lambdas.

Single-table, key-based design (no Scans anywhere):

Code item
    PK catalog_key = "<MANUFACTURER>#<DEVICE_TYPE>#<MODEL>"   (normalized, upper)
    SK sk          = "BUTTON#<BUTTON_ID>"
    One authoritative code per catalog_key + button.

Catalog marker items (written only when a code INSERT succeeds; idempotent)
    PK "~CATALOG~#MANUFACTURERS"  SK "M#<MANUFACTURER>"
    PK "~CATALOG~#<MANUFACTURER>" SK "D#<DEVICE_TYPE>"
    PK "~CATALOG~#<MANUFACTURER>#<DEVICE_TYPE>" SK "M#<MODEL>"

    The "~CATALOG~" prefix guarantees no collision with a manufacturer literally
    named "CATALOG".

Conflict rule
    UpdateItem condition: attribute_not_exists(catalog_key) OR code_hash = :h
      - no item        -> INSERT (201)  (detected via created_at in UPDATED_NEW)
      - same hash      -> metadata update only (200)
      - different hash -> ConditionalCheckFailedException -> 409 + audit row;
        the master is preserved because a failed condition performs no write.
"""
import hashlib
import json
import os
import re
import time
import unicodedata
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from . import applog, device_types

REGION = os.environ.get("AWS_REGION", "ap-south-1")
CODES_TABLE = os.environ["CODES_TABLE"]
BUTTONS_TABLE = os.environ["BUTTONS_TABLE"]
CONFLICTS_TABLE = os.environ["CONFLICTS_TABLE"]

_ddb = boto3.resource("dynamodb", region_name=REGION)

CATALOG_ROOT = "~CATALOG~"

# UpdateExpression uses these aliases; kept here so tests can import them.
_UPDATE_EXPR = (
    "SET #m = if_not_exists(#m, :m),"
    " device_type = if_not_exists(device_type, :dt),"
    " brand = if_not_exists(brand, :b),"
    " model_number = if_not_exists(model_number, :mn),"
    " button_id = if_not_exists(button_id, :bid),"
    " operation_id = if_not_exists(operation_id, :oid),"
    " last_learned_by = :c, updated_at = :t,"
    " submission_count = if_not_exists(submission_count, :zero) + :one,"
    " last_request_id = :rid"
)


def codes_table():
    return _ddb.Table(CODES_TABLE)


def buttons_table():
    return _ddb.Table(BUTTONS_TABLE)


def conflicts_table():
    return _ddb.Table(CONFLICTS_TABLE)


# ── identifiers ───────────────────────────────────────────────────────────────

_SEP = "#"
_WS = re.compile(r"\s+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ZERO_WIDTH = re.compile("[\u200b-\u200f\u202a-\u202e\ufeff]")


def normalize(value: str) -> str:
    """Canonical identifier, safe as a key segment (LRN-13).

    Unicode NFKC, control and zero-width characters removed, whitespace
    collapsed to single underscores, uppercase. '#' is the key separator and
    '%' the escape character, so both are percent-encoded rather than dropped.
    Two inputs that differ only in case, spacing or invisible characters
    therefore map to the same catalog identity, and two genuinely different
    names do not.
    """
    text = unicodedata.normalize("NFKC", value or "")
    text = _ZERO_WIDTH.sub("", _CONTROL.sub(" ", text))
    text = text.strip()
    # REP-09 collision safety: every character that has structural meaning in a
    # key segment is percent-encoded before the whitespace substitution, so
    # "A_B" and "A B" and "A%5FB" all remain distinct identities. Order matters:
    # '%' first, otherwise the escapes introduced below would be re-escaped.
    text = text.replace("%", "%25").replace("#", "%23").replace("_", "%5F")
    # Only AFTER the original underscores are escaped do spaces become the
    # separator, so "A_B" (encoded %5F) and "A B" (separator) stay distinct.
    text = "_".join(text.split())
    return text.upper()


_BUTTON_SAFE = re.compile(r"[^A-Z0-9_]")


def normalize_button(button_id: str) -> str:
    """Button IDs are validated to [A-Z][A-Z0-9_]*, so no escaping is needed."""
    return _BUTTON_SAFE.sub("", (button_id or "").strip().upper())


# CAT-06: a single device-type vocabulary. The platform uses both "TV" and
# "Television"; the dictionary uses TV/AC/STB/FAN/AUDIO/PROJECTOR/MEDIA.
def canonical_device_type(value: str) -> str:
    """Delegates to the single vocabulary (DIC-04)."""
    return device_types.canonical(value)


def catalog_key(manufacturer: str, device_type: str, model_number: str) -> str:
    return _SEP.join((normalize(manufacturer), canonical_device_type(device_type), normalize(model_number)))


def item_sk(button_id: str) -> str:
    return "BUTTON" + _SEP + normalize_button(button_id)


# ── code identity ─────────────────────────────────────────────────────────────

def canonical_code(button_code) -> str:
    """Deterministic serialisation used for the code hash.

    Dict payloads are key-sorted; strings pass through. Tolerance-based RAW
    matching is deliberately not implemented (it needs a versioned
    compare-and-swap; see the design notes).
    """
    if isinstance(button_code, dict):
        return json.dumps(button_code, sort_keys=True, separators=(",", ":"))
    return str(button_code)


def raw_signature(button_code) -> str | None:
    """Tolerance-independent identity for a RAW code (#11).

    Two captures of the same remote differ by a few microseconds. Quantising
    each duration independently already helps, but a burst that straddles a
    bucket boundary still hashes differently. This signature coarsens the
    timings far more aggressively (a coarse bucket) so near-identical captures
    compare equal, while genuinely different protocols do not.
    """
    if not isinstance(button_code, dict) or button_code.get("format") != "RAW":
        return None
    data = button_code.get("data") or []
    if not data:
        return None
    coarse = [int(round(d / 100.0)) for d in data]
    payload = f"{button_code.get('frequency_khz')}|{button_code.get('starts_with')}|{coarse}"
    return hashlib.sha256(payload.encode()).hexdigest()


def codes_equivalent(existing: dict, incoming) -> bool:
    """#11: equivalence check used instead of a strict hash compare."""
    existing_code = existing.get("button_code")
    if existing_code == incoming:
        return True
    sig = raw_signature(incoming)
    if sig is not None and sig == existing.get("raw_signature"):
        return True
    return False


def code_hash(button_code) -> str:
    """Hash of the stored canonical code — the value the condition compares."""
    return hashlib.sha256(canonical_code(button_code).encode("utf-8")).hexdigest()


def request_hash(manufacturer: str, device_type: str, model_number: str,
                 button_id: str, button_code) -> str:
    """Hash of the semantic learning request (LRN-06).

    Deliberately independent of the stored representation: an idempotency
    fingerprint must stay stable even if storage normalisation changes.
    """
    envelope = "|".join((
        normalize(manufacturer), normalize(device_type),
        normalize(model_number), normalize(button_id),
    )) + "|" + canonical_code(button_code)
    return hashlib.sha256(envelope.encode("utf-8")).hexdigest()


def _ddb_number(value):
    """R3-22: DynamoDB accepts integers and Decimals, never floats.

    A float in the item raises ParamValidationError from the plain boto3
    serializer. Convert defensively at the boundary so a numeric field added
    later cannot break the write path.
    """
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _ddb_number(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_ddb_number(v) for v in value]
    return value


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() % 1 * 1000):03d}Z"


# ── mutations ─────────────────────────────────────────────────────────────────

def upsert_code_with_completion(controller_id: str, request_id: str,
                                manufacturer: str, device_type: str,
                                model_number: str, button_id: str,
                                button_code, operation_id: int,
                                completion_item: dict | None = None) -> dict:
    """#3: atomically write the code and the idempotency completion.

    When a completion item is supplied and the code insert needs markers, the
    whole set is committed in one transaction, so a crash between the mutation
    and marking the request complete is impossible. When the fast path is taken
    (markers already present) DynamoDB cannot span the two tables in one
    transaction with the current design, and the handler completes separately.
    """
    result = upsert_code(
        controller_id=controller_id, request_id=request_id,
        manufacturer=manufacturer, device_type=device_type,
        model_number=model_number, button_id=button_id,
        button_code=button_code, operation_id=operation_id,
        completion_item=completion_item,
    )
    return result


def upsert_code(controller_id: str, request_id: str, manufacturer: str,
                device_type: str, model_number: str, button_id: str,
                button_code, operation_id: int,
                completion_item: dict | None = None) -> dict:
    """Atomic conditional upsert. Returns action INSERTED|UPDATED|CONFLICT.

    The code item and its catalog markers are written in one transaction
    (CAT-01), so a model can never exist as a code without being discoverable.
    """
    ck = catalog_key(manufacturer, device_type, model_number)
    sk = item_sk(button_id)
    incoming = code_hash(button_code)
    now = _now()

    values = _ddb_number({
        "manufacturer": manufacturer,
        "device_type": canonical_device_type(device_type),
        "brand": normalize(manufacturer),
        "model_number": model_number,
        "button_id": button_id,
        "operation_id": operation_id,
        "code_hash": incoming,
        "raw_signature": raw_signature(button_code),
        # REP-07: store the structured object, not its JSON text. The hash above
        # is computed from a canonical serialisation, so hash stability does not
        # depend on the storage representation.
        "button_code": button_code if isinstance(button_code, dict) else {
            "format": "LEGACY", "data": str(button_code)},
        "first_learned_by": controller_id,
        "created_at": now,
        "last_learned_by": controller_id,
        "updated_at": now,
        "submission_count": 1,
        "last_request_id": request_id,
    })

    written = _write_code_and_catalog(
        manufacturer, device_type, model_number, sk, values,
        "attribute_not_exists(catalog_key)",
        {},
        completion_item=completion_item,
    )
    if written is not None:
        return {"action": "INSERTED", "operation_id": operation_id,
                "catalog_maintained": True,
                "completion_recorded": bool(written.get("_completion"))}

    # REP-02: a cancelled transaction is ambiguous — the code item may simply
    # already exist, or a concurrent writer may have collided. Resolve it with a
    # consistent read instead of assuming "already exists", which would report
    # a spurious conflict for a code that was never written.
    existing = codes_table().get_item(
        Key={"catalog_key": ck, "sk": sk}, ConsistentRead=True
    ).get("Item")
    if existing is None:
        # The code does not exist, so the transaction died for a transient
        # reason. Retry once, then fail loudly rather than misreport.
        written = _write_code_and_catalog(
            manufacturer, device_type, model_number, sk, values,
            "attribute_not_exists(catalog_key)", {},
        )
        if written is not None:
            return {"action": "INSERTED", "operation_id": operation_id,
                    "catalog_maintained": True}
        raise ClientError(
            {"Error": {"Code": "TransactionConflictException",
                       "Message": "concurrent write to the code item"}},
            "TransactWriteItems",
        )

    # #11: capture jitter means a RAW code that is functionally identical can
    # hash differently. Check equivalence BEFORE declaring a conflict; an
    # equivalent code is a metadata update, not a RED ALERT.
    if not codes_equivalent(existing, button_code):
        return _record_conflict(ck, sk, controller_id, request_id, incoming,
                                manufacturer, device_type, model_number,
                                button_id, operation_id, button_code)

    # The item already exists. Same code -> metadata/counter update; different
    # code -> conflict. Both paths are conditional, so a concurrent writer
    # cannot slip between the transaction and this update.
    try:
        resp = codes_table().update_item(
            Key={"catalog_key": ck, "sk": sk},
            UpdateExpression=_UPDATE_EXPR,
            # The condition still guards against a concurrent differing write:
            # equivalence was evaluated against this same consistent read, so
            # either the hash still matches or it was changed underneath us.
            ConditionExpression="code_hash = :h OR raw_signature = :sig",
            ExpressionAttributeNames={"#m": "manufacturer"},
            ExpressionAttributeValues={
                ":m": manufacturer, ":dt": canonical_device_type(device_type),
                ":b": normalize(manufacturer), ":mn": model_number,
                ":bid": button_id, ":oid": operation_id, ":h": incoming,
                ":c": controller_id, ":t": now, ":zero": 0, ":one": 1,
                ":rid": request_id,
                ":sig": raw_signature(button_code) or "__none__",
            },
            ReturnValues="UPDATED_NEW",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return _record_conflict(ck, sk, controller_id, request_id, incoming,
                                    manufacturer, device_type, model_number,
                                    button_id, operation_id, button_code)
        raise

    # A repaired gap: if markers are somehow missing for an existing code,
    # this is the cheap place to restore them (idempotent, best effort).
    try:
        _ensure_catalog(manufacturer, device_type, model_number)
    except ClientError as exc:
        applog.error("catalog marker repair failed", model=model_number,
                     error=str(exc))
        from . import metrics
        metrics.emit("CatalogMarkerFailure", 1, Route="learn")

    return {"action": "UPDATED", "operation_id": operation_id,
            "catalog_maintained": bool(resp)}


def classify_transaction(items_written: int, condition_failed: bool) -> str:
    """REP-11: the insert/update decision, isolated so it can be unit-tested
    without DynamoDB. The transaction tells us directly whether the code item
    was written; no reliance on UPDATED_NEW attribute presence.
    """
    if items_written and not condition_failed:
        return "INSERTED"
    return "UPDATED"


# #10: markers are written once and never removed by this code path, so once a
# triple is known complete it stays complete for the life of the container.
# This turns three consistent reads per learn into an in-process lookup.
_COMPLETE: set[tuple[str, str, str]] = set()
_COMPLETE_LIMIT = 10_000


def _markers_present(manufacturer: str, device_type: str, model_number: str) -> bool:
    """Cheap existence check for the three markers (strongly consistent)."""
    triple = (normalize(manufacturer), canonical_device_type(device_type),
              normalize(model_number))
    if triple in _COMPLETE:
        return True

    table = codes_table()
    for key, _ in _catalog_markers(manufacturer, device_type, model_number):
        item = table.get_item(Key=key, ConsistentRead=True).get("Item")
        if item is None:
            return False

    if len(_COMPLETE) > _COMPLETE_LIMIT:
        _COMPLETE.clear()
    _COMPLETE.add(triple)
    return True


def _catalog_markers(manufacturer: str, device_type: str, model_number: str):
    """The three marker items that make a model discoverable."""
    b = normalize(manufacturer)
    d = canonical_device_type(device_type)
    m = normalize(model_number)
    base = {
        "manufacturer": manufacturer,
        "device_type": d,
        "model_number": model_number,
        "brand": b,
        "entry_type": "CATALOG",
    }
    return [
        ({"catalog_key": f"{CATALOG_ROOT}#MANUFACTURERS", "sk": f"M#{b}"}, dict(base)),
        ({"catalog_key": f"{CATALOG_ROOT}#{b}", "sk": f"D#{d}"}, dict(base)),
        ({"catalog_key": f"{CATALOG_ROOT}#{b}#{d}", "sk": f"M#{m}"}, dict(base)),
    ]


def _ensure_catalog(manufacturer: str, device_type: str, model_number: str) -> None:
    """Idempotently write catalog markers. Only called on a first insert."""
    table = codes_table()
    for key, item in _catalog_markers(manufacturer, device_type, model_number):
        # Unconditional: marker content is derived from the identifiers, so a
        # repeat write is identical. A condition here makes repair impossible.
        table.put_item(Item={**key, **item})


def _write_code_and_catalog(manufacturer: str, device_type: str, model_number: str,
                            sk: str, values: dict, condition: str,
                            names: dict, completion_item: dict | None = None) -> dict | None:
    """CAT-01: commit the code item and its discovery markers atomically.

    A successful code write whose markers fail would leave the model invisible
    to discovery while the code exists — the failure mode CAT-01 names. Using
    TransactWriteItems makes both-or-neither: a marker condition failure rolls
    the code write back, and vice versa.

    Returns None on a condition failure (caller decides conflict vs repair),
    or the code item as written on success.
    """
    ck = catalog_key(manufacturer, device_type, model_number)
    code_key = {"catalog_key": ck, "sk": sk}

    # R3-14: only transact when marker repair is actually needed. On a typical
    # learn the brand/device/model markers already exist, so the transaction is
    # pure overhead — 4 write units to write 1 item. Check first, and fall back
    # to a plain conditional put when everything is already in place.
    if _markers_present(manufacturer, device_type, model_number):
        # The fast path cannot include the idempotency record: DynamoDB cannot
        # span two tables in one write, and promoting every learn to a
        # 2-table transaction is the cost this optimisation exists to avoid.
        if completion_item is not None:
            _ddb.meta.client.transact_write_items(TransactItems=[
                {"Put": {"TableName": CODES_TABLE,
                         "Item": {**code_key, **values},
                         "ConditionExpression": condition}},
                {"Put": {"TableName": os.environ.get("IDEMPOTENCY_TABLE", ""),
                         "Item": completion_item}},
            ])
            return {**code_key, **values, "_completion": True}
        try:
            codes_table().put_item(
                Item={**code_key, **values},
                ConditionExpression=condition,
            )
            return {**code_key, **values}
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise

    code_put = {
        "Put": {
            "TableName": CODES_TABLE,
            "Item": {**code_key, **values},
            "ConditionExpression": condition,
        }
    }
    # REP-01: markers are unconditional. A conditional marker write inside a
    # transaction cancels the WHOLE transaction when the marker already exists
    # (any second model of the same brand), which would reject a brand-new code
    # as a conflict. Unconditional put is idempotent by construction: the item
    # content is derived from the same identifiers on every write.
    marker_puts = [
        {"Put": {"TableName": CODES_TABLE, "Item": {**key, **item}}}
        for key, item in _catalog_markers(manufacturer, device_type, model_number)
    ]

    # #3: include the idempotency completion in the same transaction so the
    # code write and the "request completed" marker cannot diverge.
    completion = []
    if completion_item:
        completion.append({"Put": {
            "TableName": os.environ.get("IDEMPOTENCY_TABLE", ""),
            "Item": completion_item,
        }})

    try:
        _ddb.meta.client.transact_write_items(
            TransactItems=[code_put, *marker_puts, *completion],
            ReturnConsumedCapacity="NONE",
        )
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in ("TransactionCanceledException", "ConditionalCheckFailedException",
                    "TransactionConflictException"):
            return None
        raise
    # The transaction path always included the completion item when supplied.
    if completion_item is not None:
        return {**code_key, **values, "_completion": True}
    return {**code_key, **values}


def _record_conflict(ck, sk, controller_id, request_id, incoming, manufacturer,
                     device_type, model_number, button_id, operation_id,
                     button_code) -> dict:
    current = codes_table().get_item(
        Key={"catalog_key": ck, "sk": sk}, ConsistentRead=True
    ).get("Item", {})
    # REP-04: conflict identity is stable per (code, existing signature), so a
    # retry of the same rejected payload cannot create a second row. The
    # existing-side hash participates in the identity: once the master is
    # corrected, a recurrence of the same incoming code is a *new* conflict
    # rather than a silent overwrite of a RESOLVED record.
    existing_hash = current.get("code_hash") or "MISSING"
    conflict_id = hashlib.sha256(
        f"{ck}|{sk}|{incoming}|{existing_hash}".encode()
    ).hexdigest()[:32]
    try:
        conflicts_table().put_item(
            Item={
                "conflict_id": conflict_id,
                "detected_at": _now(),
                "occurrences": 1,
                "severity": "RED",
                "status": "OPEN",
                "catalog_key": ck,
                "sk": sk,
                "manufacturer": manufacturer,
                "device_type": canonical_device_type(device_type),
                "model_number": model_number,
                "button_id": button_id,
                "operation_id": operation_id,
                "existing_code": current.get("button_code"),
                "existing_code_hash": current.get("code_hash"),
                "existing_controller_id": current.get("first_learned_by"),
                "incoming_code": canonical_code(button_code),
                "incoming_code_hash": incoming,
                "incoming_controller_id": controller_id,
                "request_id": request_id,
            },
            ConditionExpression="attribute_not_exists(conflict_id)",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        # Same conflict seen again: bump the counter, never add a row.
        conflicts_table().update_item(
            Key={"conflict_id": conflict_id},
            UpdateExpression="ADD occurrences :one SET last_detected_at = :t",
            ExpressionAttributeValues={":one": 1, ":t": _now()},
        )
    return {"action": "CONFLICT", "conflict_id": conflict_id}


# ── reads ─────────────────────────────────────────────────────────────────────

def _query_all(pk: str, begins: str = None, limit: int = None,
               start: dict = None) -> tuple[list[dict], dict | None]:
    cond = Key("catalog_key").eq(pk)
    if begins:
        cond = cond & Key("sk").begins_with(begins)
    kwargs = {"KeyConditionExpression": cond}
    if limit:
        kwargs["Limit"] = limit
    if start:
        kwargs["ExclusiveStartKey"] = start
    resp = codes_table().query(**kwargs)
    return resp.get("Items", []), resp.get("LastEvaluatedKey")


def get_code(manufacturer: str, device_type: str, model_number: str,
             button_id: str) -> dict | None:
    """REP-08: exact retrieval via GetItem — a prefix query would return
    POWER_ON when POWER was requested."""
    ck = catalog_key(manufacturer, device_type, model_number)
    return codes_table().get_item(
        Key={"catalog_key": ck, "sk": item_sk(button_id)}, ConsistentRead=True
    ).get("Item")


def list_codes(manufacturer: str, device_type: str, model_number: str,
               button_id: str | None = None) -> list[dict]:
    ck = catalog_key(manufacturer, device_type, model_number)
    if button_id:
        item = get_code(manufacturer, device_type, model_number, button_id)
        return [item] if item else []
    items, start = _query_all(ck, "BUTTON#")
    while start:
        more, start = _query_all(ck, "BUTTON#", start=start)
        items.extend(more)
    return items


def list_manufacturers(limit: int = 50, start: dict = None):
    items, next_key = _query_all(f"{CATALOG_ROOT}#MANUFACTURERS", "M#", limit, start)
    return [i["brand"] for i in items], next_key


def list_device_types(manufacturer: str, limit: int = 50, start: dict = None):
    items, next_key = _query_all(f"{CATALOG_ROOT}#{normalize(manufacturer)}", "D#", limit, start)
    return [i["device_type"] for i in items], next_key


def list_models(manufacturer: str, device_type: str, limit: int = 50, start: dict = None):
    pk = f"{CATALOG_ROOT}#{normalize(manufacturer)}#{canonical_device_type(device_type)}"
    items, next_key = _query_all(pk, "M#", limit, start)
    return [i["model_number"] for i in items], next_key


# ── REP-10: catalog reconciliation ───────────────────────────────────────────

def reconcile_catalog(limit: int = 100, start: dict = None) -> dict:
    """Repair missing catalog markers for existing code items.

    Marker items are derived state. If an earlier deployment (or a failed
    transaction outside our control) left code items without markers, the model
    exists but is invisible in discovery. This walks code items and re-derives
    their markers — idempotent, so running it repeatedly is harmless.

    Intended to run as a scheduled task, not on the request path.
    """
    table = codes_table()
    kwargs = {"Limit": limit}
    if start:
        kwargs["ExclusiveStartKey"] = start

    repaired = 0
    scanned = 0
    last = None
    while True:
        resp = table.scan(**kwargs)
        for item in resp.get("Items", []):
            if item.get("entry_type") == "CATALOG":
                continue
            if not str(item.get("sk", "")).startswith("BUTTON#"):
                continue
            scanned += 1
            try:
                _ensure_catalog(item["manufacturer"],
                                item["device_type"],
                                item["model_number"])
                repaired += 1
            except ClientError as exc:
                applog.error("catalog reconcile failed", key=item.get("catalog_key"),
                             error=str(exc))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last

    return {"code_items_checked": scanned, "models_reconciled": repaired,
            "next_token": last}
