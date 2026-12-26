"""Seed definition of the controlled button dictionary.

The final product mapping (`button_mapping.json`, 232 entries across six
device types: AC, TV, Amplifier, Projector, Fan, DTH) is the single source of
truth. Each entry is scoped to its device type; its integer `button_id` is the
SA `irCodeValue`. `button_name` is the permanent canonical string key.

The mapping file is bundled in the Lambda asset and served from memory by
`dictionary.py`; there is no dictionary DynamoDB table.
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

# Canonical names carried over from the earlier vocabulary keep their existing
# spelling (e.g. MEDIA_* on Amplifier). Purely a naming rule; no ids.
_PRESERVED_BUTTON_NAMES = frozenset({
    'TV_POWER', 'TV_VOLUME_DOWN', 'TV_VOLUME_UP', 'TV_MUTE',
    'TV_SOURCE', 'DTH_POWER', 'DTH_VOLUME_DOWN', 'DTH_VOLUME_UP',
    'DTH_CHANNEL_UP', 'DTH_CHANNEL_DOWN', 'DTH_MUTE', 'DTH_OK_BUTTON',
    'DTH_OK_R_ARROW', 'DTH_OK_L_ARROW', 'DTH_OK_U_ARROW', 'DTH_OK_D_ARROW',
    'DTH_GUIDE', 'DTH_FAVORITE', 'DTH_MENU', 'DTH_EXIT', 'DTH_BUTTON_1',
    'DTH_BUTTON_2', 'DTH_BUTTON_3', 'DTH_BUTTON_4', 'DTH_BUTTON_5',
    'DTH_BUTTON_6', 'DTH_BUTTON_7', 'DTH_BUTTON_8', 'DTH_BUTTON_9',
    'DTH_BUTTON_0', 'AMPLIFIER_POWER_ON', 'AMPLIFIER_POWER_OFF',
    'AMPLIFIER_VOLUME_UP', 'AMPLIFIER_VOLUME_DOWN', 'AMPLIFIER_MUTE',
    'AMPLIFIER_ECHO', 'AMPLIFIER_MOVIE', 'AMPLIFIER_MUSIC',
    'AMPLIFIER_GAME', 'AMPLIFIER_PURE', 'AMPLIFIER_OK_LEFT_ARROW',
    'AMPLIFIER_OK_RIGHT_ARROW', 'AMPLIFIER_OK_UPWARD_ARROW',
    'AMPLIFIER_OK_DOWNWARD_ARROW', 'AMPLIFIER_OK_BUTTON', 'AMPLIFIER_INFO',
    'AMPLIFIER_OPTION', 'AMPLIFIER_BACK', 'AMPLIFIER_SETUP',
    'AMPLIFIER_CHANNEL_UP', 'AMPLIFIER_CHANNEL_DOWN', 'AMPLIFIER_PAGE_UP',
    'AMPLIFIER_PAGE_DOWN', 'AMPLIFIER_TUNE_UP', 'AMPLIFIER_TUNE_DOWN',
    'AMPLIFIER_MENU', 'AMPLIFIER_SUB_MENU', 'AMPLIFIER_PLAY',
    'AMPLIFIER_PAUSE', 'AMPLIFIER_STOP', 'AMPLIFIER_RETURN',
    'AMPLIFIER_ZONE_2_POWER_ON', 'AMPLIFIER_ZONE_2_POWER_OFF',
    'AMPLIFIER_ZONE_2_VOLUME_DOWN', 'AMPLIFIER_ZONE_2_VOLUME_UP',
    'AMPLIFIER_ZONE_2_SOURCE', 'AMPLIFIER_CBL_SAT', 'AMPLIFIER_DVD',
    'AMPLIFIER_BLU_RAY', 'AMPLIFIER_SOURCE_GAME', 'AMPLIFIER_AUX',
    'AMPLIFIER_MEDIA_PLAYER', 'AMPLIFIER_IPOD_USB', 'AMPLIFIER_TV_AUDIO',
    'AMPLIFIER_FM', 'AMPLIFIER_NETWORK', 'AMPLIFIER_BLANK_BUTTON',
    'AMPLIFIER_RADIO', 'PROJECTOR_ON', 'PROJECTOR_OFF', 'PROJECTOR_HDMI1',
    'PROJECTOR_HDMI2', 'MEDIA_POWER_ON', 'MEDIA_POWER_OFF',
    'MEDIA_VOLUME_DOWN', 'MEDIA_VOLUME_UP', 'MEDIA_MUTE',
    'MEDIA_OK_LEFT_ARROW', 'MEDIA_OK_RIGHT_ARROW', 'MEDIA_OK_UPWARD_ARROW',
    'MEDIA_OK_DOWNWARD_ARROW', 'MEDIA_OK_BUTTON', 'MEDIA_INFO',
    'MEDIA_OPTION', 'MEDIA_BACK', 'MEDIA_SETUP', 'MEDIA_CHANNEL_DOWN',
    'MEDIA_CHANNEL_UP', 'MEDIA_PAGE_UP', 'MEDIA_PAGE_DOWN', 'MEDIA_TUNE_UP',
    'MEDIA_TUNE_DOWN', 'MEDIA_MENU', 'MEDIA_SUB_MENU', 'MEDIA_PLAY',
    'MEDIA_PAUSE', 'MEDIA_STOP', 'MEDIA_RETURN',
})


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
            elif canonical not in _PRESERVED_BUTTON_NAMES and not (
                    canonical.startswith(device_type + "_") or canonical == device_type):
                canonical = f"{device_type}_{canonical}"
            rows.append({
                "button_name": canonical,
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
