"""Code retrieval (app, Cognito access token).

    GET  /api/v1/ir/codes?manufacturer=&device_type=&model_number=[&button_id=|&button_name=]
    POST /api/v1/ir/codes/download
         Optional `after_button_id` returns only codes after that integer cursor.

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
    config, device_types, errors, middleware, repository, response,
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
            "button_name": item["button_name"],
            # The SA's integer irCodeValue; null for review-added buttons.
            "button_id": int(item["button_id"])
            if item.get("button_id") is not None else None,
            "button_code": item["button_code"],
            "code_hash": item.get("code_hash"),
            # GENERAL for codes stored before namespaces existed.
            "namespace": item.get("namespace") or "GENERAL",
        }
        for item in items
    ]
    codes.sort(key=lambda c: (c["button_id"] is None, c["button_id"] or 0,
                              c["button_name"]))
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

    if fields["button_id"] is not None and fields["button_name"]:
        raise errors.AppError("INVALID_REQUEST",
                              "Give button_id or button_name, not both",
                              details={"field": "button_name"})
    button_name = fields["button_name"]
    if fields["button_id"] is not None:
        from ir_shared import dictionary

        entry = dictionary.lookup_value(device_type, fields["button_id"])
        if entry is None:
            raise errors.AppError("INVALID_BUTTON_ID", "Unknown button_id",
                                  details={"field": "button_id",
                                           "button_id": fields["button_id"],
                                           "device_type": device_type})
        button_name = entry["button_name"]

    user_id = request.actor

    master_items = repository.list_codes(
        fields["manufacturer"], fields["device_type"],
        fields["model_number"], button_name,
    )

    def namespace_of(item):
        return item.get("namespace") or "GENERAL"

    general = [i for i in master_items if namespace_of(i) == "GENERAL"]
    custom = [i for i in master_items
              if namespace_of(i) != "GENERAL"
              and i.get("last_learned_by") == user_id]

    if custom:
        items = general + custom
    else:
        master_sks = {i.get("sk") for i in master_items}
        ck = repository.catalog_key(fields["manufacturer"], fields["device_type"],
                                    fields["model_number"])
        pending = submissions.list_pending_for_user(user_id, ck, button_name)
        pending = [p for p in pending if p.get("sk") not in master_sks]
        items = general + pending

    all_codes = _shape(items)
    after = fields.get("after_button_id")
    codes = [c for c in all_codes
             if after is None or (c["button_id"] is not None
                                  and c["button_id"] > after)]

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

    return ({"manufacturer": fields["manufacturer"],
             "device_type": fields["device_type"],
             "model_number": fields["model_number"],
             "code_set_version": 1,
             "total_codes": len(all_codes),
             "returned_codes": len(codes),
             "after_button_id": after,
             "codes": codes},
            "IR_CODES_RETRIEVED", "IR codes retrieved successfully", 200)


handler = middleware.handle(_dispatch, permission="read", route_class="codes",
                            limit=config.RATE_LIMIT_LIMIT, burst=config.RATE_LIMIT_BURST)
