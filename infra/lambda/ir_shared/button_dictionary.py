"""Seed definition of the controlled button dictionary.

The final product mapping (`button_mapping.json`, 232 entries across six
device types: AC, TV, Amplifier, Projector, Fan, DTH) is the single source of
truth. Each entry is scoped to its device type; its integer `button_id` is the
SA `irCodeValue`; `operation_id` remains the cloud's stable internal id
(preserved for the buttons carried over from the previous vocabulary; entries
new in this mapping start at 1000).

The bootstrap custom resource loads these definitions into the buttons table
once per dictionary version. The cloud runtime reads the table, not this
module.
"""
import json
import os
import re

_MAPPING_FILE = os.path.join(os.path.dirname(__file__), "button_mapping.json")
_MAPPING = json.load(open(_MAPPING_FILE, encoding="utf-8"))

_DEVICE_TYPE_NAMES = {
    "AC": "AC",
    "TV": "TV",
    "Amplifier": "AMPLIFIER",
    "Projector": "PROJECTOR",
    "Fan": "FAN",
    "DTH": "DTH",
}

# Operation ids preserved from the previous 112-button vocabulary for the
# buttons this final mapping carries over. Everything else gets a fresh id
# from 1000 up (kept below REVIEW_OPERATION_ID_BASE = 10000).
LEGACY_OP_IDS = {
    'TV_POWER': 1, 'TV_VOLUME_DOWN': 2, 'TV_VOLUME_UP': 3, 'TV_MUTE': 4,
    'TV_SOURCE': 5, 'DTH_POWER': 6, 'DTH_VOLUME_DOWN': 7, 'DTH_VOLUME_UP': 8,
    'DTH_CHANNEL_UP': 9, 'DTH_CHANNEL_DOWN': 10, 'DTH_MUTE': 11,
    'DTH_OK_BUTTON': 12, 'DTH_OK_R_ARROW': 13, 'DTH_OK_L_ARROW': 14,
    'DTH_OK_U_ARROW': 15, 'DTH_OK_D_ARROW': 16, 'DTH_GUIDE': 17,
    'DTH_FAVORITE': 18, 'DTH_MENU': 19, 'DTH_EXIT': 20, 'DTH_BUTTON_1': 21,
    'DTH_BUTTON_2': 22, 'DTH_BUTTON_3': 23, 'DTH_BUTTON_4': 24,
    'DTH_BUTTON_5': 25, 'DTH_BUTTON_6': 26, 'DTH_BUTTON_7': 27,
    'DTH_BUTTON_8': 28, 'DTH_BUTTON_9': 29, 'DTH_BUTTON_0': 30,
    'AMPLIFIER_POWER_ON': 31, 'AMPLIFIER_POWER_OFF': 32,
    'AMPLIFIER_VOLUME_UP': 33, 'AMPLIFIER_VOLUME_DOWN': 34,
    'AMPLIFIER_MUTE': 35, 'AMPLIFIER_ECHO': 36, 'AMPLIFIER_MOVIE': 37,
    'AMPLIFIER_MUSIC': 38, 'AMPLIFIER_GAME': 39, 'AMPLIFIER_PURE': 40,
    'AMPLIFIER_OK_LEFT_ARROW': 41, 'AMPLIFIER_OK_RIGHT_ARROW': 42,
    'AMPLIFIER_OK_UPWARD_ARROW': 43, 'AMPLIFIER_OK_DOWNWARD_ARROW': 44,
    'AMPLIFIER_OK_BUTTON': 45, 'AMPLIFIER_INFO': 46, 'AMPLIFIER_OPTION': 47,
    'AMPLIFIER_BACK': 48, 'AMPLIFIER_SETUP': 49, 'AMPLIFIER_CHANNEL_UP': 50,
    'AMPLIFIER_CHANNEL_DOWN': 51, 'AMPLIFIER_PAGE_UP': 52,
    'AMPLIFIER_PAGE_DOWN': 53, 'AMPLIFIER_TUNE_UP': 54,
    'AMPLIFIER_TUNE_DOWN': 55, 'AMPLIFIER_MENU': 56,
    'AMPLIFIER_SUB_MENU': 57, 'AMPLIFIER_PLAY': 58, 'AMPLIFIER_PAUSE': 59,
    'AMPLIFIER_STOP': 60, 'AMPLIFIER_RETURN': 61,
    'AMPLIFIER_ZONE_2_POWER_ON': 62, 'AMPLIFIER_ZONE_2_POWER_OFF': 63,
    'AMPLIFIER_ZONE_2_VOLUME_DOWN': 64, 'AMPLIFIER_ZONE_2_VOLUME_UP': 65,
    'AMPLIFIER_ZONE_2_SOURCE': 66, 'AMPLIFIER_CBL_SAT': 67,
    'AMPLIFIER_DVD': 68, 'AMPLIFIER_BLU_RAY': 69,
    'AMPLIFIER_SOURCE_GAME': 70, 'AMPLIFIER_AUX': 71,
    'AMPLIFIER_MEDIA_PLAYER': 72, 'AMPLIFIER_IPOD_USB': 73,
    'AMPLIFIER_TV_AUDIO': 74, 'AMPLIFIER_FM': 75, 'AMPLIFIER_NETWORK': 76,
    'AMPLIFIER_BLANK_BUTTON': 77, 'AMPLIFIER_RADIO': 78,
    'PROJECTOR_ON': 79, 'PROJECTOR_OFF': 80, 'PROJECTOR_HDMI1': 81,
    'PROJECTOR_HDMI2': 82, 'MEDIA_POWER_ON': 87, 'MEDIA_POWER_OFF': 88,
    'MEDIA_VOLUME_DOWN': 89, 'MEDIA_VOLUME_UP': 90, 'MEDIA_MUTE': 91,
    'MEDIA_OK_LEFT_ARROW': 92, 'MEDIA_OK_RIGHT_ARROW': 93,
    'MEDIA_OK_UPWARD_ARROW': 94, 'MEDIA_OK_DOWNWARD_ARROW': 95,
    'MEDIA_OK_BUTTON': 96, 'MEDIA_INFO': 97, 'MEDIA_OPTION': 98,
    'MEDIA_BACK': 99, 'MEDIA_SETUP': 100, 'MEDIA_CHANNEL_DOWN': 101,
    'MEDIA_CHANNEL_UP': 102, 'MEDIA_PAGE_UP': 103,
    'MEDIA_PAGE_DOWN': 104, 'MEDIA_TUNE_UP': 105, 'MEDIA_TUNE_DOWN': 106,
    'MEDIA_MENU': 107, 'MEDIA_SUB_MENU': 108, 'MEDIA_PLAY': 109,
    'MEDIA_PAUSE': 110, 'MEDIA_STOP': 111, 'MEDIA_RETURN': 112,
}


def _canonical_name(name: str) -> str:
    text = re.sub(r"\s+", " ", (name or "").strip())
    suffix = ""
    if text.endswith("+"):
        text = text[:-1].rstrip()
        suffix = "_UP"
    elif text.endswith("-"):
        text = text[:-1].rstrip()
        suffix = "_DOWN"
    text = text.upper().replace("°C", "C").replace("°", "")
    text = re.sub(r"[^A-Z0-9]+", "_", text).strip("_")
    return text + suffix


def _build_definitions():
    rows = []
    for device in _MAPPING["deviceTypes"]:
        device_type = _DEVICE_TYPE_NAMES[device["deviceType"]]
        for button in device["buttons"]:
            canonical = _canonical_name(button["buttonName"])
            if device_type == "AMPLIFIER" and button["id"] == "src_game":
                canonical = "AMPLIFIER_SOURCE_GAME"
            if canonical in LEGACY_OP_IDS:
                op_id = LEGACY_OP_IDS[canonical]
            else:
                base = canonical
                if not (base.startswith(device_type + "_") or base == device_type):
                    canonical = f"{device_type}_{base}"
                op_id = None
            rows.append({
                "canonical": canonical,
                "op_id": op_id,
                "display": button["buttonName"].strip(),
                "device_type": device_type,
                "value": int(button["irCodeValue"]),
                "local_id": button["id"],
                "label": button.get("label"),
                "icon": button.get("icon"),
                "group": button.get("group"),
            })
    next_op = 1000
    for row in rows:
        if row["op_id"] is None:
            row["op_id"] = next_op
            next_op += 1
    rows.sort(key=lambda item: item["op_id"])
    return rows


_ROWS = _build_definitions()

# canonical key -> (operation_id, display_name, device_type)
BUTTONS = {row["canonical"]: (row["op_id"], row["display"], row["device_type"])
           for row in _ROWS}

# canonical key -> SA irCodeValue (= API button_id integer)
LEGACY_CODES = {row["canonical"]: row["value"] for row in _ROWS}

# canonical key -> mapping metadata
BUTTON_META = {
    row["canonical"]: {
        "device_type": row["device_type"],
        "local_id": row["local_id"],
        "label": row["label"],
        "icon": row["icon"],
        "group": row["group"],
        "ir_code_value": row["value"],
    }
    for row in _ROWS
}

# (device_type, irCodeValue) -> canonical key (unique per device type)
BUTTON_BY_DEVICE_VALUE = {
    (meta["device_type"], meta["ir_code_value"]): button_id
    for button_id, meta in BUTTON_META.items()
}

OPERATION_IDS = {op_id: button_id for button_id, (op_id, *_rest) in BUTTONS.items()}


def is_valid(button_id: str) -> bool:
    return button_id in BUTTONS


def operation_id(button_id: str):
    entry = BUTTONS.get(button_id)
    return entry[0] if entry else None


def display_name(button_id: str) -> str:
    entry = BUTTONS.get(button_id)
    return entry[1] if entry else button_id


def legacy_code(button_id: str):
    return LEGACY_CODES.get(button_id)


def find_by_value(device_type: str, ir_code_value):
    """Resolve (canonical device_type, irCodeValue) -> canonical button key."""
    try:
        return BUTTON_BY_DEVICE_VALUE.get((device_type, int(ir_code_value)))
    except (TypeError, ValueError):
        return None


def for_category(category: str):
    category = (category or "").upper()
    return [
        {"button_id": bid, "operation_id": meta[0], "display_name": meta[1],
         "legacy_code": LEGACY_CODES.get(bid)}
        for bid, meta in sorted(BUTTONS.items(), key=lambda kv: kv[1][0])
        if meta[2] == category
    ]


# Buttons a reviewer adds get operation_ids from here up (to 65535).
REVIEW_OPERATION_ID_BASE = 10000
REVIEW_OPERATION_ID_MAX = 65535


def validate_definition(buttons: dict | None = None) -> None:
    """Enforce unique operation_id/button identity and valid values."""
    buttons = buttons if buttons is not None else BUTTONS
    seen_ids: dict[int, str] = {}
    seen_names: dict[str, int] = {}
    for button_id, (op_id, display, category) in buttons.items():
        if not isinstance(op_id, int) or isinstance(op_id, bool):
            raise ValueError(f"{button_id}: operation_id must be an integer")
        if not 1 <= op_id < REVIEW_OPERATION_ID_BASE:
            raise ValueError(f"{button_id}: operation_id {op_id} outside 1-"
                             f"{REVIEW_OPERATION_ID_BASE - 1} (higher ids are assigned "
                             "to buttons added in review)")
        if op_id in seen_ids:
            raise ValueError(
                f"operation_id {op_id} assigned to both {seen_ids[op_id]} and {button_id}"
            )
        if button_id in seen_names:
            raise ValueError(f"duplicate button_id: {button_id}")
        seen_ids[op_id] = button_id
        seen_names[button_id] = op_id
        if not category:
            raise ValueError(f"{button_id}: category is required")

    for button_id, code in LEGACY_CODES.items():
        if button_id not in buttons:
            raise ValueError(f"legacy_code for unknown button: {button_id}")
        if not isinstance(code, int) or isinstance(code, bool) or code < 0:
            raise ValueError(f"{button_id}: legacy_code must be a non-negative integer")

    if buttons is BUTTONS:
        seen_type_value = set()
        for button_id, meta in BUTTON_META.items():
            key = (meta["device_type"], meta["ir_code_value"])
            if key in seen_type_value:
                raise ValueError(f"duplicate irCodeValue {key}")
            seen_type_value.add(key)


def seed_records(dictionary_version: int) -> list[dict]:
    """Render the dictionary as table records with explicit applicability."""
    from .device_types import resolve_applicability

    records = []
    for button_id, (op_id, display, category) in sorted(
            BUTTONS.items(), key=lambda kv: kv[1][0]):
        record = {
            "button_id": button_id,
            "operation_id": op_id,
            "display_name": display,
            "category": category,
            "applicable_device_types": resolve_applicability(category, None),
            "is_active": True,
            "introduced_version": dictionary_version,
            "updated_version": dictionary_version,
        }
        code = LEGACY_CODES.get(button_id)
        if code is not None:
            record["legacy_code"] = code
        meta = BUTTON_META.get(button_id)
        if meta:
            record["ir_code_value"] = meta["ir_code_value"]
            record["local_id"] = meta["local_id"]
            for key in ("label", "icon", "group"):
                if meta.get(key) is not None:
                    record[key] = meta[key]
        records.append(record)
    return records
