"""Authoritative button dictionary reads (CAT-07, CAT-08, CAT-09).

The DynamoDB table is the source of truth at runtime. The Python module is only
the seed definition, loaded once by the bootstrap custom resource. Reading the
table means an engineering edit to the dictionary takes effect without a
redeploy, and a table/module divergence cannot silently serve stale buttons.

Version management (CAT-08): `dictionary_version` is a real, per-environment
value supplied by configuration and bumped deliberately when assignments
change. It is returned to clients so they can detect a dictionary change.
"""
import os

from . import device_types, errors, repository

CACHE_SECONDS = int(os.environ.get("DICTIONARY_CACHE_SECONDS", "300"))
CONTROL_PK = "~DICTIONARY~"
# Rows in the buttons table that are not buttons (button names can't contain '~').
ALIAS_PREFIX = "~ALIAS~#"          # learned name -> dictionary button, from review
COUNTER_PK = "~NEXT-OPERATION-ID~"  # next operation_id for a button added in review
KNOWN = "KNOWN"
NEW_BUTTON = "NEW_BUTTON"
_cache: dict[str, tuple[float, list[dict]]] = {}


def _version() -> int:
    try:
        return int(os.environ.get("DICTIONARY_VERSION", "1"))
    except ValueError:
        return 1


def supported(device_type: str) -> bool:
    return device_types.is_supported(device_type)


def for_device_type(device_type: str) -> list[dict]:
    """Return the buttons applicable to a device type, from the table.

    Common buttons apply to every supported category. An unsupported category
    is rejected rather than silently served common buttons (CAT-09).
    """
    canonical = device_types.canonical(device_type)
    if not device_types.is_supported(canonical):
        raise errors.AppError(
            "DEVICE_TYPE_NOT_FOUND",
            details={"device_type": device_type},
        )

    cached = _cache.get(canonical)
    if cached and (_now() - cached[0]) < CACHE_SECONDS:
        return cached[1]

    table = repository.buttons_table()
    buttons: list[dict] = []
    start = None
    while True:
        kwargs = {}
        if start:
            kwargs["ExclusiveStartKey"] = start
        resp = table.scan(**kwargs)
        for item in resp.get("Items", []):
            if item.get("button_id") == CONTROL_PK:
                continue
            if not item.get("is_active", True):
                continue
            # #7: applicability is authoritative on the row only. A missing
            # list means the row predates the migration; skip it rather than
            # invent a second interpretation of `category`.
            applies = item.get("applicable_device_types")
            if not applies or not isinstance(applies, list):
                continue
            if canonical in applies or "COMMON" in applies:
                buttons.append({
                    "button_name": item["button_id"],
                    # The SA's irCodeValue: the firmware's button id. Null for
                    # buttons created through review (no legacy code).
                    "button_id": int(item["legacy_code"])
                    if item.get("legacy_code") is not None else None,
                })
        start = resp.get("LastEvaluatedKey")
        if not start:
            break

    buttons.sort(key=lambda b: (b["button_id"] is None, b["button_id"] or 0,
                                b["button_name"]))
    _cache[canonical] = (_now(), buttons)
    return buttons


def _now() -> float:
    import time

    return time.time()


def dictionary_version() -> int:
    return _version()


def lookup(button_id: str) -> dict | None:
    """Authoritative single-button lookup (#5). Reads the table, not the module."""
    table = repository.buttons_table()
    item = table.get_item(
        Key={"button_id": button_id.upper()}, ConsistentRead=True
    ).get("Item")
    if not item or not item.get("is_active", True):
        return None
    if item.get("button_id") == CONTROL_PK:
        return None
    return item


def resolve(button_id: str, device_type: str) -> dict:
    """Validate a button for a device type from the authoritative table."""
    item = lookup(button_id)
    if item is None:
        raise errors.AppError("INVALID_BUTTON_ID", f"Unknown button_id: {button_id}")
    canonical = device_types.canonical(device_type)
    applies = item.get("applicable_device_types")
    if not isinstance(applies, list) or (canonical not in applies and "COMMON" not in applies):
        raise errors.AppError(
            "INVALID_BUTTON_ID",
            f"{button_id} is not applicable to device type {device_type}",
            details={"button_name": button_id,
                     "category": item.get("category"), "device_type": device_type},
        )
    return {"button_id": item["button_id"],
            "operation_id": int(item["operation_id"]),
            "display_name": item.get("display_name", item["button_id"]),
            "legacy_code": int(item["legacy_code"])
            if item.get("legacy_code") is not None else None}


# ── learned names and review-time additions ──────────────────────────────────

def _applies(item: dict, device_type: str) -> bool:
    applies = item.get("applicable_device_types")
    canonical = device_types.canonical(device_type)
    return isinstance(applies, list) and (canonical in applies or "COMMON" in applies)


def alias_target(name: str) -> str | None:
    item = repository.buttons_table().get_item(
        Key={"button_id": ALIAS_PREFIX + name}, ConsistentRead=True).get("Item")
    return item.get("target_button_id") if item else None


def _legacy(item: dict | None):
    """The SA's irCodeValue on a button row, or None when it has none."""
    if not item or item.get("legacy_code") is None:
        return None
    return int(item["legacy_code"])


def lookup_value(device_type: str, ir_code_value):
    """Resolve the final mapping's integer button_id (irCodeValue) within a
    device type to the canonical button row. Returns None if unknown/excluded."""
    from . import button_dictionary as bd

    key = bd.find_by_value(device_types.canonical(device_type), ir_code_value)
    if not key:
        return None
    item = lookup(key)
    if item is None or not _applies(item, device_type):
        return None
    return {"button_id": item["button_id"],
            "operation_id": int(item["operation_id"]),
            "display_name": item.get("display_name", item["button_id"]),
            "legacy_code": _legacy(item)}


def classify(button_id: str, device_type: str) -> dict:
    """What a learned button name means. Never refuses: learn accepts any name.

    KNOWN       an active dictionary button for this device type, directly or
                through an alias a reviewer created; operation_id is set.
    NEW_BUTTON  anything else (unknown name, inactive, or not for this device
                type). operation_id is None until a reviewer decides.
    """
    item = lookup(button_id)
    if item is not None and _applies(item, device_type):
        return {"button_id": item["button_id"], "operation_id": int(item["operation_id"]),
                "status": KNOWN, "via_alias": False,
                "legacy_code": _legacy(item)}
    if item is None:
        target = alias_target(button_id)
        if target:
            mapped = lookup(target)
            if mapped is not None and _applies(mapped, device_type):
                return {"button_id": mapped["button_id"],
                        "operation_id": int(mapped["operation_id"]),
                        "status": KNOWN, "via_alias": True,
                        "legacy_code": _legacy(mapped)}
    return {"button_id": button_id, "operation_id": None, "status": NEW_BUTTON,
            "via_alias": False, "legacy_code": None}


def new_button_writes(name: str, display_name: str, device_types_: list[str],
                      reviewer: str, submission_id: str, now: str) -> tuple[int, list[dict]]:
    """TransactWriteItems entries that add `name` to the dictionary with the
    next review operation_id. Raises BUTTON_ALREADY_EXISTS if the name is taken."""
    from .button_dictionary import REVIEW_OPERATION_ID_BASE, REVIEW_OPERATION_ID_MAX

    table = repository.buttons_table()
    if table.get_item(Key={"button_id": name}, ConsistentRead=True).get("Item"):
        raise errors.AppError("BUTTON_ALREADY_EXISTS", details={"button_id": name})
    counter = table.get_item(Key={"button_id": COUNTER_PK}, ConsistentRead=True).get("Item")
    op_id = int(counter["next_operation_id"]) if counter else REVIEW_OPERATION_ID_BASE
    if op_id > REVIEW_OPERATION_ID_MAX:
        raise errors.AppError("SERVICE_UNAVAILABLE", "No operation_ids left for new buttons")
    if counter:
        counter_cond = {"ConditionExpression": "next_operation_id = :n",
                        "ExpressionAttributeValues": {":n": op_id, ":next": op_id + 1}}
    else:
        counter_cond = {"ConditionExpression": "attribute_not_exists(button_id)",
                        "ExpressionAttributeValues": {":next": op_id + 1}}
    name_table = repository.BUTTONS_TABLE
    return op_id, [
        {"Update": {"TableName": name_table, "Key": {"button_id": COUNTER_PK},
                    "UpdateExpression": "SET next_operation_id = :next",
                    **counter_cond}},
        {"Put": {"TableName": name_table, "Item": {
            "button_id": name, "operation_id": op_id, "display_name": display_name,
            "category": device_types_[0] if len(device_types_) == 1 else "MULTI",
            "applicable_device_types": list(device_types_), "is_active": True,
            # Added in review, not by the seed: the bootstrap never deactivates it.
            "origin": "REVIEW", "created_by": reviewer, "created_at": now,
            "created_from_submission": submission_id},
            "ConditionExpression": "attribute_not_exists(button_id)"}},
    ]


def alias_write(learned: str, target: str, reviewer: str, submission_id: str, now: str) -> dict:
    """Remember a reviewer's correction so the next learn of `learned` maps itself."""
    return {"Put": {"TableName": repository.BUTTONS_TABLE, "Item": {
        "button_id": ALIAS_PREFIX + learned, "target_button_id": target,
        "created_by": reviewer, "created_at": now, "created_from_submission": submission_id}}}


def forget_cache() -> None:
    _cache.clear()
