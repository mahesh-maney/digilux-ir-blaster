"""Single source of truth for device vocabulary and button applicability (DIC-04, DIC-06).

Every module that needs to canonicalise a device type imports from here. There
must be exactly one alias map in the codebase: two maps drift, and a drifted
alias means the same model lands under two catalog keys.

Categories
----------
The dictionary category set is fixed and small. `COMMON` is not a category —
it is the flag that a button applies to every supported category.
"""
import re
import unicodedata

from . import config

# The canonical categories. Anything else is rejected, not guessed.
CATEGORIES = ("TV", "AC", "STB", "FAN", "AUDIO", "PROJECTOR", "MEDIA")

_ALIASES = {
    # TV
    "TELEVISION": "TV", "TVS": "TV", "TV_SET": "TV", "SMART_TV": "TV",
    # AC
    "AIR_CONDITIONER": "AC", "AIRCONDITIONER": "AC", "ACS": "AC",
    "AIR_CONDITIONERS": "AC", "SPLIT_AC": "AC",
    # STB
    "SET_TOP_BOX": "STB", "SETTOPBOX": "STB", "STB_DEVICE": "STB",
    "CABLE_BOX": "STB", "CABLE_BOXES": "STB", "DTH": "STB", "DVB-T": "STB",
    # FAN
    "FANS": "FAN", "CEILING_FAN": "FAN",
    # AUDIO
    "AUDIO_AND_VIDEO_RECEIVERS": "AUDIO", "AV_RECEIVER": "AUDIO",
    "SPEAKERS": "AUDIO", "SOUNDBAR": "AUDIO", "SOUND_BAR": "AUDIO",
    "AMPLIFIER": "AUDIO", "HOME_THEATRE": "AUDIO",
    # PROJECTOR
    "PROJECTORS": "PROJECTOR",
    # MEDIA
    "MEDIA_PLAYER": "MEDIA", "DVD_PLAYER": "MEDIA", "DVD_PLAYERS": "MEDIA",
    "BLU-RAY": "MEDIA", "BLURAY": "MEDIA", "BLU_RAY": "MEDIA",
    "CD_PLAYER": "MEDIA", "VCR": "MEDIA",
}

_WS = re.compile(r"\s+")


_SEP = re.compile(r"[\s\-_/]+")


def _endpoint_name(value) -> str | None:
    """The device-type name for a firmware endpoint code ("102" -> AUDIO).

    Callers on the wire may use the code instead of the name; the firmware's
    codes are the same five numbers `/device-types` publishes. Only exact
    codes map — an unknown number stays an unknown device type.
    """
    text = str(value).strip()
    if not text.isdigit():
        return None
    return from_endpoint_code(int(text))


def from_endpoint_code(code) -> str | None:
    """The canonical device-type name for a firmware endpoint number."""
    try:
        number = int(code)
    except (TypeError, ValueError):
        return None
    for name, value in config.ENDPOINT_TYPES.items():
        if int(value) == number:
            return name
    return None


def canonical(value: str) -> str:
    """Canonical uppercase device-type segment, alias-resolved.

    Spaces, hyphens, slashes and underscores are equivalent separators, so
    "Set-Top-Box", "set top box" and "SET_TOP_BOX" are one identity. A firmware
    endpoint code is equivalent to its name: "102" and "Amplifier" are AUDIO.
    """
    by_code = _endpoint_name(value)
    if by_code is not None:
        return by_code
    text = unicodedata.normalize("NFKC", value or "")
    text = _SEP.sub("_", _WS.sub(" ", text.strip())).strip("_").upper()
    return _ALIASES.get(text, text)


def is_supported(value: str) -> bool:
    return canonical(value) in CATEGORIES


def supported() -> list[str]:
    return sorted(CATEGORIES)


# Firmware endpoint types. These numbers are device-type codes the firmware
# already uses on the wire (see the controller's endpointTypeIr* constants),
# NOT button ids or operation ids. Only types the firmware can drive have one;
# STB and MEDIA will get numbers when the firmware gains those endpoints.
# The values live in config/<env>.json (`endpointTypes`) and reach the Lambda
# as the ENDPOINT_TYPES environment variable; they must be identical in every
# environment and version with the firmware.
def endpoint_type(value: str):
    """The firmware endpoint number for a device type, or None if it has none."""
    return config.ENDPOINT_TYPES.get(canonical(value))


def endpoint_types() -> list[dict]:
    """The device types with an endpoint number, as {id, name}, alphabetical."""
    return [{"id": int(config.ENDPOINT_TYPES[name]), "name": name}
            for name in sorted(config.ENDPOINT_TYPES)]


def applicable(button_category: str, device_type: str) -> bool:
    """DIC-06: a button applies if it is COMMON or its category matches."""
    category = (button_category or "").upper()
    if category == "COMMON":
        return True
    return category == canonical(device_type)


def resolve_applicability(category: str, declared_types):
    """Expand a button's applicability into an explicit, validated list.

    `declared_types` may be None (derive from category) or an explicit list.
    An explicit list must be a subset of CATEGORIES (plus COMMON semantics).
    """
    category = (category or "").upper()
    if declared_types is None:
        if category == "COMMON":
            return list(CATEGORIES)
        if category not in CATEGORIES:
            raise ValueError(f"Unknown button category: {category}")
        return [category]

    resolved = []
    for entry in declared_types:
        canonical_entry = canonical(entry)
        if canonical_entry == "COMMON":
            resolved.extend(CATEGORIES)
            continue
        if canonical_entry not in CATEGORIES:
            raise ValueError(f"Unknown device type in applicability: {entry}")
        resolved.append(canonical_entry)
    return sorted(set(resolved))
