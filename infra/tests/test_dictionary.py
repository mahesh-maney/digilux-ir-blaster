"""Local contract tests for the dictionary definition and migration logic.

Run: ./.venv/bin/python tests/test_dictionary.py
No AWS calls: the DynamoDB table and the migration are exercised with fakes.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(BUTTONS_TABLE="t-btn", MANUFACTURERS_TABLE="ir-manufacturers", AUDIT_TABLE="", LOG_LEVEL="ERROR",
                  CODES_TABLE="t-codes", CONFLICTS_TABLE="t-conf")

from ir_shared import button_dictionary as bd, device_types as dt  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {extra}")


# ── DIC-02: stable button_name and integer button_id ─────────────────────────
check("every button has an integer button_id", set(bd.BUTTON_IDS) == set(bd.BUTTONS))
check("button_ids fit uint16",
      all(isinstance(v, int) and 0 <= v <= 65535 for v in bd.BUTTON_IDS.values()))
check("every button has a display name and device type",
      all(isinstance(v, tuple) and len(v) == 2 and v[0] and v[1] in dt.CATEGORIES
          for v in bd.BUTTONS.values()))

# ── DIC-03: final SA mapping (232 entries, 6 device types) ─────────────────
from collections import Counter  # noqa: E402
check("final mapping has 232 buttons", len(bd.BUTTONS) == 232)
check("every button has a button_id", set(bd.BUTTON_IDS) == set(bd.BUTTONS))
check("button_id (irCodeValue) is unique per device type",
      len(bd.BUTTON_BY_DEVICE_VALUE) == 232)
check("AC and FAN share values 1-6 across types, not within a type",
      {v for (t, v), _ in bd.BUTTON_BY_DEVICE_VALUE.items() if t == "AC"} >= {1, 2, 3, 4, 5, 6}
      and {v for (t, v), _ in bd.BUTTON_BY_DEVICE_VALUE.items() if t == "FAN"} >= {1, 2, 3, 4, 5, 6}
      and Counter((t, v) for (t, v) in bd.BUTTON_BY_DEVICE_VALUE).most_common(1)[0][1] == 1)
check("both Game controls exist",
      bd.is_valid("AMPLIFIER_GAME") and bd.is_valid("AMPLIFIER_SOURCE_GAME"))
check("the two Game controls have different button_ids",
      bd.button_id("AMPLIFIER_GAME") == 85
      and bd.button_id("AMPLIFIER_SOURCE_GAME") == 116)
check("removed old media master/sub buttons are gone",
      not any(bd.is_valid(x) for x in (
          "MEDIA_MASTER_POWER1", "MEDIA_MASTER_POWER2",
          "MEDIA_SUB_POWER1", "MEDIA_SUB_POWER2")))

# ── DIC-04: single vocabulary ────────────────────────────────────────────────
import ir_shared.validators as v  # noqa: E402
import ir_shared.repository as repo  # noqa: E402

cases = {
    "Television": "TV", "TV": "TV", "TVs": "TV",
    "AV_Receiver": "AMPLIFIER", "Soundbar": "AMPLIFIER",
    "Air Conditioner": "AC", "DTH": "DTH",
}
check("aliases resolve consistently",
      all(repo.canonical_device_type(k) == v.canonical_device_type(k) == dt.canonical(k)
          for k in cases))
check("alias targets are correct",
      all(dt.canonical(k) == expected for k, expected in cases.items()))

# ── DIC-06: applicability ────────────────────────────────────────────────────
check("every mapping button is scoped to its device type",
      all(meta["device_type"] in dt.CATEGORIES
          and (meta["device_type"], meta["button_id"]) in bd.BUTTON_BY_DEVICE_VALUE
          for meta in bd.BUTTON_META.values()))
check("row metadata carries button_id and no legacy/operation fields",
      all(meta["button_id"] == bd.BUTTON_IDS[name]
          and "legacy_code" not in meta and "operation_id" not in meta
          for name, meta in bd.BUTTON_META.items()))
check("device vocabulary follows the mapping (6 endpoint types)",
      set(dt.CATEGORIES) == {"AC", "TV", "AMPLIFIER", "PROJECTOR", "FAN", "DTH"}
      and dt.endpoint_type("AMPLIFIER") == 102 and dt.endpoint_type("DTH") == 105)
_mapping = json.load(open(os.path.join(ROOT, "lambda", "ir_shared", "button_mapping.json"),
                          encoding="utf-8"))
check("mapping deviceType values are the canonical API names",
      {device["deviceType"] for device in _mapping["deviceTypes"]}
      == set(dt.CATEGORIES))
check("mapping stores the canonical button_name for every entry",
      all(button.get("button_name") in bd.BUTTONS
          and bd.BUTTON_META[button["button_name"]]["local_id"] == button["id"]
          and bd.BUTTON_META[button["button_name"]]["device_type"] == device["deviceType"]
          for device in _mapping["deviceTypes"]
          for button in device["buttons"])
      and sum(len(device["buttons"]) for device in _mapping["deviceTypes"]) == 232)

check("TV button not applicable to AC", not dt.applicable("TV", "AC"))
check("COMMON button applicable to AC", dt.applicable("COMMON", "AC"))
check("Television resolves before applicability",
      dt.applicable("TV", "Television"))

resolved = dt.resolve_applicability("COMMON", ["TV", "AC"])
check("applicability expands from declared list", resolved == ["AC", "TV"], resolved)
try:
    dt.resolve_applicability("TV", ["TOASTER"])
    check("unknown device type rejected", False)
except ValueError:
    check("unknown device type rejected", True)

# ── summary ──────────────────────────────────────────────────────────────────
print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
