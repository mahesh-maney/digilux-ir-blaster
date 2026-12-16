"""Load a sample of the converted public IR codes into dev, and remove it again.

    ./.venv/bin/python tools/seed_public_codes.py plan            # local only
    ./.venv/bin/python tools/seed_public_codes.py load --yes      # writes to dev
    ./.venv/bin/python tools/seed_public_codes.py status          # read-only
    ./.venv/bin/python tools/seed_public_codes.py remove --yes    # writes to dev

Source: ../data/processed/api_codes.jsonl (scripts/07_convert_to_api_format.py).

Selection (plan):
  - the top 15 manufacturers by number of models;
  - every device type each one has (at most 7);
  - the top 5 models per manufacturer + device type, ranked by: has power and
    volume up/down, then most distinct buttons, then most codes.

Load writes through the IR API's own storage code (repository.upsert_code), so
every seeded code gets the same validation, canonical form, code_hash and
catalog entries as a learned code. Differences from a real learn:
  - attributed to the identity SEED-PUBLIC-IRDB, not a controller;
  - a button that already has a code in dev is skipped, never overwritten,
    so the load can't raise a conflict or a RED alert email;
  - no idempotency or audit rows (the manifest is the record).

Every inserted key is appended to .local/seed/manifest.jsonl as it is written,
so an interrupted load can be resumed (re-run load) or removed.

Remove deletes a seeded code only if it is unchanged since seeding: still
first and last learned by SEED-PUBLIC-IRDB, submission_count 1, same
code_hash. A code a real controller has since learned (same code) is kept.
Catalog entries are then removed only where no codes remain under them, so
real learned data stays visible.
"""
import argparse
import collections
import json
import os
import sys
import time

INFRA = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(INFRA)
SOURCE = os.path.join(ROOT, "data", "processed", "api_codes.jsonl")
OUT_DIR = os.path.join(INFRA, ".local", "seed")
PLAN = os.path.join(OUT_DIR, "plan.jsonl")
MANIFEST = os.path.join(OUT_DIR, "manifest.jsonl")
REMOVED = os.path.join(OUT_DIR, "removed.jsonl")

CONFIG = json.load(open(os.path.join(INFRA, "config", "dev.json")))
PREFIX = CONFIG["namePrefix"]
os.environ.setdefault("AWS_REGION", CONFIG["region"])
os.environ.setdefault("AWS_DEFAULT_REGION", CONFIG["region"])
os.environ.update(
    CODES_TABLE=f"{PREFIX}-codes", BUTTONS_TABLE=f"{PREFIX}-buttons",
    CONFLICTS_TABLE=f"{PREFIX}-conflicts",
    MANUFACTURERS_TABLE=f"{PREFIX}-manufacturers", LOG_LEVEL="ERROR",
    DICTIONARY_VERSION=str(CONFIG.get("dictionaryVersion", 1)),
)
sys.path.insert(0, os.path.join(INFRA, "lambda"))

from ir_shared import button_dictionary as BD  # noqa: E402
from ir_shared import ir_code, repository, validators  # noqa: E402

SEED_ID = "SEED-PUBLIC-IRDB"
TOP_MANUFACTURERS = 15
MODELS_PER_TYPE = 5


# ── plan (local) ──────────────────────────────────────────────────────────────

def _rank_key(buttons, n_codes, name):
    basic = {"VOLUME_UP", "VOLUME_DOWN"} <= buttons and bool(
        buttons & {"POWER_TOGGLE", "POWER_ON"})
    return (not basic, -len(buttons), -n_codes, name)


def plan(_args):
    if not os.path.exists(SOURCE):
        sys.exit(f"{SOURCE} not found. Run scripts/07_convert_to_api_format.py first.")
    recs = [json.loads(line) for line in open(SOURCE)]

    spelling = collections.defaultdict(collections.Counter)
    by_model = collections.defaultdict(list)
    for r in recs:
        brand = repository.normalize(r["manufacturer"])
        spelling[brand][r["manufacturer"]] += 1
        by_model[(brand, r["device_type"], r["model_number"])].append(r)

    models_per_brand = collections.Counter(b for b, _, _ in by_model)
    codes_per_brand = collections.Counter(repository.normalize(r["manufacturer"]) for r in recs)
    brands = sorted(models_per_brand,
                    key=lambda b: (-models_per_brand[b], -codes_per_brand[b], b))[:TOP_MANUFACTURERS]

    chosen = []
    for brand in brands:
        display = spelling[brand].most_common(1)[0][0]
        types = sorted({d for b, d, _ in by_model if b == brand},
                       key=lambda d: -sum(1 for b, dd, _ in by_model if b == brand and dd == d))
        for dt in types:
            models = [(m, rs) for (b, d, m), rs in by_model.items() if b == brand and d == dt]
            models.sort(key=lambda mr: _rank_key({r["button_id"] for r in mr[1]}, len(mr[1]), mr[0]))
            for model, rs in models[:MODELS_PER_TYPE]:
                for r in rs:
                    chosen.append({**r, "manufacturer": display})

    # Re-check every record with the API's own rules before anything is sent.
    applies = {}
    for r in chosen:
        validators.validate_learn({k: r[k] for k in
                                   ("manufacturer", "device_type", "model_number", "button_id",
                                    "button_code")})
        dt = r["device_type"]
        applies.setdefault(dt, {b["button_id"]: b["operation_id"] for b in BD.for_category(dt)})
        if r["button_id"] not in applies[dt]:
            sys.exit(f"button {r['button_id']} not valid for {dt}: {r}")
        r["operation_id"] = applies[dt][r["button_id"]]
        ir_code.validate(r["button_code"])

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(PLAN, "w") as f:
        for r in chosen:
            f.write(json.dumps(r) + "\n")

    summary = collections.defaultdict(lambda: collections.defaultdict(lambda: [set(), 0]))
    for r in chosen:
        s = summary[r["manufacturer"]][r["device_type"]]
        s[0].add(r["model_number"])
        s[1] += 1
    print(f"{'Manufacturer':14} {'Device types (models / codes)'}")
    for brand in brands:
        display = spelling[brand].most_common(1)[0][0]
        row = summary[display]
        print(f"{display:14} " + ", ".join(f"{d} {len(v[0])}/{v[1]}" for d, v in row.items()))
    n_models = len({(r["manufacturer"], r["device_type"], r["model_number"]) for r in chosen})
    sources = collections.Counter(r["source"]["db"] for r in chosen)
    print(f"\n{len(chosen)} codes, {n_models} models, {len(brands)} manufacturers "
          f"({', '.join(f'{k} {v}' for k, v in sources.items())})")
    print(f"plan written to {PLAN} (nothing sent to AWS)")


# ── AWS helpers ───────────────────────────────────────────────────────────────

def _check_account():
    import boto3

    account = boto3.client("sts").get_caller_identity()["Account"]
    if account != CONFIG["account"]:
        sys.exit(f"Refusing: credentials are for account {account}, expected dev "
                 f"{CONFIG['account']}.")
    return account


def _manifest():
    if not os.path.exists(MANIFEST):
        return []
    return [json.loads(line) for line in open(MANIFEST)]


def _confirm(args, what):
    if not args.yes:
        sys.exit(f"This {what} writes to the dev account {CONFIG['account']}. "
                 f"Re-run with --yes to proceed.")


# ── load ──────────────────────────────────────────────────────────────────────

def load(args):
    _confirm(args, "load")
    if not os.path.exists(PLAN):
        sys.exit("No plan. Run: tools/seed_public_codes.py plan")
    _check_account()
    from ir_shared import dictionary

    rows = [json.loads(line) for line in open(PLAN)]
    if args.limit:
        rows = rows[:args.limit]
    done = {(m["catalog_key"], m["sk"]) for m in _manifest()}
    table = repository.codes_table()
    counts = collections.Counter()
    started = time.time()

    with open(MANIFEST, "a") as manifest:
        for i, r in enumerate(rows, 1):
            ck = repository.catalog_key(r["manufacturer"], r["device_type"], r["model_number"])
            sk = repository.item_sk(r["button_id"])
            if (ck, sk) in done:
                counts["already seeded"] += 1
                continue
            existing = table.get_item(Key={"catalog_key": ck, "sk": sk},
                                      ConsistentRead=True).get("Item")
            if existing is not None:
                counts["skipped: button already has a code in dev"] += 1
                continue
            op_id = dictionary.resolve(r["button_id"], r["device_type"])["operation_id"]
            if int(op_id) != int(r["operation_id"]):
                sys.exit(f"operation_id mismatch for {r['button_id']}: dev {op_id}, "
                         f"local {r['operation_id']}. Stopping.")
            canonical = ir_code.validate(r["button_code"])
            result = repository.upsert_code(
                controller_id=SEED_ID,
                request_id=f"seed-{repository.code_hash(canonical)[:16]}",
                manufacturer=r["manufacturer"], device_type=r["device_type"],
                model_number=r["model_number"], button_id=r["button_id"],
                button_code=canonical, operation_id=int(op_id), idem=None)
            counts[result["action"].lower()] += 1
            if result["action"] == "INSERTED":
                manifest.write(json.dumps({
                    "catalog_key": ck, "sk": sk, "code_hash": repository.code_hash(canonical),
                    "manufacturer": r["manufacturer"], "device_type": r["device_type"],
                    "model_number": r["model_number"], "button_id": r["button_id"]}) + "\n")
                manifest.flush()
            elif result["action"] == "CONFLICT":
                print(f"  CONFLICT (someone wrote this button meanwhile): {ck} {sk}")
            if i % 250 == 0:
                print(f"  {i}/{len(rows)} … {dict(counts)}")

    print(f"done in {time.time() - started:.0f}s: {dict(counts)}")
    print(f"manifest: {MANIFEST} ({len(_manifest())} seeded codes in total)")


# ── status ────────────────────────────────────────────────────────────────────

def status(_args):
    entries = _manifest()
    if not entries:
        print("Nothing seeded (no manifest).")
        return
    _check_account()
    table = repository.codes_table()
    counts = collections.Counter()
    for e in entries:
        item = table.get_item(Key={"catalog_key": e["catalog_key"], "sk": e["sk"]}).get("Item")
        if item is None:
            counts["gone"] += 1
        elif _untouched(item, e):
            counts["seeded, unchanged"] += 1
        else:
            counts["learned since (would be kept)"] += 1
    models = {(e["manufacturer"], e["device_type"], e["model_number"]) for e in entries}
    print(f"{len(entries)} seeded codes across {len(models)} models: {dict(counts)}")


def _untouched(item, entry):
    return (item.get("first_learned_by") == SEED_ID and item.get("last_learned_by") == SEED_ID
            and int(item.get("submission_count", 0)) == 1
            and item.get("code_hash") == entry["code_hash"])


# ── remove ────────────────────────────────────────────────────────────────────

def _has_any(table, pk, prefix):
    from boto3.dynamodb.conditions import Key

    return bool(table.query(
        KeyConditionExpression=Key("catalog_key").eq(pk) & Key("sk").begins_with(prefix),
        Limit=1, ConsistentRead=True).get("Items"))


def remove(args):
    _confirm(args, "removal")
    entries = _manifest()
    if not entries:
        sys.exit("Nothing to remove (no manifest).")
    _check_account()
    from botocore.exceptions import ClientError

    table = repository.codes_table()
    counts = collections.Counter()
    removed = []
    for e in entries:
        try:
            table.delete_item(
                Key={"catalog_key": e["catalog_key"], "sk": e["sk"]},
                ConditionExpression=("first_learned_by = :s AND last_learned_by = :s "
                                     "AND submission_count = :one AND code_hash = :h"),
                ExpressionAttributeValues={":s": SEED_ID, ":one": 1, ":h": e["code_hash"]})
            counts["deleted"] += 1
            removed.append(e)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            gone = table.get_item(Key={"catalog_key": e["catalog_key"], "sk": e["sk"]}).get("Item") is None
            counts["already gone" if gone else "kept: learned since seeding"] += 1
            if gone:
                removed.append(e)

    # Catalog entries: remove only where nothing remains underneath.
    markers = collections.Counter()
    models = {(e["manufacturer"], e["device_type"], e["model_number"]) for e in entries}
    for m, d, model in sorted(models):
        keys = [k for k, _ in repository._catalog_markers(m, d, model)]
        all_k, type_k, model_list_k, by_type_k = keys
        ck = repository.catalog_key(m, d, model)
        if not _has_any(table, ck, "BUTTON#"):
            table.delete_item(Key=model_list_k)
            markers["model entries removed"] += 1
        if not _has_any(table, model_list_k["catalog_key"], "M#"):
            table.delete_item(Key=type_k)
            table.delete_item(Key=by_type_k)
            markers["device-type entries removed"] += 1
        if not _has_any(table, type_k["catalog_key"], "D#"):
            table.delete_item(Key=all_k)
            markers["manufacturer entries removed"] += 1

    with open(REMOVED, "a") as f:
        for e in removed:
            f.write(json.dumps({**e, "removed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                  time.gmtime())}) + "\n")
    kept = [e for e in entries if e not in removed]
    with open(MANIFEST, "w") as f:
        for e in kept:
            f.write(json.dumps(e) + "\n")
    print(f"codes: {dict(counts)}")
    print(f"catalog entries removed: {dict(markers)}")
    print(f"{len(kept)} entries remain in the manifest (codes learned since seeding)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan").set_defaults(fn=plan)
    p = sub.add_parser("load")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--limit", type=int, help="load only the first N planned codes")
    p.set_defaults(fn=load)
    sub.add_parser("status").set_defaults(fn=status)
    p = sub.add_parser("remove")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(fn=remove)
    args = ap.parse_args()
    args.fn(args)
