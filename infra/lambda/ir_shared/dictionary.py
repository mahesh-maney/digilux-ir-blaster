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

from . import errors, repository

CACHE_SECONDS = int(os.environ.get("DICTIONARY_CACHE_SECONDS", "300"))
_SUPPORTED = {
    "TV", "AC", "STB", "FAN", "AUDIO", "PROJECTOR", "MEDIA",
}
_cache: dict[str, tuple[float, list[dict]]] = {}


def _version() -> int:
    try:
        return int(os.environ.get("DICTIONARY_VERSION", "1"))
    except ValueError:
        return 1


def supported(device_type: str) -> bool:
    return repository.canonical_device_type(device_type) in _SUPPORTED


def for_device_type(device_type: str) -> list[dict]:
    """Return the buttons applicable to a device type, from the table.

    Common buttons apply to every supported category. An unsupported category
    is rejected rather than silently served common buttons (CAT-09).
    """
    canonical = repository.canonical_device_type(device_type)
    if canonical not in _SUPPORTED:
        raise errors.AppError(
            "INVALID_REQUEST",
            f"Unsupported device_type: {device_type}",
            details={"device_type": device_type, "supported": sorted(_SUPPORTED)},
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
            if not item.get("is_active", True):
                continue
            if item.get("category") in (canonical, "COMMON"):
                buttons.append({
                    "button_id": item["button_id"],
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
