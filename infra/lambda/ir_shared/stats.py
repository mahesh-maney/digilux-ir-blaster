"""Dashboard aggregates for the review page.

Read-only derived views over the existing tables:

  overview       pending-queue health, decided totals/rates and trends over a
                 7/30/90-day window, learns by device type, rejection reasons,
                 reviewer activity and learner quality signals.
  pending        lazy drill-down slices: manufacturer -> device type -> model
                 for the current PENDING queue (what the reviewer can act on).

Phase 1 computes from the current tables with a short in-process cache; the
response shape is stable when a materialised aggregates table replaces the
scans later. Learner/reviewer rates are computed from master rows and rejected
submissions (approved rows are deleted by design); historical accuracy
improves as enriched audit events accumulate (submitted_by/queued_at).
"""
import os
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Attr, Key

from . import device_types, directory, errors, repository, submissions

REGION = os.environ.get("AWS_REGION", "ap-south-1")
_ddb = boto3.resource("dynamodb", region_name=REGION)

LEARNER_MIN_SAMPLE = int(os.environ.get("LEARNER_MIN_SAMPLE", "10"))
RANGES = {"7d": 7, "30d": 30, "90d": 90}
DEFAULT_RANGE = "30d"
_cache: dict[tuple, tuple[float, object]] = {}


def reset_cache() -> None:
    _cache.clear()


def _ttl() -> int:
    try:
        return max(0, int(os.environ.get("STATS_CACHE_SECONDS", "30")))
    except ValueError:
        return 30


def _cached(key, builder):
    ttl = _ttl()
    now = time.time()
    hit = _cache.get(key)
    if hit is not None and ttl and now - hit[0] < ttl:
        return hit[1]
    value = builder()
    if ttl:
        _cache[key] = (now, value)
    return value


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _audit_table():
    name = os.environ.get("AUDIT_TABLE", "")
    return _ddb.Table(name) if name else None


def _scan(table, **kwargs):
    start = None
    items = []
    while True:
        call = dict(kwargs)
        if start:
            call["ExclusiveStartKey"] = start
        resp = table.scan(**call)
        items.extend(resp.get("Items", []))
        start = resp.get("LastEvaluatedKey")
        if not start:
            return items


def _query_status(status: str):
    items = []
    token = None
    while True:
        page, token = submissions.list_by_status(status, 100, token)
        items.extend(page)
        if not token:
            return items


def _masters():
    table = repository.codes_table()
    items = _scan(table, FilterExpression=Attr("sk").begins_with("BUTTON#"))
    return items


def _business_audit():
    table = _audit_table()
    if table is None:
        return []
    return _scan(table, FilterExpression=Attr("record_type").eq("BUSINESS"))


def _parse_dt(value):
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _range_days(value):
    raw = (value or DEFAULT_RANGE).strip().lower()
    if raw not in RANGES:
        raise errors.AppError("INVALID_REQUEST", "range must be one of 7d, 30d or 90d",
                              details={"field": "range", "allowed": sorted(RANGES)})
    return raw, RANGES[raw]


def _device_type_of(item: dict) -> str:
    details = item.get("details") or {}
    value = details.get("device_type")
    if value:
        return device_types.canonical(str(value))
    target = str(item.get("target") or "")
    parts = target.split("/")
    if len(parts) >= 2 and parts[1]:
        return device_types.canonical(parts[1])
    return "UNKNOWN"


def _rate(numerator, denominator):
    if not denominator:
        return None
    return round(numerator / denominator, 4)


def _pending_duplicate_stats(pending):
    groups = Counter()
    for item in pending:
        key = (repository.normalize(item.get("manufacturer", "")),
               device_types.canonical(item.get("device_type", "")),
               item.get("button_id", ""), item.get("code_hash", ""))
        if key[3]:
            groups[key] += 1
    cluster_rows = sum(count for count in groups.values() if count > 1)
    clusters = sum(1 for count in groups.values() if count > 1)
    return clusters, cluster_rows


def overview(range_value: str | None = None, include_people: bool = True) -> tuple[dict, str, str, int]:
    raw_range, days = _range_days(range_value)

    def build():
        now = datetime.now(timezone.utc)
        start_date = (now - timedelta(days=days - 1)).date()
        dates = [(start_date + timedelta(days=i)).isoformat() for i in range(days)]
        date_set = set(dates)
        since = dates[0]

        pending = _query_status("PENDING")
        rejected = _query_status("REJECTED")
        masters = _masters()
        audit_events = _business_audit()

        # ── pending queue health ──────────────────────────────────────────
        queued = [item.get("queued_at") or item.get("first_submitted_at")
                  for item in pending]
        queued = [q for q in queued if q]
        oldest = min(queued) if queued else None
        oldest_dt = _parse_dt(oldest)
        oldest_hours = (round((now - oldest_dt).total_seconds() / 3600, 1)
                        if oldest_dt else None)
        over_24h = over_72h = 0
        for q in queued:
            qdt = _parse_dt(q)
            if not qdt:
                continue
            age = (now - qdt).total_seconds()
            if age >= 24 * 3600:
                over_24h += 1
            if age >= 72 * 3600:
                over_72h += 1
        clusters, cluster_rows = _pending_duplicate_stats(pending)
        kpis = {
            "pending_total": len(pending),
            "pending_new_buttons": sum(1 for i in pending
                                       if i.get("button_status") == "NEW_BUTTON"),
            "pending_duplicate_clusters": clusters,
            "pending_duplicate_rows": cluster_rows,
            "pending_duplicate_share": _rate(cluster_rows, len(pending)),
            "oldest_pending_at": oldest,
            "oldest_pending_hours": oldest_hours,
            "pending_over_24h": over_24h,
            "pending_over_72h": over_72h,
            "catalog_codes": len(masters),
            "catalog_models": len({m.get("catalog_key") for m in masters if m.get("catalog_key")}),
            "catalog_manufacturers": len({m.get("brand") for m in masters if m.get("brand")}),
        }

        # ── audit-derived trends and activity ─────────────────────────────
        learn_events, review_events = [], []
        for ev in audit_events:
            action = ev.get("action")
            outcome = ev.get("outcome")
            if action == "codes:learn" and outcome == "SUBMITTED":
                learn_events.append(ev)
            elif action == "codes:review" and outcome in ("APPROVED", "REJECTED"):
                review_events.append(ev)

        learned_by_date = Counter()
        approved_by_date = Counter()
        rejected_by_date = Counter()
        learned_by_type = Counter()
        rejection_reasons = Counter()
        reviewers = defaultdict(lambda: {"approved": 0, "rejected": 0, "replaced": 0})
        decisions_today = 0
        decisions_7d = 0
        today = now.date().isoformat()
        week_start = (now.date() - timedelta(days=6)).isoformat()

        for ev in learn_events:
            day = str(ev.get("sk", ""))[:10]
            if day in date_set:
                learned_by_date[day] += 1
                learned_by_type[_device_type_of(ev)] += 1

        for ev in review_events:
            day = str(ev.get("sk", ""))[:10]
            if day >= week_start:
                decisions_7d += 1
            if day == today:
                decisions_today += 1
            if day not in date_set:
                continue
            actor = ev.get("actor") or "unknown"
            if ev.get("outcome") == "APPROVED":
                approved_by_date[day] += 1
                reviewers[actor]["approved"] += 1
                if (ev.get("details") or {}).get("master_action") == "REPLACED":
                    reviewers[actor]["replaced"] += 1
            else:
                rejected_by_date[day] += 1
                reviewers[actor]["rejected"] += 1
                reason = str((ev.get("details") or {}).get("reason") or "Unspecified").strip()
                rejection_reasons[reason or "Unspecified"] += 1

        approved = sum(approved_by_date.values())
        rejected_count = sum(rejected_by_date.values())
        decisions = approved + rejected_count
        kpis.update({
            "approved_in_range": approved,
            "rejected_in_range": rejected_count,
            "decisions_in_range": decisions,
            "approval_rate": _rate(approved, decisions),
            "rejection_rate": _rate(rejected_count, decisions),
            "decisions_today": decisions_today,
            "decisions_7d": decisions_7d,
        })
        trends = {
            "dates": dates,
            "learned": [learned_by_date.get(d, 0) for d in dates],
            "approved": [approved_by_date.get(d, 0) for d in dates],
            "rejected": [rejected_by_date.get(d, 0) for d in dates],
            "approval_rate": [
                _rate(approved_by_date.get(d, 0),
                      approved_by_date.get(d, 0) + rejected_by_date.get(d, 0))
                for d in dates
            ],
            "rejection_rate": [
                _rate(rejected_by_date.get(d, 0),
                      approved_by_date.get(d, 0) + rejected_by_date.get(d, 0))
                for d in dates
            ],
        }

        reviewer_subs = [a for a in reviewers if a != "unknown"]
        reviewer_labels = directory.labels(reviewer_subs) if include_people else {}
        reviewer_rows = []
        for actor, counts in sorted(reviewers.items(),
                                    key=lambda kv: -(kv[1]["approved"] + kv[1]["rejected"])):
            total = counts["approved"] + counts["rejected"]
            reviewer_rows.append({
                "reviewer": actor,
                "reviewer_label": reviewer_labels.get(actor),
                "approved": counts["approved"],
                "rejected": counts["rejected"],
                "decisions": total,
                "rejection_rate": _rate(counts["rejected"], total),
                "replaced": counts["replaced"],
            })

        # ── learner quality: decided outcomes + current pending duplicate share ──
        learners = defaultdict(lambda: {"approved": 0, "rejected": 0, "pending": 0,
                                        "duplicate_rows": 0, "rows": 0})
        for master in masters:
            user = master.get("created_by_user_id") or master.get("first_learned_by")
            if user:
                learners[user]["approved"] += 1
        for item in rejected:
            user = item.get("user_id") or item.get("first_submitted_by")
            if user:
                learners[user]["rejected"] += 1
                learners[user]["rows"] += 1
        for item in pending:
            user = item.get("user_id") or item.get("first_submitted_by")
            if user:
                learners[user]["pending"] += 1
                learners[user]["rows"] += 1

        status_groups = Counter()
        for item in list(pending) + list(rejected):
            key = (repository.normalize(item.get("manufacturer", "")),
                   device_types.canonical(item.get("device_type", "")),
                   item.get("button_id", ""), item.get("code_hash", ""))
            if key[3]:
                status_groups[key] += 1
        for item in list(pending) + list(rejected):
            user = item.get("user_id") or item.get("first_submitted_by")
            key = (repository.normalize(item.get("manufacturer", "")),
                   device_types.canonical(item.get("device_type", "")),
                   item.get("button_id", ""), item.get("code_hash", ""))
            if user and key[3] and status_groups[key] > 1:
                learners[user]["duplicate_rows"] += 1

        learner_subs = list(learners)
        learner_labels = directory.labels(learner_subs) if include_people else {}
        learner_rows = []
        for user, counts in learners.items():
            decided = counts["approved"] + counts["rejected"]
            if decided < LEARNER_MIN_SAMPLE:
                continue
            learner_rows.append({
                "user_id": user,
                "user_label": learner_labels.get(user),
                "approved": counts["approved"],
                "rejected": counts["rejected"],
                "pending": counts["pending"],
                "decisions": decided,
                "approval_rate": _rate(counts["approved"], decided),
                "rejection_rate": _rate(counts["rejected"], decided),
                "duplicate_rows": counts["duplicate_rows"],
                "current_rows": counts["rows"],
                "duplicate_share": _rate(counts["duplicate_rows"], counts["rows"]),
            })
        learner_rows.sort(key=lambda r: (-(r["rejection_rate"] or 0), -r["decisions"]))

        return {
            "range": raw_range,
            "generated_at": _now_iso(),
            "cache_seconds": _ttl(),
            "kpis": kpis,
            "trends": trends,
            "learns_by_device_type": [
                {"device_type": dt, "count": count}
                for dt, count in sorted(learned_by_type.items(),
                                        key=lambda kv: (-kv[1], kv[0]))
            ],
            "rejection_reasons": [
                {"reason": reason, "count": count}
                for reason, count in rejection_reasons.most_common(10)
            ],
            "reviewers": reviewer_rows if include_people else [],
            "learners": learner_rows[:50] if include_people else [],
            "learner_min_sample": LEARNER_MIN_SAMPLE,
        }

    data = _cached(("overview", raw_range, include_people), build)
    return (data, "IR_STATS_RETRIEVED", "Dashboard stats retrieved", 200)


def pending_breakdown(manufacturer: str | None = None,
                      device_type: str | None = None) -> tuple[dict, str, str, int]:
    manufacturer = (manufacturer or "").strip() or None
    device_type = (device_type or "").strip() or None
    key = ("pending", manufacturer, device_type)

    def build():
        pending = _query_status("PENDING")
        if manufacturer:
            want = repository.normalize(manufacturer)
            pending = [i for i in pending
                       if repository.normalize(i.get("manufacturer", "")) == want]
        if device_type:
            want_dt = device_types.canonical(device_type)
            pending = [i for i in pending
                       if device_types.canonical(i.get("device_type", "")) == want_dt]
        if not manufacturer:
            level = "manufacturers"
            counts = Counter()
            names = {}
            for item in pending:
                name = item.get("manufacturer", "")
                brand = repository.normalize(name)
                names[brand] = names.get(brand) or name
                counts[brand] += 1
            slices = [{"name": names[b], "count": c}
                      for b, c in sorted(counts.items(),
                                         key=lambda kv: (-kv[1], kv[0]))]
            return {"view": "pending", "level": level, "slices": slices,
                    "total": len(pending), "generated_at": _now_iso()}
        if not device_type:
            level = "device_types"
            counts = Counter(device_types.canonical(i.get("device_type", ""))
                             for i in pending)
            slices = [{"name": dt, "count": counts[dt]}
                      for dt in sorted(counts, key=lambda dt: (-counts[dt], dt))]
            return {"view": "pending", "level": level, "manufacturer": manufacturer,
                    "slices": slices, "total": len(pending), "generated_at": _now_iso()}
        level = "models"
        counts = Counter(i.get("model_number", "") for i in pending)
        slices = [{"name": model, "count": count}
                  for model, count in sorted(counts.items(),
                                             key=lambda kv: (-kv[1], str(kv[0])))]
        return {"view": "pending", "level": level, "manufacturer": manufacturer,
                "device_type": device_types.canonical(device_type),
                "slices": slices, "total": len(pending), "generated_at": _now_iso()}

    data = _cached(key, build)
    return (data, "IR_STATS_RETRIEVED", "Dashboard stats retrieved", 200)
