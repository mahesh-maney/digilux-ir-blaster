"""Review of learned codes — reviewers only.

    GET  /api/v1/ir/submissions[?status=PENDING&manufacturer=&device_type=&limit=&next_token=]
    GET  /api/v1/ir/submissions/{submission_id}
    POST /api/v1/ir/submissions/{submission_id}/approve
         {"note"?, "replace_master"?, "namespace"?,
          "button_id"? (correct to an existing button), "add_device_type"?,
          "new_button"? {"button_id"?, "display_name", "device_types": [...]}}
         A submission whose button is not in the dictionary (NEW_BUTTON) needs
         button_id or new_button; without one it is 409 BUTTON_DECISION_REQUIRED.
    POST /api/v1/ir/submissions/{submission_id}/reject    {"reason"}
    POST /api/v1/ir/submissions/bulk
         {"action": "approve"|"reject", "submission_ids": [...], "note"?, "reason"?,
          "namespace"? (approve: tags every approved code)}
         Up to BULK_MAX ids; each is reviewed on its own (no all-or-nothing).
         Bulk approve never replaces a master: a submission that differs from
         its master comes back as MASTER_CODE_EXISTS for individual review, and
         a NEW_BUTTON one as BUTTON_DECISION_REQUIRED.

Submission statuses are PENDING and REJECTED only: approval writes the master
and deletes the submission row.

Cognito-authenticated. Reading (the two GETs) needs `review:view`: the reviewer
group (REVIEWER_GROUP, default "admin") or a user whose sub is listed in
REVIEW_VIEWERS (read-only viewers). Approve, reject and bulk need `review`,
which only the reviewer group has. Anyone else gets 403
REVIEWER_NOT_AUTHORIZED, and controllers cannot reach these routes at all
(their IAM role may invoke only learn and download).

Unapproved codes are visible only here: download, GET /codes and the catalog
read the master table, which only an approval writes.
"""
from ir_shared import (
    applog, audit, config, device_types, directory, errors, metrics, middleware,
    pagination, repository, stats, submissions, validators,
)
from ir_shared.validators import (
    validate_approve,
    validate_bulk,
    validate_query_int,
    validate_reject,
    validate_submission_id,
)

BULK_MAX = 50
PAGE_DEFAULT = 50
PAGE_MAX = 200
LIST_ROUTE = "submissions"


def _summary(item: dict, relation: str, labels: dict | None = None) -> dict:
    labels = labels or {}
    return {
        "submission_id": item["submission_id"],
        "review_status": item["review_status"],
        "manufacturer": item["manufacturer"],
        "device_type": item["device_type"],
        "model_number": item["model_number"],
        "button_name": item["button_id"],
        "operation_id": int(item["operation_id"]) if item.get("operation_id") is not None
        else None,
        "learned_button_name": item.get("learned_button_id") or item["button_id"],
        "button_status": item.get("button_status") or "KNOWN",
        "button_decision": item.get("button_decision"),
        "legacy_code": int(item["legacy_code"]) if item.get("legacy_code") is not None
        else None,
        "namespace": submissions.namespace_of(item),
        "master_comparison": relation,
        # Identity of the code, so the page can flag duplicate submissions
        # even when their model strings differ.
        "code_hash": item.get("code_hash"),
        "submitted_by": item.get("first_submitted_by"),
        "submitted_by_label": labels.get(item.get("first_submitted_by")),
        "last_submitted_by": item.get("last_submitted_by"),
        "last_submitted_by_label": labels.get(item.get("last_submitted_by")),
        "user_id": item.get("user_id"),
        "user_id_label": labels.get(item.get("user_id")),
        "submission_count": int(item.get("submission_count", 0)),
        "device_count": int(item.get("device_count", 0)),
        "first_submitted_at": item.get("first_submitted_at"),
        "last_submitted_at": item.get("last_submitted_at"),
        "queued_at": item.get("queued_at"),
        "reviewed_by": item.get("reviewed_by_name") or item.get("reviewed_by"),
        "reviewed_at": item.get("reviewed_at"),
    }


def _item_labels(items) -> dict:
    subs = []
    for item in items:
        if not item:
            continue
        for key in ("first_submitted_by", "last_submitted_by", "user_id"):
            value = item.get(key)
            if value:
                subs.append(value)
    return directory.labels(subs)


def _detail(item: dict, master: dict | None) -> dict:
    data = _summary(item, submissions.compare(item, master),
                    _item_labels([item]))
    data.update({
        "button_code": item["button_code"],
        "code_hash": item.get("code_hash"),
        # Distinct device ids seen for this user's button (sample bounded).
        "devices_sample": sorted(item.get("devices_sample") or ()),
        "review_note": item.get("review_note"),
        "master_action": item.get("master_action"),
        "last_rejection": item.get("last_rejection"),
        "master": None if not master else {
            "button_code": master.get("button_code"),
            "code_hash": master.get("code_hash"),
            "legacy_code": int(master["legacy_code"])
            if master.get("legacy_code") is not None else None,
            "approved_by": master.get("approved_by"),
            "approved_at": master.get("approved_at"),
            "approved_submission_id": master.get("approved_submission_id"),
            "created_at": master.get("created_at"),
        },
    })
    return data


def _target(item: dict) -> str:
    return "/".join((repository.normalize(item["manufacturer"]), item["device_type"],
                     repository.normalize(item["model_number"]), item["button_id"]))


def _list(request):
    query = request.query
    status = (query.get("status") or "PENDING").strip().upper()
    if status not in submissions.STATUSES:
        raise errors.AppError("INVALID_REQUEST", f"Unknown status: {status}",
                              details={"field": "status",
                                       "allowed": list(submissions.STATUSES)})
    limit = validate_query_int(query, "limit", PAGE_DEFAULT, PAGE_MAX)
    brand = repository.normalize(query["manufacturer"]) \
        if (query.get("manufacturer") or "").strip() else None
    device_type = None
    if (query.get("device_type") or "").strip():
        device_type = device_types.canonical(query["device_type"])
    last_key = pagination.decode(query.get("next_token"), LIST_ROUTE, query)

    items, key = submissions.list_by_status(status, limit, last_key,
                                            brand=brand, device_type=device_type)
    masters = submissions.masters_for(items) if items else {}
    labels = _item_labels(items)
    rows = [_summary(i, submissions.compare(i, masters.get((i["catalog_key"], i["sk"]))),
                     labels)
            for i in items]
    return ({"status": status, "submissions": rows, "count": len(rows),
             "next_token": pagination.encode(LIST_ROUTE, query, key) if key else None},
            "IR_SUBMISSIONS_RETRIEVED", "Submissions retrieved", 200)


def _get(request, sid):
    item = submissions.get(sid)
    master = repository.codes_table().get_item(
        Key={"catalog_key": item["catalog_key"], "sk": item["sk"]},
        ConsistentRead=True).get("Item")
    return (_detail(item, master), "IR_SUBMISSION_RETRIEVED", "Submission retrieved", 200)


# Refusals caused by the submission's or the master's state (not by a malformed
# request) are business decisions worth an audit row: who tried, on what, why.
_STATE_REFUSALS = ("MASTER_CODE_EXISTS", "SUBMISSION_ALREADY_REVIEWED",
                   "SUBMISSION_NOT_FOUND", "BUTTON_DECISION_REQUIRED",
                   "BUTTON_ALREADY_EXISTS")


def _refused(request, sid, attempted, exc, extra=None):
    details = {"submission_id": sid, "attempted": attempted, "reason": exc.code,
               **(extra or {})}
    for key in ("review_status", "reviewed_by", "reviewed_at"):
        if isinstance(exc.details, dict) and exc.details.get(key):
            details[key] = exc.details[key]
    audit.record("BUSINESS", "codes:review", "REFUSED", actor=request.actor,
                 target=f"submission/{sid}", request_id=request.request_id,
                 details=details)
    metrics.emit("ReviewRefused", 1, Route="review")
    applog.info("review refused", request_id=request.request_id, submission_id=sid,
                attempted=attempted, reason=exc.code, reviewer=request.actor)


def _approve(request, sid):
    return _approve_one(request, sid, validate_approve(request.body))


def _approve_one(request, sid, fields):
    try:
        result = submissions.approve(sid, request.identity, fields["note"],
                                     fields["replace_master"], fields.get("namespace"),
                                     button_id=fields.get("button_id"),
                                     new_button=fields.get("new_button"),
                                     add_device_type=fields.get("add_device_type", False),
                                     manufacturer=fields.get("manufacturer"),
                                     device_type=fields.get("device_type"),
                                     model_number=fields.get("model_number"))
    except errors.AppError as exc:
        if exc.code in _STATE_REFUSALS:
            _refused(request, sid, "APPROVE", exc,
                     {"replace_master": fields["replace_master"]})
        raise
    item = result["submission"]
    previous = result["previous_master"]
    details = {"submission_id": sid, "master_action": result["master_action"],
               "code_hash": item.get("code_hash"), "note": fields["note"],
               "namespace": submissions.namespace_of(item),
               "button_name": item["button_id"], "operation_id": int(item["operation_id"]),
               "learned_button_name": item.get("learned_button_id") or item["button_id"],
               "button_decision": result["button_decision"],
               # Decision-attribution fields for dashboard metrics (the
               # submission row is deleted by this approval).
               "submitted_by": item.get("first_submitted_by"),
               "queued_at": item.get("queued_at"),
               "first_submitted_at": item.get("first_submitted_at"),
               "last_submitted_at": item.get("last_submitted_at"),
               "manufacturer": item.get("manufacturer"),
               "device_type": item.get("device_type"),
               "model_number": item.get("model_number")}
    if fields.get("new_button"):
        details["new_button"] = fields["new_button"]
    if previous:
        # Approved submission rows are deleted; the replaced code survives in
        # this audit record and in the previous master's approved_submission_id.
        details.update({"previous_code_hash": previous.get("code_hash"),
                        "previous_button_code": previous.get("button_code"),
                        "previous_approved_by": previous.get("approved_by"),
                        "previous_submission_id": previous.get("approved_submission_id")})
    if result.get("corrections"):
        details["corrections"] = result["corrections"]
    audit.record("BUSINESS", "codes:review", "APPROVED", actor=request.actor,
                 target=_target(item), request_id=request.request_id, details=details)
    metrics.emit("SubmissionApproved", 1, Route="review")
    if result["master_action"] == "REPLACED":
        metrics.emit("MasterReplaced", 1, Route="review")
    applog.info("submission approved", request_id=request.request_id,
                submission_id=sid, master_action=result["master_action"],
                target=_target(item), reviewer=request.actor,
                previous_submission_id=(previous or {}).get("approved_submission_id"))
    data = _detail(item, None)
    data.pop("master")
    data["master_comparison"] = "SAME_AS_MASTER"
    return (data, "IR_SUBMISSION_APPROVED",
            "Submission approved and written to the master table", 200)


def _reject(request, sid):
    return _reject_one(request, sid, validate_reject(request.body))


def _reject_one(request, sid, fields):
    try:
        item = submissions.reject(sid, request.identity, fields["reason"])
    except errors.AppError as exc:
        if exc.code in _STATE_REFUSALS:
            _refused(request, sid, "REJECT", exc)
        raise
    audit.record("BUSINESS", "codes:review", "REJECTED", actor=request.actor,
                 target=_target(item), request_id=request.request_id,
                 details={"submission_id": sid, "reason": fields["reason"],
                          "code_hash": item.get("code_hash"),
                          "submitted_by": item.get("first_submitted_by"),
                          "queued_at": item.get("queued_at"),
                          "first_submitted_at": item.get("first_submitted_at"),
                          "last_submitted_at": item.get("last_submitted_at"),
                          "manufacturer": item.get("manufacturer"),
                          "device_type": item.get("device_type"),
                          "model_number": item.get("model_number"),
                          "button_name": item.get("button_id")})
    metrics.emit("SubmissionRejected", 1, Route="review")
    applog.info("submission rejected", request_id=request.request_id,
                submission_id=sid, target=_target(item), reviewer=request.actor)
    data = _detail(item, None)
    data.pop("master")
    data.pop("master_comparison")
    return (data, "IR_SUBMISSION_REJECTED", "Submission rejected", 200)


def _bulk(request):
    fields = validate_bulk(request.body, BULK_MAX)
    results = []
    for sid in fields["submission_ids"]:
        try:
            if fields["action"] == "approve":
                # Never a master replacement in bulk: that is a per-code decision.
                data, code, _, _ = _approve_one(
                    request, sid, {"note": fields["note"], "replace_master": False,
                                   "namespace": fields["namespace"]})
            else:
                data, code, _, _ = _reject_one(request, sid, {"reason": fields["reason"]})
            results.append({"submission_id": sid, "ok": True, "code": code,
                            "review_status": data.get("review_status"),
                            "master_action": data.get("master_action")})
        except errors.AppError as exc:
            results.append({"submission_id": sid, "ok": False,
                            "code": getattr(exc, "wire_code", exc.code),
                            "message": exc.message, "details": exc.details})
        except Exception as exc:  # noqa: BLE001 - one item must not sink the batch
            applog.error("bulk review item failed", request_id=request.request_id,
                         submission_id=sid, error=type(exc).__name__)
            results.append({"submission_id": sid, "ok": False,
                            "code": errors.wire_code_for("SERVICE_UNAVAILABLE"),
                            "message": errors.message_for("SERVICE_UNAVAILABLE")})
    done = sum(1 for r in results if r["ok"])
    applog.info("bulk review", request_id=request.request_id, action=fields["action"],
                requested=len(results), succeeded=done, reviewer=request.actor)
    return ({"action": fields["action"], "requested": len(results), "succeeded": done,
             "failed": len(results) - done, "results": results},
            "IR_SUBMISSIONS_BULK_REVIEWED", "Bulk review processed", 200)


def _dispatch(request):
    # Every write is reviewer-only; viewers get here with review:view and may
    # only read. Checked before any body is parsed.
    if request.method != "GET":
        validators.require(request.identity, "review")
    params = request.event.get("pathParameters") or {}
    resource = (request.event.get("resource") or request.event.get("path") or "").rstrip("/")
    if resource.endswith("/stats"):
        if request.method != "GET":
            raise errors.AppError("INVALID_REQUEST", "Unsupported method")
        query = request.query or {}
        view = str(query.get("view") or "overview").strip().lower()
        force = str(query.get("refresh") or "").strip().lower() in ("1", "true", "yes")
        if view == "overview":
            roles = request.identity.get("roles") or set()
            return stats.overview(query.get("range"), include_people=("review" in roles),
                                  force=force)
        if view == "pending":
            return stats.pending_tree(force=force)
        raise errors.AppError("INVALID_REQUEST", "view must be overview or pending",
                              details={"field": "view", "allowed": ["overview", "pending"]})
    if resource.endswith("/submissions/bulk"):
        if request.method != "POST":
            raise errors.AppError("INVALID_REQUEST", "Unsupported method")
        return _bulk(request)
    if "submission_id" not in params:
        if request.method != "GET":
            raise errors.AppError("INVALID_REQUEST", "Unsupported method")
        return _list(request)

    sid = validate_submission_id(params["submission_id"])
    if resource.endswith("/approve") and request.method == "POST":
        return _approve(request, sid)
    if resource.endswith("/reject") and request.method == "POST":
        return _reject(request, sid)
    if request.method == "GET":
        return _get(request, sid)
    raise errors.AppError("INVALID_REQUEST", "Unsupported method")


handler = middleware.handle(_dispatch, permission="review:view", route_class="review",
                            limit=config.RATE_LIMIT_LIMIT, burst=config.RATE_LIMIT_BURST)
