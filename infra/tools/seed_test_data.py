"""Seed realistic test catalog data into dev (10 real brands x 6 device types x 5 models).

Dry-run by default: prints the plan only. Pass --yes to write.

Shape:
  - 10 manufacturers: Samsung, LG, Sony, Panasonic, Philips, TCL, Hisense,
    Xiaomi, Toshiba, Sharp
  - 6 supported device types from the final SA mapping:
    TV, AC, AMPLIFIER, PROJECTOR, FAN, DTH
  - 5 realistic-looking model numbers per device type
  - 300 models total
  - 3 different users (existing dev Cognito users, cycled per button):
      app      81430daa-50f1-70a6-b50e-b479e4fa22a1 (ir-postman-test)
      reviewer 61138d8a-5091-7017-3d1a-759158c8b020 (ir-postman-reviewer, approves)
      sa       d1e3bd8a-0031-70c2-83ce-bcb1d0382869 (ir-sa)
  - per model: 3 APPROVED master codes, one per type from the final mapping
    (TV POWER / Volume + / Volume -, etc.), one submitted by each of the 3
    users, approved by the reviewer;
  - per model: 3 PENDING submissions, one per type from the final mapping
    (TV Mute / Source / Channel +, etc.), one per user, left in the review
    queue (only visible in that user's pending download fallback until
    approved).

Writes go through the service's own code (`ir_shared.submissions.record` and
`ir_shared.submissions.approve`), the same path as the learn/approve API.
Idempotent: existing masters/submissions are skipped on re-runs.

The old placeholder dataset (SeedBrand01 .. SeedBrand10) can be removed with:

    infra/.venv/bin/python infra/tools/seed_test_data.py --remove-legacy        # preview
    infra/.venv/bin/python infra/tools/seed_test_data.py --remove-legacy --yes  # delete

    infra/.venv/bin/python infra/tools/seed_test_data.py          # plan only
    infra/.venv/bin/python infra/tools/seed_test_data.py --yes    # write to dev
"""
import argparse
import collections
import concurrent.futures
import hashlib
import json
import os
import sys
import time

INFRA = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = json.load(open(os.path.join(INFRA, "config", "dev.json")))
PREFIX = CONFIG["namePrefix"]

os.environ.setdefault("AWS_REGION", CONFIG["region"])
os.environ.setdefault("AWS_DEFAULT_REGION", CONFIG["region"])
os.environ.update(
    CODES_TABLE=f"{PREFIX}-codes",
    BUTTONS_TABLE=f"{PREFIX}-buttons",
    CONFLICTS_TABLE=f"{PREFIX}-conflicts",
    MANUFACTURERS_TABLE=f"{PREFIX}-manufacturers",
    SUBMISSIONS_TABLE=f"{PREFIX}-submissions",
    DICTIONARY_VERSION=str(CONFIG.get("dictionaryVersion", 2)),
    LOG_LEVEL="ERROR",
    AUDIT_ENABLED="false",
)
sys.path.insert(0, os.path.join(INFRA, "lambda"))

from ir_shared import repository, submissions  # noqa: E402

DEVICE_TYPES = ["TV", "AC", "AMPLIFIER", "PROJECTOR", "FAN", "DTH"]
MODELS_PER_TYPE = 5

LEGACY_MANUFACTURERS = [f"SeedBrand{i:02d}" for i in range(1, 11)]

# ── realistic manufacturer / model catalogue ─────────────────────────────────
TV_SIZES = (43, 50, 55, 65, 75)
TV_PATTERNS = {
    "Samsung": ("UA", "CU8000"),
    "LG": ("", "UR7500"),
    "Sony": ("KD-", "X75L"),
    "Panasonic": ("TH-", "MX700"),
    "Philips": ("", "PUS7608"),
    "TCL": ("", "C655"),
    "Hisense": ("", "A6K"),
    "Xiaomi": ("L", "M5-5ASP"),
    "Toshiba": ("", "V35KU"),
    "Sharp": ("LC-", "C6600X"),
}
AC_CODES = (12, 15, 18, 20, 24)
AC_PATTERNS = {
    "Samsung": ("AR", "CYLZABE"),
    "LG": ("KT-Q", "ENXA"),
    "Sony": ("SA-", "AC"),
    "Panasonic": ("CS-", "KU"),
    "Philips": ("AC-", "PH"),
    "TCL": ("TAC-", "INV"),
    "Hisense": ("AS-", "INV"),
    "Xiaomi": ("KFR-", "X1"),
    "Toshiba": ("RAS-", "G3KV"),
    "Sharp": ("AY-", "XP"),
}
AMPLIFIER_MODELS = {
    "Samsung": ["HW-B450", "HW-B550", "HW-B650", "HW-Q600C", "HW-Q800C"],
    "LG": ["SN5Y", "SN7Y", "S65Q", "S75Q", "S95QR"],
    "Sony": ["HT-S200", "HT-S400", "HT-A3000", "HT-A5000", "HT-A7000"],
    "Panasonic": ["SC-HTB200", "SC-HTB400", "SC-HTB500", "SC-HTB600", "SC-HTB70"],
    "Philips": ["HTL3310", "TAB5305", "TAB6305", "TAB7007", "TAB7807"],
    "TCL": ["TS5000", "TS5010", "TS6010", "TS7010", "TS8115"],
    "Hisense": ["HS212", "HS219", "HS310", "HS512", "U5120G"],
    "Xiaomi": ["Redmi Soundbar 2.0", "Mi Soundbar", "Xiaomi Soundbar 3.1ch",
               "Redmi TV Soundbar", "Xiaomi Soundbar Pro"],
    "Toshiba": ["TY-ASW50", "TY-WSB600", "TY-WSB700", "TY-ASW70", "TY-WSB900"],
    "Sharp": ["HT-SB30", "HT-SB40", "HT-SB50", "HT-SB60", "HT-SB100"],
}
PROJECTOR_MODELS = {
    "Samsung": ["SP-LFF3BLA", "SP-LFF3CLA", "SP-LSP7T", "SP-LSP9T", "SP-LPU9"],
    "LG": ["CineBeam PF510Q", "CineBeam HU710P", "CineBeam HU810P",
           "CineBeam HU915QE", "CineBeam Q"],
    "Sony": ["VPL-HW45ES", "VPL-HW65ES", "VPL-VW290ES", "VPL-VW590ES", "VPL-XW5000ES"],
    "Panasonic": ["PT-VZ580", "PT-VMZ50", "PT-VMZ60", "PT-RZ570", "PT-RZ670"],
    "Philips": ["NeoPix Prime", "NeoPix Ultra 2", "NeoPix 320",
                "Screeneo S6", "Screeneo U4"],
    "TCL": ["C1", "C2", "C3", "P1", "P2"],
    "Hisense": ["C1", "C1S", "L5G", "L9G", "PX1-PRO"],
    "Xiaomi": ["Mi Smart Projector 2", "Mi Smart Projector 2 Pro",
               "Mi Smart Compact Projector", "Mi Laser Projector 150",
               "Redmi Projector Pro"],
    "Toshiba": ["TLP-X100", "TLP-X200", "TLP-WX300", "TLP-MT200", "TLP-LV500"],
    "Sharp": ["XV-Z30000", "XV-Z15000", "XG-PH80X", "XG-C465X", "PG-D3750W"],
}
FAN_SIZES = (900, 1200, 1400, 1500, 600)
FAN_PREFIX = {
    "Samsung": "SFN-", "LG": "LF-", "Sony": "SF-", "Panasonic": "PF-",
    "Philips": "PHF-", "TCL": "TF-", "Hisense": "HF-", "Xiaomi": "XMF-",
    "Toshiba": "TBF-", "Sharp": "SHF-",
}
DTH_MODELS = {
    "Samsung": ["DSB-B350", "DSB-B450", "DSB-B500", "DSB-S550", "DSB-H670"],
    "LG": ["DS-100", "DS-200", "DS-300", "DS-500", "DS-700"],
    "Sony": ["DTH-S200", "DTH-S300", "DTH-S500", "DTH-X700", "DTH-P900"],
    "Panasonic": ["TZ-DTH100", "TZ-DTH200", "TZ-DTH300", "TZ-DTH500", "TZ-DTH700"],
    "Philips": ["DCR-DTH100", "DCR-DTH200", "DCR-DTH300", "DCR-DTH500", "DCR-DTH800"],
    "TCL": ["DTH-T100", "DTH-T200", "DTH-T300", "DTH-T500", "DTH-T700"],
    "Hisense": ["DTH-H100", "DTH-H200", "DTH-H300", "DTH-H500", "DTH-H700"],
    "Xiaomi": ["Mi DTH Box", "Mi DTH Box S", "Mi DTH Box 2",
               "Mi DTH Box Pro", "Redmi DTH Box"],
    "Toshiba": ["DTH-TB100", "DTH-TB200", "DTH-TB300", "DTH-TB500", "DTH-TB700"],
    "Sharp": ["DTH-SH100", "DTH-SH200", "DTH-SH300", "DTH-SH500", "DTH-SH700"],
}


def models_for(manufacturer: str, device_type: str) -> list[str]:
    if device_type == "TV":
        prefix, series = TV_PATTERNS[manufacturer]
        return [f"{prefix}{size}{series}" for size in TV_SIZES]
    if device_type == "AC":
        prefix, series = AC_PATTERNS[manufacturer]
        return [f"{prefix}{code}{series}" for code in AC_CODES]
    if device_type == "AMPLIFIER":
        return list(AMPLIFIER_MODELS[manufacturer])
    if device_type == "PROJECTOR":
        return list(PROJECTOR_MODELS[manufacturer])
    if device_type == "FAN":
        return [f"{FAN_PREFIX[manufacturer]}{size}MM" for size in FAN_SIZES]
    if device_type == "DTH":
        return list(DTH_MODELS[manufacturer])
    raise ValueError(device_type)


MANUFACTURERS = list(TV_PATTERNS)
for _brand in MANUFACTURERS:
    for _dt in DEVICE_TYPES:
        assert len(models_for(_brand, _dt)) == MODELS_PER_TYPE, (_brand, _dt)

USERS = [
    {"label": "app", "sub": "81430daa-50f1-70a6-b50e-b479e4fa22a1",
     "device_id": "seed-device-app"},
    {"label": "reviewer", "sub": "61138d8a-5091-7017-3d1a-759158c8b020",
     "device_id": "seed-device-reviewer"},
    {"label": "sa", "sub": "d1e3bd8a-0031-70c2-83ce-bcb1d0382869",
     "device_id": "seed-device-sa"},
]
REVIEWER = {"principal": "61138d8a-5091-7017-3d1a-759158c8b020",
            "username": "ir-postman-reviewer@digilux.co.in"}

BUTTONS_BY_TYPE = {
    "TV": {
        "approved": ["TV_POWER", "TV_VOLUME_UP", "TV_VOLUME_DOWN"],
        "pending": ["TV_MUTE", "TV_SOURCE", "TV_CHANNEL_UP"],
    },
    "AC": {
        "approved": ["AC_TURN_OFF", "AC_TEMP_24C", "AC_MODE_COOL"],
        "pending": ["AC_FAN_SPEED_AUTO", "AC_SWING_ON", "AC_TEMP_22C"],
    },
    "AMPLIFIER": {
        "approved": ["AMPLIFIER_POWER_ON", "AMPLIFIER_VOLUME_UP",
                     "AMPLIFIER_VOLUME_DOWN"],
        "pending": ["AMPLIFIER_MUTE", "AMPLIFIER_MOVIE", "AMPLIFIER_MUSIC"],
    },
    "PROJECTOR": {
        "approved": ["PROJECTOR_POWER", "PROJECTOR_VOLUME_UP",
                     "PROJECTOR_VOLUME_DOWN"],
        "pending": ["PROJECTOR_HOME", "PROJECTOR_SOURCE", "PROJECTOR_MUTE"],
    },
    "FAN": {
        "approved": ["FAN_POWER", "FAN_SPEED_UP", "FAN_SPEED_DOWN"],
        "pending": ["FAN_SWING", "FAN_TIMER", "FAN_MODE"],
    },
    "DTH": {
        "approved": ["DTH_POWER", "DTH_VOLUME_UP", "DTH_VOLUME_DOWN"],
        "pending": ["DTH_MUTE", "DTH_CHANNEL_UP", "DTH_GUIDE"],
    },
}


def make_code(manufacturer: str, device_type: str, model: str, button: str) -> dict:
    digest = hashlib.sha256(
        f"{manufacturer}|{device_type}|{model}|{button}".encode()
    ).hexdigest()
    return {
        "format": "DECODED",
        "protocol": "NEC",
        "data": digest[:8].upper(),
        "bit_length": 32,
        "frequency_hz": 38000,
        "metadata": {"source": "seed-test-data", "model": model, "button": button},
    }


def check_account() -> None:
    import boto3
    account = boto3.client("sts", region_name=CONFIG["region"]).get_caller_identity()["Account"]
    if account != CONFIG["account"]:
        sys.exit(f"Refusing: credentials are for account {account}, expected dev {CONFIG['account']}.")


# ── seeding ───────────────────────────────────────────────────────────────────

def _require_button(dictionary, device_type: str, button: str) -> dict:
    entry = dictionary.lookup(button)
    if entry is None:
        raise SystemExit(f"button {button} not in dictionary")
    applies = entry.get("applicable_device_types") or []
    if device_type not in applies:
        raise SystemExit(
            f"button {button} does not apply to {device_type} (applies: {applies})"
        )
    return entry


def seed_manufacturer(manufacturer: str) -> dict:
    from ir_shared import dictionary

    counts = {"approved_created": 0, "approved_skipped": 0,
              "pending_created": 0, "pending_skipped": 0}
    for device_type in DEVICE_TYPES:
        type_buttons = BUTTONS_BY_TYPE[device_type]
        approved = [
            (button, user, _require_button(dictionary, device_type, button))
            for button, user in zip(type_buttons["approved"], USERS)
        ]
        pending = [
            (button, user, _require_button(dictionary, device_type, button))
            for button, user in zip(type_buttons["pending"], USERS)
        ]
        for model in models_for(manufacturer, device_type):
            for button, user, entry in approved:
                if repository.get_code(manufacturer, device_type, model, button):
                    counts["approved_skipped"] += 1
                    continue
                code = make_code(manufacturer, device_type, model, button)
                recorded = submissions.record(
                    user_id=user["sub"], manufacturer=manufacturer,
                    device_type=device_type, model_number=model,
                    button_id=button, button_code=code,
                    operation_id=int(entry["operation_id"]),
                    legacy_code=entry.get("legacy_code"),
                    device_id=user["device_id"], button_status="KNOWN",
                )
                if recorded.get("already_approved"):
                    counts["approved_skipped"] += 1
                    continue
                submissions.approve(
                    recorded["submission_id"], REVIEWER,
                    note="seed-test-data", replace_master=False,
                )
                counts["approved_created"] += 1

            for button, user, entry in pending:
                ck = repository.catalog_key(manufacturer, device_type, model)
                sk = repository.item_sk(button)
                sid = submissions.submission_id(ck, sk, user["sub"])
                if repository.get_code(manufacturer, device_type, model, button):
                    counts["pending_skipped"] += 1
                    continue
                try:
                    submissions.get(sid)
                    counts["pending_skipped"] += 1
                    continue
                except Exception:  # noqa: BLE001 - absent submission raises AppError
                    pass
                code = make_code(manufacturer, device_type, model, button)
                recorded = submissions.record(
                    user_id=user["sub"], manufacturer=manufacturer,
                    device_type=device_type, model_number=model,
                    button_id=button, button_code=code,
                    operation_id=int(entry["operation_id"]),
                    legacy_code=entry.get("legacy_code"),
                    device_id=user["device_id"], button_status="KNOWN",
                )
                if recorded.get("already_approved"):
                    counts["pending_skipped"] += 1
                else:
                    counts["pending_created"] += 1
    return counts


# ── removing the old placeholder dataset ─────────────────────────────────────

def _scan(table):
    start = None
    while True:
        kwargs = {"ExclusiveStartKey": start} if start else {}
        resp = table.scan(**kwargs)
        yield from resp.get("Items", [])
        start = resp.get("LastEvaluatedKey")
        if not start:
            return


def _delete(table, keys):
    with table.batch_writer() as batch:
        for key in keys:
            batch.delete_item(Key=key)


def remove_legacy(yes: bool) -> int:
    import boto3

    ddb = boto3.resource("dynamodb", region_name=CONFIG["region"])
    brands = LEGACY_MANUFACTURERS
    normalized = {repository.normalize(b) for b in brands}
    brand_marks = {f"M#{b}" for b in normalized}
    codes = ddb.Table(f"{PREFIX}-codes")
    subs = ddb.Table(f"{PREFIX}-submissions")
    reg = ddb.Table(f"{PREFIX}-manufacturers")
    conflicts = ddb.Table(f"{PREFIX}-conflicts")

    code_keys = []
    for item in _scan(codes):
        ck, sk = item["catalog_key"], item["sk"]
        if ck.startswith("~CATALOG~#"):
            if ck == "~CATALOG~#MANUFACTURERS":
                hit = sk in brand_marks
            elif ck.startswith("~CATALOG~#~TYPE~#"):
                hit = sk in brand_marks
            else:
                parts = ck.split("#")
                hit = len(parts) >= 2 and parts[1] in normalized
        else:
            hit = ck.split("#", 1)[0] in normalized
        if hit:
            code_keys.append({"catalog_key": ck, "sk": sk})

    sub_keys = []
    for item in _scan(subs):
        ck = item.get("catalog_key", "")
        brand = ck.split("#", 1)[0]
        mfr = repository.normalize(item.get("manufacturer", ""))
        if brand in normalized or mfr in normalized:
            sub_keys.append({"submission_id": item["submission_id"]})

    reg_keys = []
    brand_ids = set()
    for item in _scan(reg):
        sk = item.get("sk", "")
        if sk.startswith("M#") and sk[2:] in normalized:
            reg_keys.append({"pk": item["pk"], "sk": sk})
            if item.get("manufacturer_id") is not None:
                brand_ids.add(str(item["manufacturer_id"]))
        elif sk.startswith("I#") and sk[2:] in brand_ids:
            reg_keys.append({"pk": item["pk"], "sk": sk})
    # pick up reverse-id rows seen before their brand row in scan order
    existing_reg = {k["sk"] for k in reg_keys}
    for bid in brand_ids:
        if f"I#{bid}" not in existing_reg:
            reg_keys.append({"pk": "~REGISTRY~", "sk": f"I#{bid}"})

    conflict_keys = []
    for item in _scan(conflicts):
        ck = item.get("catalog_key", "")
        mfr = repository.normalize(item.get("manufacturer", ""))
        if ck.split("#", 1)[0] in normalized or mfr in normalized:
            conflict_keys.append({"conflict_id": item["conflict_id"]})

    print(f"legacy brands: {brands[0]} .. {brands[-1]}")
    print(f"  codes table rows to delete:        {len(code_keys)}")
    print(f"  submissions rows to delete:        {len(sub_keys)}")
    print(f"  manufacturer registry rows:        {len(reg_keys)}")
    print(f"  conflicts rows:                    {len(conflict_keys)}")
    if not yes:
        print("dry run only; re-run with --remove-legacy --yes to delete")
        return 0

    check_account()
    _delete(codes, code_keys)
    _delete(subs, sub_keys)
    _delete(reg, reg_keys)
    _delete(conflicts, conflict_keys)
    print(f"deleted: {len(code_keys)} codes, {len(sub_keys)} submissions, "
          f"{len(reg_keys)} registry, {len(conflict_keys)} conflicts")
    return 0


def validate_plan() -> None:
    """Check every chosen button exists in the final mapping for its type."""
    from ir_shared import button_dictionary

    for device_type in DEVICE_TYPES:
        for group in ("approved", "pending"):
            for button in BUTTONS_BY_TYPE[device_type][group]:
                meta = button_dictionary.BUTTON_META.get(button)
                if meta is None or meta.get("device_type") != device_type:
                    raise SystemExit(
                        f"seed button {button} is not in the final mapping for {device_type}"
                    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--yes", action="store_true", help="write to dev")
    ap.add_argument("--remove-legacy", action="store_true",
                    help="delete the old SeedBrand01..10 dataset")
    ap.add_argument("--workers", type=int, default=5,
                    help="manufacturers seeded in parallel (default 5)")
    args = ap.parse_args()

    if args.remove_legacy:
        return remove_legacy(args.yes)

    validate_plan()

    n_models = len(MANUFACTURERS) * len(DEVICE_TYPES) * MODELS_PER_TYPE
    print(f"manufacturers: {len(MANUFACTURERS)} ({', '.join(MANUFACTURERS)})")
    print(f"device types:  {len(DEVICE_TYPES)} ({', '.join(DEVICE_TYPES)})")
    print(f"models:        {n_models} ({MODELS_PER_TYPE} per manufacturer+device type)")
    print(f"users:         {', '.join(u['label'] + ' ' + u['sub'][:8] for u in USERS)}")
    approved_total = 0
    pending_total = 0
    for device_type in DEVICE_TYPES:
        approved = ", ".join(BUTTONS_BY_TYPE[device_type]["approved"])
        pending = ", ".join(BUTTONS_BY_TYPE[device_type]["pending"])
        per_type = len(MANUFACTURERS) * MODELS_PER_TYPE * len(USERS)
        approved_total += per_type
        pending_total += per_type
        print(f"  {device_type:<9} approved: {approved}")
        print(f"  {'':<9} pending:  {pending}")
    print(f"approved codes: {approved_total} -- one per user per model per type")
    print(f"pending queue:  {pending_total} -- one per user per model per type")
    if not args.yes:
        print("dry run only; re-run with --yes to write to dev")
        return 0

    check_account()
    started = time.time()
    totals = {"approved_created": 0, "approved_skipped": 0,
              "pending_created": 0, "pending_skipped": 0}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(seed_manufacturer, m): m for m in MANUFACTURERS}
        for done, future in enumerate(concurrent.futures.as_completed(futures), 1):
            manufacturer = futures[future]
            counts = future.result()
            for key, value in counts.items():
                totals[key] += value
            print(f"  [{done}/{len(MANUFACTURERS)}] {manufacturer}: {counts}", flush=True)

    print(f"done in {time.time() - started:.1f}s: {totals}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
