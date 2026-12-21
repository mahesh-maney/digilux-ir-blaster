"""Code retrieval (app, Cognito access token).

    GET  /api/v1/ir/codes?manufacturer=&device_type=&model_number=[&button_id=]
    POST /api/v1/ir/codes/download
         Optional `after_operation_id` returns only codes after that cursor.

Retrieval rules (user = the access-token sub):
  1. Master rows for the model:
       - GENERAL codes (all)
       - CUSTOM codes (namespace != GENERAL) whose last_learned_by is this user
  2. If the user has at least one CUSTOM master row for the model, return
     GENERAL + their CUSTOM rows. The transactional table is not touched.
  3. Otherwise (no custom row for this user) return GENERAL master rows plus
     this user's PENDING submission rows for the model (any namespace), skipping
     buttons that already exist on the master under any namespace/owner.
     REJECTED rows and other users' rows are never returned.
  4. If nothing matches, return an empty list (success), not an error.

Both routes share one retrieval function and one 5 MB response cap.
"""
from ir_shared import (
    audit, config, device_types, errors, middleware, repository, response,
    submissions,
)
from ir_shared.validators import validate_download

# R3-21: a full model payload must fit an API Gateway response (10 MB max,
# 6 MB for a Lambda synchronous response). Stop short of the limit and tell the
# client how to fetch the remainder rather than returning a truncated body.
MAX_RESPONSE_BYTES = 5 * 1024 * 1024


def _shape(items):
    codes = [
        {
            "button_name": item["button_id"],
            # The SA's integer irCodeValue; null for review-added buttons.
            "button_id": int(item["legacy_code"])
            if item.get("legacy_code") is not None else None,
            "operation_id": int(item["operation_id"])
            if item.get("operation_id") is not None else None,
            "button_code": item["button_code"],
            "code_hash": item.get("code_hash"),
            # GENERAL for codes stored before namespaces existed.
            "namespace": item.get("namespace") or "GENERAL",
        }
        for item in items
    ]
    codes.sort(key=lambda c: (c["operation_id"] is None, c["operation_id"] or 0))
    return codes


def _dispatch(request):
    payload = request.query if request.method == "GET" else request.body
    fields = validate_download(payload)
    # The client sends ids; the codes table is keyed by names.
    manufacturer = repository.manufacturer_name(fields["manufacturer_id"])
    if manufacturer is None:
        raise errors.AppError("MANUFACTURER_NOT_FOUND",
                              details={"manufacturer": fields["manufacturer_id"]})
    device_type = device_types.from_endpoint_code(fields["device_type_id"])
    if device_type is None:
        raise errors.AppError("DEVICE_TYPE_NOT_FOUND",
                              details={"device_type": fields["device_type_id"]})
    fields["manufacturer"], fields["device_type"] = manufacturer, device_type
    target = "/".join((fields["manufacturer"], fields["device_type"],
                       fields["model_number"]))
    user_id = request.actor

    master_items = repository.list_codes(
        fields["manufacturer"], fields["device_type"],
        fields["model_number"], fields["button_id"],
    )

    def namespace_of(item):
        return item.get("namespace") or "GENERAL"

    general = [i for i in master_items if namespace_of(i) == "GENERAL"]
    custom = [i for i in master_items
              if namespace_of(i) != "GENERAL"
              and i.get("last_learned_by") == user_id]

    pending_count = 0
    if custom:
        items = general + custom
    else:
        master_sks = {i.get("sk") for i in master_items}
        ck = repository.catalog_key(fields["manufacturer"], fields["device_type"],
                                    fields["model_number"])
        pending = submissions.list_pending_for_user(
            user_id, ck, fields["button_id"])
        pending = [p for p in pending if p.get("sk") not in master_sks]
        pending_count = len(pending)
        items = general + pending

    all_codes = _shape(items)
    after = fields.get("after_operation_id")
    codes = [c for c in all_codes
             if after is None or (c["operation_id"] is not None
                                  and c["operation_id"] > after)]

    # #3 (round 4): measure the response *as serialised*, using the same
    # Decimal-safe encoder the response path uses.
    size = response.measure_bytes(codes)
    if size > MAX_RESPONSE_BYTES:
        from ir_shared import metrics
        metrics.emit("ResponseTooLarge", 1, Route="codes")
        raise errors.AppError(
            "PAYLOAD_TOO_LARGE",
            "This model has more codes than can be returned in one response; "
            "retrieve individual buttons using the button_id filter",
            details={"total_codes": len(codes), "response_bytes": size,
                     "max_bytes": MAX_RESPONSE_BYTES},
        )

    # R3-19: download audit trail.
    audit.record("BUSINESS", "codes:download", "SUCCESS", actor=request.actor,
                 target=target, request_id=request.request_id,
                 details={"code_count": len(codes), "bytes": size,
                          "pending_count": pending_count,
                          "after_operation_id": after})

    return ({"manufacturer": fields["manufacturer"],
             "device_type": fields["device_type"],
             "model_number": fields["model_number"],
             "code_set_version": 1,
             "total_codes": len(all_codes),
             "returned_codes": len(codes),
             "after_operation_id": after,
             "codes": codes},
            "IR_CODES_RETRIEVED", "IR codes retrieved successfully", 200)


handler = middleware.handle(_dispatch, permission="read", route_class="codes",
                            limit=config.RATE_LIMIT_LIMIT, burst=config.RATE_LIMIT_BURST)
