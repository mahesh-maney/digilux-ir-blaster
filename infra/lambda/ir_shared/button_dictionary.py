"""Seed definition of the controlled button dictionary.

This module is the *seed*, not the runtime source of truth (DIC-01). The
bootstrap Lambda loads it once into the buttons table; the API reads the table.

Engineering-owned. The numeric operation_id <-> string button_id mapping is
permanent: never reuse an ID, never alias two IDs to one operation (DIC-02).
Controllers cannot create IDs; the cloud derives operation_id from the table.

Applicability (DIC-06): every button declares which device categories it
applies to. COMMON buttons declare all categories explicitly at seed time, so
the table never needs runtime interpretation. A TV button does not appear for
an AC device.
"""

# (operation_id, display_name, category)
BUTTONS = {
    # 1-99 Common
    "POWER_ON": (1, "Power On", "COMMON"),
    "POWER_OFF": (2, "Power Off", "COMMON"),
    "POWER_TOGGLE": (3, "Power Toggle", "COMMON"),
    "VOLUME_UP": (4, "Volume Up", "COMMON"),
    "VOLUME_DOWN": (5, "Volume Down", "COMMON"),
    "MUTE_TOGGLE": (6, "Mute", "COMMON"),
    "OK": (7, "OK", "COMMON"),
    "BACK": (8, "Back", "COMMON"),
    "HOME": (9, "Home", "COMMON"),
    "MENU": (10, "Menu", "COMMON"),
    "NAV_UP": (11, "Up", "COMMON"),
    "NAV_DOWN": (12, "Down", "COMMON"),
    "NAV_LEFT": (13, "Left", "COMMON"),
    "NAV_RIGHT": (14, "Right", "COMMON"),
    "EXIT": (15, "Exit", "COMMON"),
    "INPUT_SOURCE": (16, "Input Source", "COMMON"),
    "PLAY": (17, "Play", "COMMON"),
    "PAUSE": (18, "Pause", "COMMON"),
    "STOP": (19, "Stop", "COMMON"),
    "NEXT": (20, "Next", "COMMON"),
    "PREVIOUS": (21, "Previous", "COMMON"),
    "FAST_FORWARD": (22, "Fast Forward", "COMMON"),
    "REWIND": (23, "Rewind", "COMMON"),
    "SLEEP": (24, "Sleep", "COMMON"),
    # 30-39 numeric keypad (standard remote layout)
    "NUM_0": (30, "0", "COMMON"),
    "NUM_1": (31, "1", "COMMON"),
    "NUM_2": (32, "2", "COMMON"),
    "NUM_3": (33, "3", "COMMON"),
    "NUM_4": (34, "4", "COMMON"),
    "NUM_5": (35, "5", "COMMON"),
    "NUM_6": (36, "6", "COMMON"),
    "NUM_7": (37, "7", "COMMON"),
    "NUM_8": (38, "8", "COMMON"),
    "NUM_9": (39, "9", "COMMON"),
    # 100-199 TV
    "CHANNEL_UP": (100, "Channel Up", "TV"),
    "CHANNEL_DOWN": (101, "Channel Down", "TV"),
    "CHANNEL_RECALL": (102, "Channel Recall", "TV"),
    "GUIDE": (103, "Guide", "TV"),
    "INFO": (104, "Info", "TV"),
    "HDMI_1": (105, "HDMI 1", "TV"),
    "HDMI_2": (106, "HDMI 2", "TV"),
    "HDMI_3": (107, "HDMI 3", "TV"),
    "HDMI_4": (108, "HDMI 4", "TV"),
    "PICTURE_MODE": (109, "Picture Mode", "TV"),
    "ASPECT_RATIO": (110, "Aspect Ratio", "TV"),
    "SUBTITLE": (111, "Subtitle", "TV"),
    "NETFLIX": (112, "Netflix", "TV"),
    "YOUTUBE": (113, "YouTube", "TV"),
    "PRIME_VIDEO": (114, "Prime Video", "TV"),
    "RED": (115, "Red", "TV"),
    "GREEN": (116, "Green", "TV"),
    "YELLOW": (117, "Yellow", "TV"),
    "BLUE": (118, "Blue", "TV"),
    # 200-299 AC
    "TEMP_UP": (200, "Temperature Up", "AC"),
    "TEMP_DOWN": (201, "Temperature Down", "AC"),
    "MODE_COOL": (202, "Cool Mode", "AC"),
    "MODE_HEAT": (203, "Heat Mode", "AC"),
    "MODE_DRY": (204, "Dry Mode", "AC"),
    "MODE_FAN": (205, "Fan Mode", "AC"),
    "MODE_AUTO": (206, "Auto Mode", "AC"),
    "FAN_SPEED_LOW": (207, "Fan Low", "AC"),
    "FAN_SPEED_MEDIUM": (208, "Fan Medium", "AC"),
    "FAN_SPEED_HIGH": (209, "Fan High", "AC"),
    "FAN_SPEED_AUTO": (210, "Fan Auto", "AC"),
    "SWING_ON": (211, "Swing On", "AC"),
    "SWING_OFF": (212, "Swing Off", "AC"),
    "SWING_TOGGLE": (213, "Swing Toggle", "AC"),
    "TURBO": (214, "Turbo", "AC"),
    "ECO": (215, "Eco", "AC"),
    "DISPLAY_TOGGLE": (216, "Display", "AC"),
    # 300-399 STB
    "RECORD": (300, "Record", "STB"),
    "LIVE_TV": (301, "Live TV", "STB"),
    "FAVOURITES": (302, "Favourites", "STB"),
    "EPG": (303, "EPG", "STB"),
    "AUDIO_LANGUAGE": (304, "Audio Language", "STB"),
    # 400-499 Audio
    "BASS_UP": (400, "Bass Up", "AUDIO"),
    "BASS_DOWN": (401, "Bass Down", "AUDIO"),
    "TREBLE_UP": (402, "Treble Up", "AUDIO"),
    "TREBLE_DOWN": (403, "Treble Down", "AUDIO"),
    "BLUETOOTH": (404, "Bluetooth", "AUDIO"),
    "OPTICAL": (405, "Optical", "AUDIO"),
    "AUX": (406, "Aux", "AUDIO"),
    "SURROUND_TOGGLE": (407, "Surround", "AUDIO"),
    # 500-599 Fan
    "SPEED_UP": (500, "Speed Up", "FAN"),
    "SPEED_DOWN": (501, "Speed Down", "FAN"),
    "SPEED_1": (502, "Speed 1", "FAN"),
    "SPEED_2": (503, "Speed 2", "FAN"),
    "SPEED_3": (504, "Speed 3", "FAN"),
    "SPEED_4": (505, "Speed 4", "FAN"),
    "SPEED_5": (506, "Speed 5", "FAN"),
    "OSCILLATION_TOGGLE": (507, "Oscillation", "FAN"),
    "BREEZE_MODE": (508, "Breeze", "FAN"),
    # 600-699 Projector
    "KEYSTONE_UP": (600, "Keystone Up", "PROJECTOR"),
    "KEYSTONE_DOWN": (601, "Keystone Down", "PROJECTOR"),
    "ZOOM_IN": (602, "Zoom In", "PROJECTOR"),
    "ZOOM_OUT": (603, "Zoom Out", "PROJECTOR"),
    "FREEZE": (604, "Freeze", "PROJECTOR"),
    "BLANK": (605, "Blank", "PROJECTOR"),
    # 700-799 Media player
    "EJECT": (700, "Eject", "MEDIA"),
    "DISC_MENU": (701, "Disc Menu", "MEDIA"),
    "REPEAT": (702, "Repeat", "MEDIA"),
    "SHUFFLE": (703, "Shuffle", "MEDIA"),
}

# Derived at import time; the numeric IDs are the uniqueness contract.
OPERATION_IDS = {op_id: button_id for button_id, (op_id, *_rest) in BUTTONS.items()}


def is_valid(button_id: str) -> bool:
    return button_id in BUTTONS


def operation_id(button_id: str):
    entry = BUTTONS.get(button_id)
    return entry[0] if entry else None


def display_name(button_id: str) -> str:
    entry = BUTTONS.get(button_id)
    return entry[1] if entry else button_id


def for_category(category: str):
    category = category.upper()
    return [
        {"button_id": bid, "operation_id": meta[0], "display_name": meta[1]}
        for bid, meta in sorted(BUTTONS.items(), key=lambda kv: kv[1][0])
        if meta[2] == category or meta[2] == "COMMON"
    ]


# ── validation (DIC-02, DIC-07) ───────────────────────────────────────────────

# Buttons a reviewer adds get operation_ids from here up (to 65535), so a seed
# button can never collide with one.
REVIEW_OPERATION_ID_BASE = 10000
REVIEW_OPERATION_ID_MAX = 65535


def validate_definition(buttons: dict | None = None) -> None:
    """Enforce the one-to-one operation_id mapping at import and seed time.

    Raises ValueError on any conflict. This is a development-time guard: a bad
    dictionary fails the deploy rather than corrupting the table.
    """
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


validate_definition()


def seed_records(dictionary_version: int) -> list[dict]:
    """Render the dictionary as table records with explicit applicability."""
    from .device_types import resolve_applicability

    records = []
    for button_id, (op_id, display, category) in sorted(
            BUTTONS.items(), key=lambda kv: kv[1][0]):
        records.append({
            "button_id": button_id,
            "operation_id": op_id,
            "display_name": display,
            "category": category,
            "applicable_device_types": resolve_applicability(category, None),
            "is_active": True,
            "introduced_version": dictionary_version,
            "updated_version": dictionary_version,
        })
    return records
