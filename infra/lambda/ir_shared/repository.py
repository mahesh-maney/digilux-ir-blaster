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

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from . import applog

REGION = os.environ.get("AWS_REGION", "ap-south-1")
CODES_TABLE = os.environ["CODES_TABLE"]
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
    " code_hash = if_not_exists(code_hash, :h),"
    " button_code = if_not_exists(button_code, :bc),"
    " first_learned_by = if_not_exists(first_learned_by, :c),"
    " created_at = if_not_exists(created_at, :t),"
    " last_learned_by = :c, updated_at = :t,"
    " submission_count = if_not_exists(submission_count, :zero) + :one,"
    " last_request_id = :rid"
)


def codes_table():
    return _ddb.Table(CODES_TABLE)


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
    text = "_".join(_WS.sub(" ", text.strip()).split())
    return text.replace("%", "%25").replace("#", "%23").upper()


def catalog_key(manufacturer: str, device_type: str, model_number: str) -> str:
    return _SEP.join((normalize(manufacturer), normalize(device_type), normalize(model_number)))


def item_sk(button_id: str) -> str:
    return "BUTTON" + _SEP + normalize(button_id)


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


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ── mutations ─────────────────────────────────────────────────────────────────

def upsert_code(controller_id: str, request_id: str, manufacturer: str,
                device_type: str, model_number: str, button_id: str,
                button_code, operation_id: int) -> dict:
    """Atomic conditional upsert. Returns action INSERTED|UPDATED|CONFLICT."""
    ck = catalog_key(manufacturer, device_type, model_number)
    sk = item_sk(button_id)
    incoming = code_hash(button_code)
    now = _now()

    try:
        resp = codes_table().update_item(
            Key={"catalog_key": ck, "sk": sk},
            UpdateExpression=_UPDATE_EXPR,
            ConditionExpression="attribute_not_exists(catalog_key) OR code_hash = :h",
            ExpressionAttributeNames={"#m": "manufacturer"},
            ExpressionAttributeValues={
                ":m": manufacturer, ":dt": normalize(device_type),
                ":b": normalize(manufacturer), ":mn": model_number,
                ":bid": button_id, ":oid": operation_id, ":h": incoming,
                ":bc": canonical_code(button_code), ":c": controller_id,
                ":t": now, ":zero": 0, ":one": 1, ":rid": request_id,
            },
            ReturnValues="UPDATED_NEW",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return _record_conflict(ck, sk, controller_id, request_id, incoming,
                                    manufacturer, device_type, model_number,
                                    button_id, operation_id, button_code)
        raise

    # created_at only appears in UPDATED_NEW when if_not_exists actually wrote it.
    inserted = "created_at" in resp.get("Attributes", {})

    # LRN-09: catalog markers are derived state. If they cannot be written the
    # code insertion still stands — the code item is authoritative, and missing
    # markers only hide the model from discovery. They are repaired lazily on
    # the next successful insert, and the failure is visible, not silent.
    if inserted:
        try:
            _ensure_catalog(manufacturer, device_type, model_number)
        except ClientError as exc:
            applog.error("catalog marker write failed", model=model_number,
                         error=str(exc))
            from . import metrics
            metrics.emit("CatalogMarkerFailure", 1, Route="learn")

    return {"action": "INSERTED" if inserted else "UPDATED",
            "operation_id": operation_id,
            "catalog_maintained": inserted}


def _ensure_catalog(manufacturer: str, device_type: str, model_number: str) -> None:
    """Idempotent catalog markers. Only called on a first successful insert."""
    b = normalize(manufacturer)
    d = normalize(device_type)
    m = normalize(model_number)
    table = codes_table()
    for pk, sk in (
        (f"{CATALOG_ROOT}#MANUFACTURERS", f"M#{b}"),
        (f"{CATALOG_ROOT}#{b}", f"D#{d}"),
        (f"{CATALOG_ROOT}#{b}#{d}", f"M#{m}"),
    ):
        table.put_item(
            Item={
                "catalog_key": pk,
                "sk": sk,
                "manufacturer": manufacturer,
                "device_type": d,
                "model_number": model_number,
                "brand": b,
                "entry_type": "CATALOG",
            },
            ConditionExpression="attribute_not_exists(catalog_key)",
        )


def _record_conflict(ck, sk, controller_id, request_id, incoming, manufacturer,
                     device_type, model_number, button_id, operation_id,
                     button_code) -> dict:
    current = codes_table().get_item(
        Key={"catalog_key": ck, "sk": sk}, ConsistentRead=True
    ).get("Item", {})
    # LRN-08: deterministic id so retrying the same rejected payload cannot
    # create a second audit row for the same conflict.
    conflict_id = hashlib.sha256(f"{ck}|{sk}|{incoming}".encode()).hexdigest()[:32]
    try:
        conflicts_table().put_item(
            Item={
                "conflict_id": conflict_id,
                "detected_at": _now(),
                "severity": "RED",
                "status": "OPEN",
                "catalog_key": ck,
                "sk": sk,
                "manufacturer": manufacturer,
                "device_type": normalize(device_type),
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


def list_codes(manufacturer: str, device_type: str, model_number: str,
               button_id: str | None = None) -> list[dict]:
    ck = catalog_key(manufacturer, device_type, model_number)
    items, start = _query_all(ck, "BUTTON#" + normalize(button_id) if button_id else "BUTTON#")
    while start:
        more, start = _query_all(
            ck, "BUTTON#" + normalize(button_id) if button_id else "BUTTON#", start=start
        )
        items.extend(more)
    return items


def list_manufacturers(limit: int = 50, start: dict = None):
    items, next_key = _query_all(f"{CATALOG_ROOT}#MANUFACTURERS", "M#", limit, start)
    return [i["brand"] for i in items], next_key


def list_device_types(manufacturer: str, limit: int = 50, start: dict = None):
    items, next_key = _query_all(f"{CATALOG_ROOT}#{normalize(manufacturer)}", "D#", limit, start)
    return [i["device_type"] for i in items], next_key


def list_models(manufacturer: str, device_type: str, limit: int = 50, start: dict = None):
    pk = f"{CATALOG_ROOT}#{normalize(manufacturer)}#{normalize(device_type)}"
    items, next_key = _query_all(pk, "M#", limit, start)
    return [i["model_number"] for i in items], next_key
