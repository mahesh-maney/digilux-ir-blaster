"""Local contract tests for the dictionary definition and migration logic.

Run: ./.venv/bin/python tests/test_dictionary.py
No AWS calls: the DynamoDB table and the migration are exercised with fakes.
"""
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


# ── DIC-02: one-to-one numeric mapping ───────────────────────────────────────
check("operation ids are unique", len(bd.OPERATION_IDS) == len(bd.BUTTONS))
check("ids fit uint16",
      all(1 <= op <= 65535 for op, *_ in bd.BUTTONS.values()))
check("definition validates", (bd.validate_definition() or True))

try:
    bd.validate_definition({"A": (1, "A", "COMMON"), "B": (1, "B", "COMMON")})
    check("duplicate id rejected", False)
except ValueError:
    check("duplicate id rejected", True)

try:
    bd.validate_definition({"A": (0, "A", "COMMON")})
    check("id 0 rejected", False)
except ValueError:
    check("id 0 rejected", True)

# ── DIC-03: final SA mapping (232 entries, 6 device types) ─────────────────
from collections import Counter  # noqa: E402
check("final mapping has 232 buttons", len(bd.BUTTONS) == 232)
check("operation ids are unique and below the review range",
      len(bd.OPERATION_IDS) == 232
      and all(1 <= op < bd.REVIEW_OPERATION_ID_BASE for op in bd.OPERATION_IDS))
check("every button has a legacy_code", set(bd.LEGACY_CODES) == set(bd.BUTTONS))
check("button_id (irCodeValue) is unique per device type",
      len(bd.BUTTON_BY_DEVICE_VALUE) == 232)
check("AC and FAN share values 1-6 across types, not within a type",
      {v for (t, v), _ in bd.BUTTON_BY_DEVICE_VALUE.items() if t == "AC"} >= {1, 2, 3, 4, 5, 6}
      and {v for (t, v), _ in bd.BUTTON_BY_DEVICE_VALUE.items() if t == "FAN"} >= {1, 2, 3, 4, 5, 6}
      and Counter((t, v) for (t, v) in bd.BUTTON_BY_DEVICE_VALUE).most_common(1)[0][1] == 1)
check("both Game controls exist",
      bd.is_valid("AMPLIFIER_GAME") and bd.is_valid("AMPLIFIER_SOURCE_GAME"))
check("the two Game controls have different legacy codes",
      bd.legacy_code("AMPLIFIER_GAME") == 85
      and bd.legacy_code("AMPLIFIER_SOURCE_GAME") == 116)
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
records = bd.seed_records(2)
check("every mapping button is scoped to its device type",
      all(r["category"] in dt.CATEGORIES
          and set(r["applicable_device_types"]) == {r["category"]} for r in records))
check("legacy_code and ir_code_value are written to the table row",
      all(r["legacy_code"] == bd.LEGACY_CODES[r["button_id"]]
          == r["ir_code_value"] for r in records))
check("device vocabulary follows the mapping (6 endpoint types)",
      set(dt.CATEGORIES) == {"AC", "TV", "AMPLIFIER", "PROJECTOR", "FAN", "DTH"}
      and dt.endpoint_type("AMPLIFIER") == 102 and dt.endpoint_type("DTH") == 105)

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
