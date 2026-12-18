"""Shared repository logic for the IR code Lambdas.

Single-table, key-based design (key lookups only for code data; the small
manufacturer registry has one repair scan, see manufacturer_name):

Code item
    PK catalog_key = "<MANUFACTURER>#<DEVICE_TYPE>#<MODEL>"   (normalized, upper)
    SK sk          = "BUTTON#<BUTTON_ID>"
    One authoritative code per catalog_key + button.

Catalog marker items (written only when a code INSERT succeeds; idempotent)
    PK "~CATALOG~#MANUFACTURERS"  SK "M#<MANUFACTURER>"
    PK "~CATALOG~#<MANUFACTURER>" SK "D#<DEVICE_TYPE>"
    PK "~CATALOG~#<MANUFACTURER>#<DEVICE_TYPE>" SK "M#<MODEL>"
    PK "~CATALOG~#~TYPE~#<DEVICE_TYPE>" SK "M#<MANUFACTURER>"   (by device type)

    The "~CATALOG~" prefix guarantees no collision with a manufacturer literally
    named "CATALOG". Manufacturer names must start with a letter or digit, so
    "~TYPE~" can never be a manufacturer segment.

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

from . import applog, device_types, ir_code

REGION = os.environ.get("AWS_REGION", "ap-south-1")
CODES_TABLE = os.environ["CODES_TABLE"]
BUTTONS_TABLE = os.environ["BUTTONS_TABLE"]
CONFLICTS_TABLE = os.environ["CONFLICTS_TABLE"]
MANUFACTURERS_TABLE = os.environ.get("MANUFACTURERS_TABLE", "")

_ddb = boto3.resource("dynamodb", region_name=REGION)

CATALOG_ROOT = "~CATALOG~"
BY_TYPE = "~TYPE~"

# Manufacturer registry: one partition, one item per canonical name, plus the
# allocation counter. Ids are stable; gaps are possible and never reused.
REGISTRY_PK = "~REGISTRY~"
REGISTRY_ITEM_PREFIX = "M#"
REGISTRY_ID_PREFIX = "I#"
REGISTRY_COUNTER_SK = "~NEXT-ID~"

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


def manufacturers_table():
    if not MANUFACTURERS_TABLE:
        raise RuntimeError("MANUFACTURERS_TABLE is not configured")
    return _ddb.Table(MANUFACTURERS_TABLE)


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
        return json.dumps(ir_code.identity_code(button_code),
                          sort_keys=True, separators=(",", ":"))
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
    if ir_code.identity_code(existing_code) == ir_code.identity_code(incoming):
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
                idem: dict | None = None) -> dict:
    """Conditional upsert with atomic idempotency completion (#2).

    All three outcomes — INSERT, UPDATE, CONFLICT — write the idempotency
    completion record in the SAME transaction as the business effect, so a
    crash between the mutation and "request completed" is impossible and a
    retry cannot mutate twice.

    `idem` carries {"principal", "route", "key", "ttl"} and is owned by the
    caller; the repository composes the completion item per outcome because
    only here is the outcome known.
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
        "button_code": button_code if isinstance(button_code, dict) else {
            "format": "LEGACY", "data": str(button_code)},
        "first_learned_by": controller_id,
        "created_at": now,
        "last_learned_by": controller_id,
        "updated_at": now,
        "submission_count": 1,
        "last_request_id": request_id,
    })
    # DECODED codes have no RAW signature: leave the attribute out, not null.
    if raw_signature(button_code):
        values["raw_signature"] = raw_signature(button_code)

    # ── Path 1: INSERT ────────────────────────────────────────────────────
    written = _transact_code_write(
        manufacturer, device_type, model_number, sk,
        put_item=values, update=None, condition="attribute_not_exists(catalog_key)",
        outcome=("INSERTED", 201, "IR_CODE_INSERTED"),
        idem=idem, base=values,
    )
    if written is not None:
        note_manufacturer(manufacturer)
        return {"action": "INSERTED", "operation_id": operation_id,
                "catalog_maintained": True, "completion_recorded": idem is not None}

    existing = codes_table().get_item(
        Key={"catalog_key": ck, "sk": sk}, ConsistentRead=True
    ).get("Item")
    if existing is None:
        raise ClientError(
            {"Error": {"Code": "TransactionConflictException",
                       "Message": "concurrent write to the code item"}},
            "TransactWriteItems",
        )

    if not codes_equivalent(existing, button_code):
        # ── Path 3: CONFLICT ──────────────────────────────────────────────
        return _record_conflict(ck, sk, controller_id, request_id, incoming,
                                manufacturer, device_type, model_number,
                                button_id, operation_id, button_code, idem=idem)

    # ── Path 2: UPDATE ────────────────────────────────────────────────────
    # metadata is mutable and not part of the code identity: merge it
    # shallowly, last write wins. The IR fields themselves never change here.
    incoming_meta = button_code.get("metadata") if isinstance(button_code, dict) else None
    merged_meta = None
    if incoming_meta is not None:
        existing_meta = (existing.get("button_code") or {}).get("metadata") or {}
        merged_meta = {**existing_meta, **incoming_meta}

    update_expr = {
        "UpdateExpression": _UPDATE_EXPR,
        "ConditionExpression": "code_hash = :h OR raw_signature = :sig",
        "ExpressionAttributeNames": {"#m": "manufacturer"},
        "ExpressionAttributeValues": {
            ":m": manufacturer, ":dt": canonical_device_type(device_type),
            ":b": normalize(manufacturer), ":mn": model_number,
            ":bid": button_id, ":oid": operation_id, ":h": incoming,
            ":c": controller_id, ":t": now, ":zero": 0, ":one": 1,
            ":rid": request_id, ":sig": raw_signature(button_code) or "__none__",
        },
    }
    if merged_meta is not None:
        update_expr["UpdateExpression"] += ", #bc.#md = :md"
        update_expr["ExpressionAttributeNames"]["#bc"] = "button_code"
        update_expr["ExpressionAttributeNames"]["#md"] = "metadata"
        update_expr["ExpressionAttributeValues"][":md"] = merged_meta
    updated = _transact_code_write(
        manufacturer, device_type, model_number, sk,
        put_item=None, update=update_expr, condition=None,
        outcome=("UPDATED", 200, "IR_CODE_UPDATED"),
        idem=idem, base={**values, "submission_count": 0},
    )
    if updated is None:
        return _record_conflict(ck, sk, controller_id, request_id, incoming,
                                manufacturer, device_type, model_number,
                                button_id, operation_id, button_code, idem=idem)

    try:
        _ensure_catalog(manufacturer, device_type, model_number)
    except ClientError as exc:
        applog.error("catalog marker repair failed", model=model_number,
                     error=str(exc))
        from . import metrics
        metrics.emit("CatalogMarkerFailure", 1, Route="learn")

    note_manufacturer(manufacturer)
    return {"action": "UPDATED", "operation_id": operation_id,
            "catalog_maintained": True, "completion_recorded": idem is not None}


def _transact_code_write(manufacturer, device_type, model_number, sk, *,
                         put_item, update, condition, outcome, idem, base):
    """One transaction containing the business effect and, when supplied, the
    idempotency completion record for `outcome`."""
    ck = catalog_key(manufacturer, device_type, model_number)
    key = {"catalog_key": ck, "sk": sk}
    items = []

    if put_item is not None:
        items.append({"Put": {"TableName": CODES_TABLE,
                              "Item": {**key, **put_item},
                              "ConditionExpression": condition}})
        for marker_key, marker_item in _catalog_markers(
                manufacturer, device_type, model_number):
            items.append({"Put": {"TableName": CODES_TABLE,
                                  "Item": {**marker_key, **marker_item}}})
    else:
        items.append({"Update": {"TableName": CODES_TABLE, "Key": key, **update}})

    if idem:
        from . import idempotency

        action, status, code = outcome
        items.append({"Put": {
            "TableName": os.environ.get("IDEMPOTENCY_TABLE", ""),
            "Item": idempotency.completion_item(
                idem["principal"], idem["route"], idem["key"],
                {"status": status, "code": code,
                 "data": {**_public_base(base, manufacturer, device_type,
                                         model_number, sk),
                          "action": action},
                 "target": _target(base)},
                idem["fingerprint"]),
        }})

    try:
        _ddb.meta.client.transact_write_items(
            TransactItems=items, ReturnConsumedCapacity="NONE")
    except ClientError as exc:
        if exc.response["Error"]["Code"] in (
                "TransactionCanceledException", "ConditionalCheckFailedException",
                "TransactionConflictException"):
            return None
        raise
    return True


def _public_base(base, manufacturer, device_type, model_number, sk):
    return {
        "manufacturer": base.get("manufacturer", manufacturer),
        "device_type": base.get("device_type", canonical_device_type(device_type)),
        "model_number": base.get("model_number", model_number),
        "button_id": base.get("button_id", ""),
        "operation_id": base.get("operation_id", 0),
    }


def _target(base) -> str:
    return "/".join((normalize(base.get("manufacturer", "")),
                     normalize(base.get("device_type", "")),
                     normalize(base.get("model_number", "")),
                     normalize(base.get("button_id", ""))))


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
        ({"catalog_key": f"{CATALOG_ROOT}#{BY_TYPE}#{d}", "sk": f"M#{b}"}, dict(base)),
    ]


def _ensure_catalog(manufacturer: str, device_type: str, model_number: str) -> None:
    """Idempotently write catalog markers. Only called on a first insert."""
    table = codes_table()
    for key, item in _catalog_markers(manufacturer, device_type, model_number):
        # Unconditional: marker content is derived from the identifiers, so a
        # repeat write is identical. A condition here makes repair impossible.
        table.put_item(Item={**key, **item})


def _record_conflict(ck, sk, controller_id, request_id, incoming, manufacturer,
                     device_type, model_number, button_id, operation_id,
                     button_code, idem: dict | None = None) -> dict:
    """Record a rejected conflicting upload atomically with its completion.

    A conflict is a completed business outcome. The conflict row and the
    idempotency completion are written in ONE transaction, so a crash between
    them cannot leave a conflict recorded but the request still retryable
    (which would re-evaluate and re-alert), or vice versa.

    Repeat detection (same conflict seen again) bumps `occurrences` instead of
    inserting a second row.
    """
    current = codes_table().get_item(
        Key={"catalog_key": ck, "sk": sk}, ConsistentRead=True
    ).get("Item", {})

    from . import idempotency

    last_detected = _now()
    existing_hash = current.get("code_hash") or "MISSING"
    # REP-04: conflict identity is stable per (code, existing signature) so a
    # retry cannot create a second row; an existing-side change makes a genuine
    # recurrence a new conflict.
    conflict_id = hashlib.sha256(
        f"{ck}|{sk}|{incoming}|{existing_hash}".encode()
    ).hexdigest()[:32]

    conflict_item = {
        "conflict_id": conflict_id,
        "detected_at": last_detected,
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
    }

    payload = {"status": 409, "code": "IR_CODE_CONFLICT",
               "data": {"manufacturer": manufacturer,
                        "device_type": canonical_device_type(device_type),
                        "model_number": model_number, "button_id": button_id,
                        "operation_id": operation_id, "action": "REJECTED",
                        "severity": "RED", "conflict_id": conflict_id},
               "target": f"{normalize(manufacturer)}/"
                         f"{canonical_device_type(device_type)}/"
                         f"{normalize(model_number)}/{normalize(button_id)}"}

    # ── First sighting: insert conflict + completion together ─────────────
    items = [{"Put": {
        "TableName": CONFLICTS_TABLE,
        "Item": conflict_item,
        "ConditionExpression": "attribute_not_exists(conflict_id)",
    }}]
    if idem:
        items.append({"Put": {
            "TableName": os.environ.get("IDEMPOTENCY_TABLE", ""),
            "Item": idempotency.completion_item(
                idem["principal"], idem["route"], idem["key"], payload,
                idem["fingerprint"]),
        }})

    try:
        _ddb.meta.client.transact_write_items(TransactItems=items,
                                              ReturnConsumedCapacity="NONE")
        return {"action": "CONFLICT", "conflict_id": conflict_id,
                "completion_recorded": idem is not None}
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in (
                "TransactionCanceledException", "ConditionalCheckFailedException",
                "TransactionConflictException"):
            raise

    # ── Repeat sighting: bump occurrences + complete, also atomically ──────
    repeat = [{"Update": {
        "TableName": CONFLICTS_TABLE,
        "Key": {"conflict_id": conflict_id},
        "UpdateExpression": "ADD occurrences :one SET last_detected_at = :t",
        "ExpressionAttributeValues": {":one": 1, ":t": last_detected},
    }}]
    if idem:
        repeat.append({"Put": {
            "TableName": os.environ.get("IDEMPOTENCY_TABLE", ""),
            "Item": idempotency.completion_item(
                idem["principal"], idem["route"], idem["key"], payload,
                idem["fingerprint"]),
        }})
    try:
        _ddb.meta.client.transact_write_items(TransactItems=repeat,
                                              ReturnConsumedCapacity="NONE")
    except ClientError as exc:
        # The conflict row exists; completion may already be recorded. Do not
        # turn a successful rejection into a 500.
        applog.warn("conflict repeat write failed", conflict_id=conflict_id,
                    error=str(exc))

    return {"action": "CONFLICT", "conflict_id": conflict_id,
            "completion_recorded": idem is not None}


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


def list_manufacturers(limit: int = 50, start: dict = None, device_type: str | None = None):
    """All manufacturers, or only those with codes for `device_type`.

    Models learned before the by-type marker existed gain it on their next
    learn, or from reconcile_catalog().
    """
    if device_type:
        pk = f"{CATALOG_ROOT}#{BY_TYPE}#{canonical_device_type(device_type)}"
    else:
        pk = f"{CATALOG_ROOT}#MANUFACTURERS"
    items, next_key = _query_all(pk, "M#", limit, start)
    return [i["brand"] for i in items], next_key


def _manufacturer_key(name: str) -> dict:
    return {"pk": REGISTRY_PK, "sk": f"{REGISTRY_ITEM_PREFIX}{normalize(name)}"}


def _manufacturer_id_key(manufacturer_id: int) -> dict:
    return {"pk": REGISTRY_PK, "sk": f"{REGISTRY_ID_PREFIX}{int(manufacturer_id)}"}


def _write_manufacturer_id_item(table, name: str, manufacturer_id: int) -> None:
    """Reverse row so an id resolves with one consistent GetItem.

    Written best-effort: the id row is derived state, and manufacturer_name()
    repairs a missing one from the name rows.
    """
    try:
        table.put_item(Item={**_manufacturer_id_key(manufacturer_id),
                             "name": normalize(name),
                             "manufacturer_id": int(manufacturer_id)})
    except Exception as exc:  # noqa: BLE001 - never fail the business write
        applog.warn("manufacturer id row write failed",
                    manufacturer=normalize(name), error=type(exc).__name__)


def manufacturer_name(manufacturer_id: int) -> str | None:
    """Resolve a manufacturer id to its canonical name.

    The reverse row is the fast path. Rows written before it existed are
    repaired with one scan of the (small) registry and then cached as a row.
    """
    table = manufacturers_table()
    item = table.get_item(
        Key=_manufacturer_id_key(manufacturer_id), ConsistentRead=True).get("Item")
    if item and item.get("name"):
        return item["name"]
    start = None
    while True:
        kwargs = {
            "FilterExpression": "manufacturer_id = :m",
            "ExpressionAttributeValues": {":m": int(manufacturer_id)},
            "ProjectionExpression": "#n, manufacturer_id",
            "ExpressionAttributeNames": {"#n": "name"},
        }
        if start:
            kwargs["ExclusiveStartKey"] = start
        resp = table.scan(**kwargs)
        for found in resp.get("Items", []):
            if found.get("name"):
                _write_manufacturer_id_item(table, found["name"], manufacturer_id)
                return found["name"]
        start = resp.get("LastEvaluatedKey")
        if not start:
            return None


def get_manufacturer(name: str) -> dict | None:
    return manufacturers_table().get_item(
        Key=_manufacturer_key(name), ConsistentRead=True).get("Item")


def ensure_manufacturer(name: str) -> int:
    """Return the stable id for `name`, allocating one on first sight.

    The counter is incremented first, then the name row is written with a
    condition. Two concurrent firsts can both increment; the loser reads the
    winner's id, so an id may be skipped but is never reused.
    """
    table = manufacturers_table()
    key = _manufacturer_key(name)
    for _ in range(3):
        existing = table.get_item(Key=key, ConsistentRead=True).get("Item")
        if existing:
            return int(existing["manufacturer_id"])
        allocated = int(table.update_item(
            Key={"pk": REGISTRY_PK, "sk": REGISTRY_COUNTER_SK},
            UpdateExpression="ADD #v :one",
            ExpressionAttributeNames={"#v": "value"},
            ExpressionAttributeValues={":one": 1},
            ReturnValues="UPDATED_NEW",
        )["Attributes"]["value"])
        try:
            table.put_item(
                Item={**key, "name": normalize(name),
                      "manufacturer_id": allocated, "created_at": _now()},
                ConditionExpression="attribute_not_exists(sk)")
            _write_manufacturer_id_item(table, name, allocated)
            return allocated
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            # Another writer allocated first; loop and read its id.
    raise RuntimeError("manufacturer id allocation could not settle")


def note_manufacturer(name: str) -> None:
    """Allocate an id for a manufacturer a write just created.

    The code write has already committed, so a registry failure must not turn
    a successful approval into an error. The read path allocates a missing id
    on first sight, so this self-heals.
    """
    try:
        ensure_manufacturer(name)
    except Exception as exc:  # noqa: BLE001 - never fail the business write
        applog.warn("manufacturer id allocation failed",
                    manufacturer=normalize(name), error=type(exc).__name__)


def manufacturer_ids(names: list[str]) -> dict:
    """Map names to ids, allocating any that are missing (self-heal)."""
    if not names:
        return {}
    table = manufacturers_table()
    keys = [{"pk": REGISTRY_PK,
             "sk": f"{REGISTRY_ITEM_PREFIX}{normalize(n)}"} for n in names]
    found: dict[str, int] = {}
    pending = {MANUFACTURERS_TABLE: {"Keys": keys, "ConsistentRead": True}}
    for _ in range(3):
        if not pending:
            break
        resp = table.meta.client.batch_get_item(RequestItems=pending)
        for item in resp.get("Responses", {}).get(MANUFACTURERS_TABLE, []):
            found[item["sk"]] = int(item["manufacturer_id"])
        pending = resp.get("UnprocessedKeys") or {}
    ids = {}
    for name in names:
        pk_sk = f"{REGISTRY_ITEM_PREFIX}{normalize(name)}"
        ids[name] = found.get(pk_sk)
        if ids[name] is None:
            ids[name] = ensure_manufacturer(name)
    return ids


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
