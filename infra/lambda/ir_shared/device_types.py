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


def canonical(value: str) -> str:
    """Canonical uppercase device-type segment, alias-resolved.

    Spaces, hyphens, slashes and underscores are equivalent separators, so
    "Set-Top-Box", "set top box" and "SET_TOP_BOX" are one identity.
    """
    text = unicodedata.normalize("NFKC", value or "")
    text = _SEP.sub("_", _WS.sub(" ", text.strip())).strip("_").upper()
    return _ALIASES.get(text, text)


def is_supported(value: str) -> bool:
    return canonical(value) in CATEGORIES


def supported() -> list[str]:
    return sorted(CATEGORIES)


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
