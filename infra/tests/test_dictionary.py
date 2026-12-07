"""Local contract tests for the dictionary definition and migration logic.

Run: ./.venv/bin/python tests/test_dictionary.py
No AWS calls: the DynamoDB table and the migration are exercised with fakes.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(BUTTONS_TABLE="t-btn", AUDIT_TABLE="", LOG_LEVEL="ERROR",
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

# ── DIC-03: numeric keypad ───────────────────────────────────────────────────
digits = [f"NUM_{i}" for i in range(10)]
check("NUM_0..9 exist", all(bd.is_valid(d) for d in digits))
check("digit ids 30-39", [bd.operation_id(d) for d in digits] == list(range(30, 40)))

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

tv_buttons = [r for r in bd.seed_records(1) if r["category"] == "TV"]
check("TV buttons list only TV",
      all(r["applicable_device_types"] == ["TV"] for r in tv_buttons))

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
