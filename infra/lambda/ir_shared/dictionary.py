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
            "INVALID_REQUEST",
            f"Unsupported device_type: {device_type}",
            details={"device_type": device_type,
                     "supported": device_types.supported()},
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
                    "operation_id": int(item["operation_id"]),
                    "display_name": item.get("display_name", item["button_id"]),
                })
        start = resp.get("LastEvaluatedKey")
        if not start:
            break

    buttons.sort(key=lambda b: b["operation_id"])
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
            "display_name": item.get("display_name", item["button_id"])}
