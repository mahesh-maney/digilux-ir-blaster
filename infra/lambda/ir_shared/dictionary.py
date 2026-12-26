"""Authoritative button dictionary (static, code-bundled).

The final product mapping (`button_mapping.json`) is bundled in the Lambda
asset and served from memory. There is no dictionary DynamoDB table: the
232 buttons are fixed and deployed with the code.

Naming: `button_name` is the permanent canonical string key; `button_id` is
the integer SA `irCodeValue` (unique within its device type).
"""
import os

from . import button_dictionary as bd, device_types, errors

KNOWN = "KNOWN"
NEW_BUTTON = "NEW_BUTTON"


def _version() -> int:
    try:
        return int(os.environ.get("DICTIONARY_VERSION", "1"))
    except ValueError:
        return 1


def supported(device_type: str) -> bool:
    return device_types.is_supported(device_type)


def _row(name: str) -> dict | None:
    meta = bd.BUTTON_META.get(name)
    if meta is None:
        return None
    return {
        "button_name": name,
        "button_id": int(meta["button_id"]),
        "display_name": bd.BUTTONS[name][0],
        "category": meta["device_type"],
        "applicable_device_types": [meta["device_type"]],
        "is_active": True,
        **{k: meta[k] for k in ("local_id", "label", "icon", "group")
           if meta.get(k) is not None},
    }


def _public_button(item: dict) -> dict:
    return {
        "button_name": item["button_name"],
        "button_id": int(item["button_id"]),
        "display_name": item.get("display_name", item["button_name"]),
    }


def _applies(item: dict, device_type: str) -> bool:
    applies = item.get("applicable_device_types")
    canonical = device_types.canonical(device_type)
    return isinstance(applies, list) and (canonical in applies or "COMMON" in applies)


def for_device_type(device_type: str) -> list[dict]:
    """Return the buttons applicable to a device type, from the mapping."""
    canonical = device_types.canonical(device_type)
    if not device_types.is_supported(canonical):
        raise errors.AppError(
            "DEVICE_TYPE_NOT_FOUND",
            details={"device_type": device_type},
        )
    buttons = [
        {"button_name": name, "button_id": int(meta["button_id"])}
        for name, meta in bd.BUTTON_META.items()
        if meta["device_type"] == canonical
    ]
    buttons.sort(key=lambda b: (b["button_id"], b["button_name"]))
    return buttons


def dictionary_version() -> int:
    return _version()


def lookup(button_name: str) -> dict | None:
    """Look up a mapped button by canonical button_name."""
    return _row((button_name or "").upper())


def resolve(button_name: str, device_type: str) -> dict:
    """Validate a button for a device type."""
    item = lookup(button_name)
    if item is None:
        raise errors.AppError("INVALID_BUTTON_ID", f"Unknown button_name: {button_name}")
    if not _applies(item, device_type):
        raise errors.AppError(
            "INVALID_BUTTON_ID",
            f"{button_name} is not applicable to device type {device_type}",
            details={"button_name": button_name,
                     "category": item.get("category"), "device_type": device_type},
        )
    return _public_button(item)


def lookup_value(device_type: str, ir_code_value):
    """Resolve the mapping's integer button_id (within a device type) to the
    canonical button. Returns None if unknown/excluded."""
    name = bd.find_by_value(device_types.canonical(device_type), ir_code_value)
    if not name:
        return None
    item = lookup(name)
    if item is None or not _applies(item, device_type):
        return None
    return _public_button(item)


def classify(button_name: str, device_type: str) -> dict:
    """Whether a button name is a mapped button for this device type."""
    item = lookup(button_name)
    if item is not None and _applies(item, device_type):
        return {**_public_button(item), "status": KNOWN, "via_alias": False}
    return {"button_name": button_name, "button_id": None,
            "status": NEW_BUTTON, "via_alias": False}

