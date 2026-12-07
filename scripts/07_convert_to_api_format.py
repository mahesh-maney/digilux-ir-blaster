"""
Step 7: Convert the public IR databases into the IR repository's API format.

    python3 scripts/07_convert_to_api_format.py --init-mappings   # first run
    python3 scripts/07_convert_to_api_format.py                   # convert

Reads (local only, no network, no AWS):
  data/processed/irdb.csv          IRDB rows (protocol + device/subdevice/function)
  data/raw/flipper-irdb/**/*.ir    Flipper-IRDB files, parsed here directly so
                                   brand and model come from the right path
                                   segments (02_download_flipper.py mis-read the
                                   _Converted_ tree)
  scripts/mappings/device_types.csv   source device type -> one of our 7 categories
  scripts/mappings/button_names.csv   source button name -> our button_id

Writes:
  data/processed/api_codes.jsonl   one learn-shaped record per code (gitignored)
  docs/ir-data-conversion-report.md   what converted, what did not, and why

Every code is converted to RAW timings (see ir_encoders.py) and passed through
the IR API's own validator, button dictionary and name rules, so a record here
is exactly what POST /codes/learn would accept. Nothing is loaded anywhere.

The mapping tables are proposals: review them (blank = skip), then re-run.
"""
import argparse
import collections
import csv
import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "infra", "lambda"))

import ir_encoders as E  # noqa: E402
from ir_shared import button_dictionary as BD  # noqa: E402
from ir_shared import ir_code, validators  # noqa: E402
from ir_shared.errors import AppError  # noqa: E402

IRDB_CSV = os.path.join(ROOT, "data", "processed", "irdb.csv")
FLIPPER_DIR = os.path.join(ROOT, "data", "raw", "flipper-irdb")
MAP_DIR = os.path.join(HERE, "mappings")
DEVICE_MAP = os.path.join(MAP_DIR, "device_types.csv")
BUTTON_MAP = os.path.join(MAP_DIR, "button_names.csv")
OUT_JSONL = os.path.join(ROOT, "data", "processed", "api_codes.jsonl")
REPORT = os.path.join(ROOT, "docs", "ir-data-conversion-report.md")

CATEGORIES = ("TV", "AC", "STB", "FAN", "AUDIO", "PROJECTOR", "MEDIA")
BUTTON_MAP_MIN_ROWS = 10   # names rarer than this are not listed for review


# ── reading the sources ───────────────────────────────────────────────────────

def norm_name(text: str) -> str:
    """Button-name key: uppercase, separators collapsed, 'KEY_' prefix dropped."""
    k = re.sub(r"[\s_\-]+", "_", text.strip().upper()).strip("_")
    return k[4:] if k.startswith("KEY_") else k


def read_irdb():
    with open(IRDB_CSV, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            params = dict(p.split("=", 1) for p in r["raw_data"].split() if "=" in p)
            yield {
                "source": "IRDB", "brand": r["brand"].strip(),
                "device_type": r["device_type"].strip(), "model": r["model"].strip(),
                "name": r["command"], "kind": "protocol", "protocol": r["protocol"],
                "params": params, "file": f"irdb/{r['brand']}/{r['device_type']}/{r['model']}",
            }


def _flipper_blocks(path):
    with open(path, encoding="utf-8", errors="ignore") as f:
        for block in f.read().split("#"):
            sig = {}
            for line in block.strip().splitlines():
                if ":" in line:
                    k, _, v = line.partition(":")
                    sig[k.strip().lower()] = v.strip()
            if "name" in sig:
                yield sig


def read_flipper():
    for path in glob.glob(os.path.join(FLIPPER_DIR, "**", "*.ir"), recursive=True):
        rel = os.path.relpath(path, FLIPPER_DIR).replace("\\", "/").split("/")
        model = os.path.splitext(rel[-1])[0]
        if rel[0] == "_Converted_":
            # _Converted_/<Pronto|IR_Plus|CSV>/<letter>/<Brand>/... ; /Other/<Brand>/...
            kind = rel[1] if len(rel) > 1 else ""
            brand = rel[3] if kind in ("Pronto", "IR_Plus", "CSV") and len(rel) > 4 else (
                rel[2] if len(rel) > 3 else "")
            device_type = "_CONVERTED_CSV" if kind == "CSV" else "_CONVERTED_"
        elif len(rel) >= 3:
            device_type, brand = rel[0], rel[1]
        else:
            continue
        for sig in _flipper_blocks(path):
            row = {"source": "Flipper", "brand": brand, "device_type": device_type,
                   "model": model, "name": sig["name"], "file": "/".join(rel)}
            if sig.get("type", "raw") == "parsed":
                row.update(kind="protocol", protocol=sig.get("protocol", ""),
                           params={"address": sig.get("address", ""),
                                   "command": sig.get("command", "")})
            else:
                row.update(kind="raw", protocol="RAW",
                           frequency=sig.get("frequency", "38000"), data=sig.get("data", ""))
            yield row


def all_rows():
    yield from read_irdb()
    yield from read_flipper()


# ── mapping tables ────────────────────────────────────────────────────────────

PROPOSED_CATEGORY = {
    "TV": "TV", "TVS": "TV", "MONITOR": "TV", "MONITORS": "TV", "PLASMA": "TV",
    "TOUCHSCREEN_DISPLAYS": "TV", "UNIVERSAL_TV_REMOTES": "TV", "LCD": "TV", "TELEVISION": "TV",
    "AC": "AC", "ACS": "AC", "AIR_CONDITIONER": "AC", "AIR_CONDITIONERS": "AC",
    "STB": "STB", "CABLE_BOXES": "STB", "CABLE_BOX": "STB", "CABLE": "STB", "DSS": "STB",
    "SATELLITE": "STB", "DVB_T": "STB", "TV_TUNER": "STB", "DVR": "STB", "PVR": "STB",
    "FAN": "FAN", "FANS": "FAN", "CEILING_FAN": "FAN",
    "PROJECTOR": "PROJECTOR", "PROJECTORS": "PROJECTOR",
    "AUDIO": "AUDIO", "AV_RECEIVER": "AUDIO", "AUDIO_AND_VIDEO_RECEIVERS": "AUDIO",
    "SOUNDBARS": "AUDIO", "SOUNDBAR": "AUDIO", "SPEAKERS": "AUDIO", "SURROUND_PROCESSOR": "AUDIO",
    "TUNER": "AUDIO", "CD_PLAYERS": "AUDIO", "CD": "AUDIO", "AMPLIFIER": "AUDIO",
    "RECEIVER": "AUDIO", "CASSETTE_TAPE": "AUDIO", "MINIDISC": "AUDIO", "2_CHANNEL_PREAMP": "AUDIO",
    "DVD": "MEDIA", "DVD_PLAYERS": "MEDIA", "BLU_RAY": "MEDIA", "VCR": "MEDIA",
    "MULTIMEDIA": "MEDIA", "LASERDISC": "MEDIA", "LASER_DISC": "MEDIA",
    "STREAMING_DEVICES": "MEDIA", "MEDIA_PLAYER": "MEDIA",
}

PROPOSED_BUTTON = {
    "POWER": "POWER_TOGGLE", "PWR": "POWER_TOGGLE", "ON_OFF": "POWER_TOGGLE",
    "ON/OFF": "POWER_TOGGLE", "STANDBY": "POWER_TOGGLE", "POWER_TOGGLE": "POWER_TOGGLE",
    "ON": "POWER_ON", "POWER_ON": "POWER_ON", "OFF": "POWER_OFF", "POWER_OFF": "POWER_OFF",
    "VOL_UP": "VOLUME_UP", "VOL+": "VOLUME_UP", "VOLUME+": "VOLUME_UP", "VOLUMEUP": "VOLUME_UP",
    "VOL_PLUS": "VOLUME_UP", "VOLUME_UP": "VOLUME_UP",
    "VOL_DN": "VOLUME_DOWN", "VOL_DOWN": "VOLUME_DOWN", "VOL-": "VOLUME_DOWN",
    "VOLUME-": "VOLUME_DOWN", "VOLUMEDOWN": "VOLUME_DOWN", "VOL_MINUS": "VOLUME_DOWN",
    "VOLUME_DOWN": "VOLUME_DOWN", "MUTE": "MUTE_TOGGLE",
    "CH_UP": "CHANNEL_UP", "CH+": "CHANNEL_UP", "CHANNEL+": "CHANNEL_UP", "CHANNELUP": "CHANNEL_UP",
    "CH_NEXT": "CHANNEL_UP", "CHANNEL_UP": "CHANNEL_UP",
    "CH_DN": "CHANNEL_DOWN", "CH_DOWN": "CHANNEL_DOWN", "CH-": "CHANNEL_DOWN",
    "CHANNEL-": "CHANNEL_DOWN", "CHANNELDOWN": "CHANNEL_DOWN", "CH_PREV": "CHANNEL_DOWN",
    "CHANNEL_DOWN": "CHANNEL_DOWN",
    "UP": "NAV_UP", "DOWN": "NAV_DOWN", "LEFT": "NAV_LEFT", "RIGHT": "NAV_RIGHT",
    "CURSOR_UP": "NAV_UP", "CURSOR_DOWN": "NAV_DOWN", "CURSOR_LEFT": "NAV_LEFT",
    "CURSOR_RIGHT": "NAV_RIGHT", "ENTER": "OK", "SELECT": "OK", "RETURN": "BACK",
    "INPUT": "INPUT_SOURCE", "SOURCE": "INPUT_SOURCE", "AV": "INPUT_SOURCE",
    "PREV": "PREVIOUS", "FF": "FAST_FORWARD", "FWD": "FAST_FORWARD", "REW": "REWIND",
    "DISPLAY": "INFO", "REC": "RECORD", "OPEN/CLOSE": "EJECT", "OPEN_CLOSE": "EJECT",
    "TEMP+": "TEMP_UP", "TEMP-": "TEMP_DOWN", "SWING": "SWING_TOGGLE", "COOL": "MODE_COOL",
    "HEAT": "MODE_HEAT", "DRY": "MODE_DRY", "SPEED+": "SPEED_UP", "SPEED-": "SPEED_DOWN",
    "OSCILLATE": "OSCILLATION_TOGGLE", "ROTATE": "OSCILLATION_TOGGLE", "ASPECT": "ASPECT_RATIO",
    "HDMI1": "HDMI_1", "HDMI2": "HDMI_2", "HDMI3": "HDMI_3", "HDMI4": "HDMI_4",
    "PLAY/PAUSE": "PLAY", "PLAY_PAUSE": "PLAY", "PLAYPAUSE": "PLAY", "ESC": "EXIT",
}
for _n in range(10):
    PROPOSED_BUTTON[str(_n)] = PROPOSED_BUTTON[f"DIGIT_{_n}"] = f"NUM_{_n}"


def propose_button(key: str) -> str:
    if key in BD.BUTTONS:
        return key
    return PROPOSED_BUTTON.get(key) or PROPOSED_BUTTON.get(key.replace("_", ""), "")


def init_mappings():
    dev = collections.Counter()
    names = collections.Counter()
    for r in all_rows():
        dev[(r["source"], r["device_type"])] += 1
        names[norm_name(r["name"])] += 1
    os.makedirs(MAP_DIR, exist_ok=True)
    with open(DEVICE_MAP, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["source", "source_device_type", "rows", "category"])
        for (src, dt), n in sorted(dev.items(), key=lambda kv: -kv[1]):
            key = re.sub(r"[\s\-]+", "_", dt.strip().upper())
            w.writerow([src, dt, n, PROPOSED_CATEGORY.get(key, "")])
    with open(BUTTON_MAP, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["source_name", "rows", "button_id"])
        for key, n in names.most_common():
            if n < BUTTON_MAP_MIN_ROWS:
                break
            w.writerow([key, n, propose_button(key)])
    print(f"wrote {DEVICE_MAP} ({len(dev)} device types) and {BUTTON_MAP}")


def load_mappings():
    with open(DEVICE_MAP, newline="") as f:
        dev = {(r["source"], r["source_device_type"]): r["category"].strip().upper()
               for r in csv.DictReader(f)}
    with open(BUTTON_MAP, newline="") as f:
        btn = {r["source_name"]: r["button_id"].strip().upper() for r in csv.DictReader(f)}
    for (src, dt), cat in dev.items():
        if cat and cat not in CATEGORIES:
            sys.exit(f"device_types.csv: {src}/{dt} has unknown category {cat!r}")
    for name, bid in btn.items():
        if bid and bid not in BD.BUTTONS:
            sys.exit(f"button_names.csv: {name} maps to unknown button_id {bid!r}")
    return dev, btn


# ── conversion ────────────────────────────────────────────────────────────────

def _int(text, default=-1):
    try:
        return int(text)
    except (TypeError, ValueError):
        return default


def to_button_code(r):
    """Return (button_code, protocol_label) or raise E.Unsupported / ValueError."""
    if r["kind"] == "raw":
        data = [int(x) for x in r["data"].split()]
        freq = int(float(r["frequency"] or 38000))
        return ({"format": "RAW", "frequency_hz": freq, "timing_unit": "us",
                 "starts_with": "MARK", "data": data}, "RAW")
    if r["source"] == "IRDB":
        p = r["params"]
        enc = E.encode_irdb(r["protocol"], _int(p.get("device")), _int(p.get("subdevice")),
                            _int(p.get("function")))
    else:
        enc = E.encode_flipper(r["protocol"], r["params"]["address"], r["params"]["command"])
    return ({"format": "RAW", "frequency_hz": enc.frequency_hz, "timing_unit": "us",
             "starts_with": "MARK", "data": enc.durations}, r["protocol"])


def convert():
    dev_map, btn_map = load_mappings()
    applies = {c: {b["button_id"] for b in BD.for_category(c)} for c in CATEGORIES}

    funnel = collections.Counter()
    by_source = collections.Counter()
    skipped_dt = collections.Counter()
    skipped_btn = collections.Counter()
    unsupported = collections.Counter()
    encoded_by = collections.Counter()
    invalid = collections.Counter()
    seen = {}
    conflicts = 0
    kept = []

    for r in all_rows():
        funnel["source rows"] += 1
        by_source[r["source"]] += 1
        if r["device_type"] == "_CONVERTED_CSV":
            funnel["x Flipper copy of IRDB (_Converted_/CSV)"] += 1
            continue
        if r["device_type"] == "_CONVERTED_":
            funnel["x no device type (Flipper _Converted_ Pronto/IR_Plus)"] += 1
            continue
        cat = dev_map.get((r["source"], r["device_type"]), "")
        if not cat:
            funnel["x device type not mapped to our 7 categories"] += 1
            skipped_dt[f"{r['source']}: {r['device_type']}"] += 1
            continue
        key = norm_name(r["name"])
        bid = btn_map.get(key, "")
        if not bid:
            funnel["x button name not mapped to our dictionary"] += 1
            skipped_btn[key] += 1
            continue
        if bid not in applies[cat]:
            funnel["x button not valid for that device type"] += 1
            continue
        if not (validators._IDENT.match(r["brand"] or "") and validators._MODEL.match(r["model"] or "")):
            funnel["x brand or model name not accepted by the API"] += 1
            continue
        try:
            code, proto = to_button_code(r)
        except E.Unsupported:
            funnel["x protocol without an encoder"] += 1
            unsupported[f"{r['source']}: {r['protocol']}"] += 1
            continue
        except (ValueError, KeyError, IndexError):
            funnel["x malformed source code"] += 1
            continue
        try:
            canonical = ir_code.validate(code)
        except AppError as exc:
            funnel["x rejected by the API validator"] += 1
            invalid[exc.message[:60]] += 1
            continue
        ident = (r["brand"].upper(), cat, r["model"].upper(), bid)
        sig = json.dumps(canonical, sort_keys=True)
        if ident in seen:
            if seen[ident] == sig:
                funnel["- duplicate of a code already kept"] += 1
            else:
                funnel["- second code for the same button (kept the first)"] += 1
                conflicts += 1
            continue
        seen[ident] = sig
        encoded_by[proto.upper() if proto == proto.lower() else proto] += 1
        funnel["ok converted"] += 1
        kept.append({"manufacturer": r["brand"], "device_type": cat, "model_number": r["model"],
                     "button_id": bid, "button_code": code,
                     "source": {"db": r["source"], "protocol": proto, "name": r["name"],
                                "device_type": r["device_type"], "file": r["file"]}})

    os.makedirs(os.path.dirname(OUT_JSONL), exist_ok=True)
    with open(OUT_JSONL, "w") as f:
        for rec in kept:
            f.write(json.dumps(rec) + "\n")
    write_report(funnel, by_source, kept, skipped_dt, skipped_btn, unsupported, encoded_by,
                 invalid, conflicts)
    print(f"converted {funnel['ok converted']} of {funnel['source rows']} rows -> {OUT_JSONL}")
    print(f"report -> {REPORT}")


def write_report(funnel, by_source, kept, skipped_dt, skipped_btn, unsupported, encoded_by,
                 invalid, conflicts):
    models = collections.defaultdict(set)
    per_cat_codes = collections.Counter()
    for rec in kept:
        models[(rec["manufacturer"], rec["device_type"], rec["model_number"])].add(rec["button_id"])
        per_cat_codes[rec["device_type"]] += 1
    per_cat_models = collections.Counter(k[1] for k in models)
    brands = collections.defaultdict(set)
    for (b, c, _m) in models:
        brands[c].add(b.upper())
    basic = sum(1 for s in models.values()
                if {"VOLUME_UP", "VOLUME_DOWN"} <= s and s & {"POWER_TOGGLE", "POWER_ON"})
    total = funnel["source rows"]

    L = ["# IR data conversion report", "",
         "Generated by `scripts/07_convert_to_api_format.py`. Converts the public IR databases "
         "in `data/` into the IR API's learn format. Every converted code is RAW timings and "
         "has passed the API's own validator, button dictionary and name rules. Nothing has "
         "been loaded into AWS.", "",
         f"**Result: {funnel['ok converted']:,} codes for {len(models):,} models "
         f"({funnel['ok converted'] / total:.1%} of {total:,} source rows).** "
         f"{basic:,} models have power, volume up and volume down.", "",
         "## Where the rows went", "", "| Outcome | Rows |", "|---|---:|"]
    for k, v in sorted(funnel.items(), key=lambda kv: -kv[1]):
        if k != "source rows":
            label = "**Converted**" if k.startswith("ok") else re.sub(r"^(x|-) ", "", k)
            L.append(f"| {label[0].upper() + label[1:]} | {v:,} |")
    L.append(f"| **Source rows** ({', '.join(f'{s} {n:,}' for s, n in by_source.items())}) | {total:,} |")
    L += ["", "## Converted, by category", "", "| Category | Models | Brands | Codes |", "|---|---:|---:|---:|"]
    for c in CATEGORIES:
        L.append(f"| {c} | {per_cat_models[c]:,} | {len(brands[c]):,} | {per_cat_codes[c]:,} |")
    L += ["", "## Converted, by source protocol", "",
          "Captured RAW timings are copied; protocol codes are generated by `scripts/ir_encoders.py` "
          "(tested against IRremoteESP8266's reference vectors).", "",
          "| Protocol | Codes |", "|---|---:|"]
    L += [f"| {p} | {n:,} |" for p, n in encoded_by.most_common()]
    L += ["", "## Largest gains still available", "",
          "### Device types not mapped (edit `scripts/mappings/device_types.csv`)", "",
          "| Source device type | Rows |", "|---|---:|"]
    L += [f"| {k} | {n:,} |" for k, n in skipped_dt.most_common(20)]
    L += ["", "### Button names not mapped (edit `scripts/mappings/button_names.csv`)", "",
          "| Name | Rows |", "|---|---:|"]
    L += [f"| `{k}` | {n:,} |" for k, n in skipped_btn.most_common(25)]
    L += ["", "### Protocols without an encoder", "", "| Protocol | Rows |", "|---|---:|"]
    L += [f"| {k} | {n:,} |" for k, n in unsupported.most_common(15)]
    if invalid:
        L += ["", "### Rejected by the API validator", "", "| Reason | Rows |", "|---|---:|"]
        L += [f"| {k} | {n:,} |" for k, n in invalid.most_common(10)]
    L += ["", "## Before loading any of this", "",
          "- **Not verified on appliances.** In the repository the first code stored for a button "
          "becomes the master, and a later learned code that differs is a 409 conflict. Seeded codes "
          "need a marker and a rule that a verified learned code may replace them.",
          "- **Model names are uneven.** IRDB models are device numbers (`238,135`), not retail "
          "model numbers. Flipper models are file names, which often contain the retail number "
          "(`Samsung_UE32F4000AW`) or the remote's part number (`Samsung_AA59-00443A`). Users "
          "will mostly find these by brand.",
          "- **Flipper files without a device type** (Pronto and IR_Plus conversions, the largest "
          "skipped group) could be classified from their button sets (a remote with channel and "
          "input buttons is a TV or STB), but only with review.",
          f"- **Second codes for the same button:** {conflicts:,} source rows gave a different code "
          "for a button already converted for that model; the first was kept.",
          "- **Air conditioners:** per-button codes only replay the state captured "
          "(see `IR_Blaster_Architecture.md` section 6.2).",
          "- **IRDB licence:** before shipping IRDB-derived codes, open an issue on "
          "github.com/probonopd/irdb describing the product, include its attribution notice, and "
          "provide up to three units on request. Flipper-IRDB is CC0.", ""]
    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    with open(REPORT, "w") as f:
        f.write("\n".join(L))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--init-mappings", action="store_true",
                    help="write proposed mapping tables for review")
    args = ap.parse_args()
    if args.init_mappings:
        init_mappings()
    else:
        convert()
