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

# ── DIC-03: v2 vocabulary (SA mapping, 2026-12-15) ──────────────────────────
check("v2 vocabulary has 112 buttons", len(bd.BUTTONS) == 112)
check("operation ids are 1-112", sorted(bd.OPERATION_IDS) == list(range(1, 113)))
check("every button has a legacy_code", set(bd.LEGACY_CODES) == set(bd.BUTTONS))
from collections import Counter  # noqa: E402
_legacy_counts = Counter(bd.LEGACY_CODES.values())
check("shared legacy codes kept per button",
      _legacy_counts[129] == 3 and _legacy_counts[130] == 3)
check("both Game controls exist",
      bd.is_valid("AMPLIFIER_GAME") and bd.is_valid("AMPLIFIER_SOURCE_GAME"))
check("the two Game controls have different legacy codes",
      bd.legacy_code("AMPLIFIER_GAME") == 85
      and bd.legacy_code("AMPLIFIER_SOURCE_GAME") == 116)

# ── DIC-04: single vocabulary ────────────────────────────────────────────────
import ir_shared.validators as v  # noqa: E402
import ir_shared.repository as repo  # noqa: E402

cases = {
    "Television": "TV", "TV": "TV", "TVs": "TV",
    "AV_Receiver": "AUDIO", "Soundbar": "AUDIO",
    "Air Conditioner": "AC", "Set-Top-Box": "STB",
}
check("aliases resolve consistently",
      all(repo.canonical_device_type(k) == v.canonical_device_type(k) == dt.canonical(k)
          for k in cases))
check("alias targets are correct",
      all(dt.canonical(k) == expected for k, expected in cases.items()))

# ── DIC-06: applicability ────────────────────────────────────────────────────
common = bd.seed_records(1)[0]
check("COMMON button applies to all categories",
      set(common["applicable_device_types"]) == set(dt.CATEGORIES))

records = bd.seed_records(2)
check("every v2 button is COMMON",
      all(r["category"] == "COMMON" for r in records))
check("every v2 button applies to all categories",
      all(set(r["applicable_device_types"]) == set(dt.CATEGORIES) for r in records))
check("legacy_code is written to the table row",
      bd.seed_records(2)[0]["legacy_code"] == bd.LEGACY_CODES[bd.seed_records(2)[0]["button_id"]])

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
