"""Seed definition of the controlled button dictionary.

The final product mapping (`button_mapping.json`, 232 entries across six
device types: AC, TV, AMPLIFIER, PROJECTOR, FAN, DTH) is the single source of
truth. Each entry is scoped to its device type; its integer `button_id` is the
SA `irCodeValue`. `button_name` is the permanent canonical string key.

The mapping file is bundled in the Lambda asset and served from memory by
`dictionary.py`; there is no dictionary DynamoDB table.
"""
import json
import os

_MAPPING_FILE = os.path.join(os.path.dirname(__file__), "button_mapping.json")
_MAPPING = json.load(open(_MAPPING_FILE, encoding="utf-8"))


def _build_definitions():
    rows = []
    for device in _MAPPING["deviceTypes"]:
        device_type = device["deviceType"]
        for button in device["buttons"]:
            rows.append({
                "button_name": button["button_name"],
                "display": button["buttonName"].strip(),
                "device_type": device_type,
                "button_id": int(button["irCodeValue"]),
                "local_id": button["id"],
                "label": button.get("label"),
                "icon": button.get("icon"),
                "group": button.get("group"),
            })
    rows.sort(key=lambda item: (item["button_id"], item["button_name"]))
    return rows


_ROWS = _build_definitions()

# button_name -> (display_name, device_type)
BUTTONS = {row["button_name"]: (row["display"], row["device_type"])
           for row in _ROWS}

# button_name -> SA irCodeValue (= API button_id integer)
BUTTON_IDS = {row["button_name"]: row["button_id"] for row in _ROWS}

# button_name -> mapping metadata
BUTTON_META = {
    row["button_name"]: {
        "device_type": row["device_type"],
        "local_id": row["local_id"],
        "label": row["label"],
        "icon": row["icon"],
        "group": row["group"],
        "button_id": row["button_id"],
    }
    for row in _ROWS
}

# (device_type, button_id) -> button_name (unique per device type)
BUTTON_BY_DEVICE_VALUE = {
    (meta["device_type"], meta["button_id"]): button_name
    for button_name, meta in BUTTON_META.items()
}


def is_valid(button_name: str) -> bool:
    return button_name in BUTTONS


def display_name(button_name: str) -> str:
    entry = BUTTONS.get(button_name)
    return entry[0] if entry else button_name


def button_id(button_name: str):
    return BUTTON_IDS.get(button_name)


def find_by_value(device_type: str, button_id_value):
    """Resolve (canonical device_type, button_id) -> canonical button_name."""
    try:
        return BUTTON_BY_DEVICE_VALUE.get((device_type, int(button_id_value)))
    except (TypeError, ValueError):
        return None


def for_category(category: str):
    category = (category or "").upper()
    return [
        {"button_name": name, "button_id": BUTTON_IDS.get(name),
         "display_name": BUTTONS[name][0]}
        for name in sorted(BUTTONS, key=lambda n: (BUTTON_IDS[n], n))
        if BUTTONS[name][1] == category
    ]
