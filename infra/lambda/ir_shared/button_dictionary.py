"""Seed definition of the controlled button dictionary.

This module is the *seed*, not the runtime source of truth (DIC-01). The
bootstrap Lambda loads it once into the buttons table; the API reads the table.

Engineering-owned. The numeric operation_id <-> string button_id mapping is
permanent: never reuse an ID, never alias two IDs to one operation (DIC-02).
Controllers cannot create IDs; the cloud derives operation_id from the table.

v2 (2026-12-15): the vocabulary is the SA's 112-name product remote mapping
(TV, DTH, Amplifier, Projector, Media). Every button is COMMON — the mapping is
manufacturer- and device-type agnostic. `operation_id` is ours (1-112 in
mapping order); the SA's numeric `irCodeValue` is carried separately in
LEGACY_CODES, because those numbers collide with the old IDs and repeat
(MEDIA_*_POWER 129/130). The vocabulary may grow: a learned name that is not
here becomes NEW_BUTTON and a reviewer adds it (operation_id from 10000).

Applicability (DIC-06): every button declares which device categories it
applies to. COMMON buttons declare all categories explicitly at seed time, so
the table never needs runtime interpretation.

Canonicalisation used when importing the mapping: upper-case, separators to
'_', a trailing '+' becomes '_UP' and a trailing '-' becomes '_DOWN'. Display
names keep the SA's text verbatim.
"""

# (operation_id, display_name, category)
BUTTONS = {
    'TV_POWER': (1, 'TV POWER', "COMMON"),
    'TV_VOLUME_DOWN': (2, 'TV Volume -', "COMMON"),
    'TV_VOLUME_UP': (3, 'TV Volume +', "COMMON"),
    'TV_MUTE': (4, 'TV Mute', "COMMON"),
    'TV_SOURCE': (5, 'TV Source', "COMMON"),
    'DTH_POWER': (6, 'DTH POWER', "COMMON"),
    'DTH_VOLUME_DOWN': (7, 'DTH Volume -', "COMMON"),
    'DTH_VOLUME_UP': (8, 'DTH Volume +', "COMMON"),
    'DTH_CHANNEL_UP': (9, 'DTH Channel +', "COMMON"),
    'DTH_CHANNEL_DOWN': (10, 'DTH Channel -', "COMMON"),
    'DTH_MUTE': (11, 'DTH Mute', "COMMON"),
    'DTH_OK_BUTTON': (12, 'DTH OK button', "COMMON"),
    'DTH_OK_R_ARROW': (13, 'DTH OK R Arrow', "COMMON"),
    'DTH_OK_L_ARROW': (14, 'DTH OK L Arrow', "COMMON"),
    'DTH_OK_U_ARROW': (15, 'DTH OK U Arrow', "COMMON"),
    'DTH_OK_D_ARROW': (16, 'DTH OK D Arrow', "COMMON"),
    'DTH_GUIDE': (17, 'DTH Guide', "COMMON"),
    'DTH_FAVORITE': (18, 'DTH Favorite', "COMMON"),
    'DTH_MENU': (19, 'DTH Menu', "COMMON"),
    'DTH_EXIT': (20, 'DTH exit', "COMMON"),
    'DTH_BUTTON_1': (21, 'DTH BUTTON 1', "COMMON"),
    'DTH_BUTTON_2': (22, 'DTH BUTTON 2', "COMMON"),
    'DTH_BUTTON_3': (23, 'DTH BUTTON 3', "COMMON"),
    'DTH_BUTTON_4': (24, 'DTH BUTTON 4', "COMMON"),
    'DTH_BUTTON_5': (25, 'DTH BUTTON 5', "COMMON"),
    'DTH_BUTTON_6': (26, 'DTH BUTTON 6', "COMMON"),
    'DTH_BUTTON_7': (27, 'DTH BUTTON 7', "COMMON"),
    'DTH_BUTTON_8': (28, 'DTH BUTTON 8', "COMMON"),
    'DTH_BUTTON_9': (29, 'DTH BUTTON 9', "COMMON"),
    'DTH_BUTTON_0': (30, 'DTH BUTTON 0', "COMMON"),
    'AMPLIFIER_POWER_ON': (31, 'Amplifier Power ON', "COMMON"),
    'AMPLIFIER_POWER_OFF': (32, 'Amplifier Power OFF', "COMMON"),
    'AMPLIFIER_VOLUME_UP': (33, 'Amplifier Volume +', "COMMON"),
    'AMPLIFIER_VOLUME_DOWN': (34, 'Amplifier Volume -', "COMMON"),
    'AMPLIFIER_MUTE': (35, 'Amplifier Mute', "COMMON"),
    'AMPLIFIER_ECHO': (36, 'Amplifier Echo', "COMMON"),
    'AMPLIFIER_MOVIE': (37, 'Amplifier Movie', "COMMON"),
    'AMPLIFIER_MUSIC': (38, 'Amplifier Music', "COMMON"),
    'AMPLIFIER_GAME': (39, 'Amplifier Game', "COMMON"),
    'AMPLIFIER_PURE': (40, 'Amplifier Pure', "COMMON"),
    'AMPLIFIER_OK_LEFT_ARROW': (41, 'Amplifier OK Left Arrow', "COMMON"),
    'AMPLIFIER_OK_RIGHT_ARROW': (42, 'Amplifier OK Right Arrow', "COMMON"),
    'AMPLIFIER_OK_UPWARD_ARROW': (43, 'Amplifier OK Upward Arrow', "COMMON"),
    'AMPLIFIER_OK_DOWNWARD_ARROW': (44, 'Amplifier OK Downward Arrow', "COMMON"),
    'AMPLIFIER_OK_BUTTON': (45, 'Amplifier OK button', "COMMON"),
    'AMPLIFIER_INFO': (46, 'Amplifier Info', "COMMON"),
    'AMPLIFIER_OPTION': (47, 'Amplifier Option', "COMMON"),
    'AMPLIFIER_BACK': (48, 'Amplifier Back', "COMMON"),
    'AMPLIFIER_SETUP': (49, 'Amplifier Setup', "COMMON"),
    'AMPLIFIER_CHANNEL_UP': (50, 'Amplifier Channel +', "COMMON"),
    'AMPLIFIER_CHANNEL_DOWN': (51, 'Amplifier Channel -', "COMMON"),
    'AMPLIFIER_PAGE_UP': (52, 'Amplifier Page Up', "COMMON"),
    'AMPLIFIER_PAGE_DOWN': (53, 'Amplifier Page Down', "COMMON"),
    'AMPLIFIER_TUNE_UP': (54, 'Amplifier Tune +', "COMMON"),
    'AMPLIFIER_TUNE_DOWN': (55, 'Amplifier Tune -', "COMMON"),
    'AMPLIFIER_MENU': (56, 'Amplifier Menu', "COMMON"),
    'AMPLIFIER_SUB_MENU': (57, 'Amplifier Sub Menu', "COMMON"),
    'AMPLIFIER_PLAY': (58, 'Amplifier Play', "COMMON"),
    'AMPLIFIER_PAUSE': (59, 'Amplifier Pause', "COMMON"),
    'AMPLIFIER_STOP': (60, 'Amplifier Stop', "COMMON"),
    'AMPLIFIER_RETURN': (61, 'Amplifier Return', "COMMON"),
    'AMPLIFIER_ZONE_2_POWER_ON': (62, 'Amplifier Zone 2 Power ON', "COMMON"),
    'AMPLIFIER_ZONE_2_POWER_OFF': (63, 'Amplifier Zone 2 Power OFF', "COMMON"),
    'AMPLIFIER_ZONE_2_VOLUME_DOWN': (64, 'Amplifier Zone 2 Volume -', "COMMON"),
    'AMPLIFIER_ZONE_2_VOLUME_UP': (65, 'Amplifier Zone 2 Volume +', "COMMON"),
    'AMPLIFIER_ZONE_2_SOURCE': (66, 'Amplifier Zone 2 Source', "COMMON"),
    'AMPLIFIER_CBL_SAT': (67, 'Amplifier CBL/SAT', "COMMON"),
    'AMPLIFIER_DVD': (68, 'Amplifier DVD', "COMMON"),
    'AMPLIFIER_BLU_RAY': (69, 'Amplifier Blu-ray', "COMMON"),
    # The mapping has two "Amplifier Game" entries: 85 is a sound mode, 116 is
    # an input source. They are different controls and must stay distinct.
    'AMPLIFIER_SOURCE_GAME': (70, 'Amplifier Game', "COMMON"),
    'AMPLIFIER_AUX': (71, 'Amplifier Aux', "COMMON"),
    'AMPLIFIER_MEDIA_PLAYER': (72, 'Amplifier Media Player', "COMMON"),
    'AMPLIFIER_IPOD_USB': (73, 'Amplifier iPod/USB', "COMMON"),
    'AMPLIFIER_TV_AUDIO': (74, 'Amplifier Tv Audio', "COMMON"),
    'AMPLIFIER_FM': (75, 'Amplifier FM', "COMMON"),
    'AMPLIFIER_NETWORK': (76, 'Amplifier Network', "COMMON"),
    'AMPLIFIER_BLANK_BUTTON': (77, 'Amplifier Blank Button', "COMMON"),
    'AMPLIFIER_RADIO': (78, 'Amplifier Radio', "COMMON"),
    'PROJECTOR_ON': (79, 'Projector ON', "COMMON"),
    'PROJECTOR_OFF': (80, 'Projector OFF', "COMMON"),
    'PROJECTOR_HDMI1': (81, 'Projector HDMI1', "COMMON"),
    'PROJECTOR_HDMI2': (82, 'Projector HDMI2', "COMMON"),
    'MEDIA_MASTER_POWER1': (83, 'Media Master Power1', "COMMON"),
    'MEDIA_MASTER_POWER2': (84, 'Media Master Power2', "COMMON"),
    'MEDIA_SUB_POWER1': (85, 'Media Sub Power1', "COMMON"),
    'MEDIA_SUB_POWER2': (86, 'Media Sub Power2', "COMMON"),
    'MEDIA_POWER_ON': (87, 'Media Power ON', "COMMON"),
    'MEDIA_POWER_OFF': (88, 'Media Power OFF', "COMMON"),
    'MEDIA_VOLUME_DOWN': (89, 'Media Volume -', "COMMON"),
    'MEDIA_VOLUME_UP': (90, 'Media Volume +', "COMMON"),
    'MEDIA_MUTE': (91, 'Media Mute', "COMMON"),
    'MEDIA_OK_LEFT_ARROW': (92, 'Media OK Left Arrow', "COMMON"),
    'MEDIA_OK_RIGHT_ARROW': (93, 'Media OK Right Arrow', "COMMON"),
    'MEDIA_OK_UPWARD_ARROW': (94, 'Media OK Upward Arrow', "COMMON"),
    'MEDIA_OK_DOWNWARD_ARROW': (95, 'Media OK Downward Arrow', "COMMON"),
    'MEDIA_OK_BUTTON': (96, 'Media OK button', "COMMON"),
    'MEDIA_INFO': (97, 'Media Info', "COMMON"),
    'MEDIA_OPTION': (98, 'Media Option', "COMMON"),
    'MEDIA_BACK': (99, 'Media Back', "COMMON"),
    'MEDIA_SETUP': (100, 'Media Setup', "COMMON"),
    'MEDIA_CHANNEL_DOWN': (101, 'Media Channel -', "COMMON"),
    'MEDIA_CHANNEL_UP': (102, 'Media Channel +', "COMMON"),
    'MEDIA_PAGE_UP': (103, 'Media Page Up', "COMMON"),
    'MEDIA_PAGE_DOWN': (104, 'Media Page Down', "COMMON"),
    'MEDIA_TUNE_UP': (105, 'Media Tune +', "COMMON"),
    'MEDIA_TUNE_DOWN': (106, 'Media Tune -', "COMMON"),
    'MEDIA_MENU': (107, 'Media Menu', "COMMON"),
    'MEDIA_SUB_MENU': (108, 'Media Sub Menu', "COMMON"),
    'MEDIA_PLAY': (109, 'Media Play', "COMMON"),
    'MEDIA_PAUSE': (110, 'Media Pause', "COMMON"),
    'MEDIA_STOP': (111, 'Media Stop', "COMMON"),
    'MEDIA_RETURN': (112, 'Media Return', "COMMON"),
}

# The SA's irCodeValue. Deliberately NOT unique: several Media power names
# share 129/130. Stored on the button row so the app/firmware can keep using
# its own numbering while operation_id stays ours.
LEGACY_CODES = {
    'TV_POWER': 35,
    'TV_VOLUME_DOWN': 36,
    'TV_VOLUME_UP': 37,
    'TV_MUTE': 38,
    'TV_SOURCE': 39,
    'DTH_POWER': 40,
    'DTH_VOLUME_DOWN': 42,
    'DTH_VOLUME_UP': 43,
    'DTH_CHANNEL_UP': 50,
    'DTH_CHANNEL_DOWN': 49,
    'DTH_MUTE': 44,
    'DTH_OK_BUTTON': 55,
    'DTH_OK_R_ARROW': 52,
    'DTH_OK_L_ARROW': 51,
    'DTH_OK_U_ARROW': 53,
    'DTH_OK_D_ARROW': 54,
    'DTH_GUIDE': 45,
    'DTH_FAVORITE': 46,
    'DTH_MENU': 47,
    'DTH_EXIT': 48,
    'DTH_BUTTON_1': 56,
    'DTH_BUTTON_2': 57,
    'DTH_BUTTON_3': 58,
    'DTH_BUTTON_4': 59,
    'DTH_BUTTON_5': 60,
    'DTH_BUTTON_6': 61,
    'DTH_BUTTON_7': 62,
    'DTH_BUTTON_8': 63,
    'DTH_BUTTON_9': 64,
    'DTH_BUTTON_0': 65,
    'AMPLIFIER_POWER_ON': 77,
    'AMPLIFIER_POWER_OFF': 78,
    'AMPLIFIER_VOLUME_UP': 79,
    'AMPLIFIER_VOLUME_DOWN': 80,
    'AMPLIFIER_MUTE': 81,
    'AMPLIFIER_ECHO': 82,
    'AMPLIFIER_MOVIE': 83,
    'AMPLIFIER_MUSIC': 84,
    'AMPLIFIER_GAME': 85,
    'AMPLIFIER_PURE': 86,
    'AMPLIFIER_OK_LEFT_ARROW': 87,
    'AMPLIFIER_OK_RIGHT_ARROW': 88,
    'AMPLIFIER_OK_UPWARD_ARROW': 89,
    'AMPLIFIER_OK_DOWNWARD_ARROW': 90,
    'AMPLIFIER_OK_BUTTON': 91,
    'AMPLIFIER_INFO': 92,
    'AMPLIFIER_OPTION': 93,
    'AMPLIFIER_BACK': 94,
    'AMPLIFIER_SETUP': 95,
    'AMPLIFIER_CHANNEL_UP': 96,
    'AMPLIFIER_CHANNEL_DOWN': 97,
    'AMPLIFIER_PAGE_UP': 98,
    'AMPLIFIER_PAGE_DOWN': 99,
    'AMPLIFIER_TUNE_UP': 100,
    'AMPLIFIER_TUNE_DOWN': 101,
    'AMPLIFIER_MENU': 102,
    'AMPLIFIER_SUB_MENU': 103,
    'AMPLIFIER_PLAY': 104,
    'AMPLIFIER_PAUSE': 105,
    'AMPLIFIER_STOP': 106,
    'AMPLIFIER_RETURN': 107,
    'AMPLIFIER_ZONE_2_POWER_ON': 108,
    'AMPLIFIER_ZONE_2_POWER_OFF': 109,
    'AMPLIFIER_ZONE_2_VOLUME_DOWN': 110,
    'AMPLIFIER_ZONE_2_VOLUME_UP': 111,
    'AMPLIFIER_ZONE_2_SOURCE': 112,
    'AMPLIFIER_CBL_SAT': 113,
    'AMPLIFIER_DVD': 114,
    'AMPLIFIER_BLU_RAY': 115,
    'AMPLIFIER_SOURCE_GAME': 116,
    'AMPLIFIER_AUX': 117,
    'AMPLIFIER_MEDIA_PLAYER': 118,
    'AMPLIFIER_IPOD_USB': 119,
    'AMPLIFIER_TV_AUDIO': 120,
    'AMPLIFIER_FM': 121,
    'AMPLIFIER_NETWORK': 122,
    'AMPLIFIER_BLANK_BUTTON': 123,
    'AMPLIFIER_RADIO': 124,
    'PROJECTOR_ON': 125,
    'PROJECTOR_OFF': 126,
    'PROJECTOR_HDMI1': 127,
    'PROJECTOR_HDMI2': 128,
    'MEDIA_MASTER_POWER1': 129,
    'MEDIA_MASTER_POWER2': 130,
    'MEDIA_SUB_POWER1': 129,
    'MEDIA_SUB_POWER2': 130,
    'MEDIA_POWER_ON': 129,
    'MEDIA_POWER_OFF': 130,
    'MEDIA_VOLUME_DOWN': 131,
    'MEDIA_VOLUME_UP': 132,
    'MEDIA_MUTE': 133,
    'MEDIA_OK_LEFT_ARROW': 134,
    'MEDIA_OK_RIGHT_ARROW': 135,
    'MEDIA_OK_UPWARD_ARROW': 136,
    'MEDIA_OK_DOWNWARD_ARROW': 137,
    'MEDIA_OK_BUTTON': 138,
    'MEDIA_INFO': 139,
    'MEDIA_OPTION': 140,
    'MEDIA_BACK': 141,
    'MEDIA_SETUP': 142,
    'MEDIA_CHANNEL_DOWN': 143,
    'MEDIA_CHANNEL_UP': 144,
    'MEDIA_PAGE_UP': 145,
    'MEDIA_PAGE_DOWN': 146,
    'MEDIA_TUNE_UP': 147,
    'MEDIA_TUNE_DOWN': 148,
    'MEDIA_MENU': 149,
    'MEDIA_SUB_MENU': 150,
    'MEDIA_PLAY': 151,
    'MEDIA_PAUSE': 152,
    'MEDIA_STOP': 153,
    'MEDIA_RETURN': 154,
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


def legacy_code(button_id: str):
    """The SA's irCodeValue for a seed button, or None for added buttons."""
    return LEGACY_CODES.get(button_id)


def for_category(category: str):
    category = category.upper()
    return [
        {"button_id": bid, "operation_id": meta[0], "display_name": meta[1],
         "legacy_code": LEGACY_CODES.get(bid)}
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

    for button_id, code in LEGACY_CODES.items():
        if button_id not in buttons:
            raise ValueError(f"legacy_code for unknown button: {button_id}")
        if not isinstance(code, int) or isinstance(code, bool) or code < 0:
            raise ValueError(f"{button_id}: legacy_code must be a non-negative integer")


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
        records.append(record)
    return records
