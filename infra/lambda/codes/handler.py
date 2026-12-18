"""Code retrieval.

    GET  /api/v1/ir/codes?manufacturer=&device_type=&model_number=[&button_id=]
         The app (Cognito). Plain JSON over TLS.

    POST /api/v1/ir/codes/download
         A controller (AWS signature, see ir_shared/controller_auth.py). Plain
         JSON over TLS. Optional `after_operation_id` returns only codes after that cursor, so
         a controller can resume a partial download.

Both share one retrieval function and one 5 MB response cap.
"""
from ir_shared import audit, config, device_types, errors, middleware, repository, response
from ir_shared.validators import validate_download

# R3-21: a full model payload must fit an API Gateway response (10 MB max,
# 6 MB for a Lambda synchronous response). Stop short of the limit and tell the
# client how to fetch the remainder rather than returning a truncated body.
MAX_RESPONSE_BYTES = 5 * 1024 * 1024


def _shape(items):
    codes = [
        {
            "button_name": item["button_id"],
            "operation_id": int(item["operation_id"]),
            "button_code": item["button_code"],
            "code_hash": item.get("code_hash"),
            # The SA's irCodeValue; absent on codes learned before v2.
            "legacy_code": int(item["legacy_code"])
            if item.get("legacy_code") is not None else None,
            # GENERAL for codes stored before namespaces existed.
            "namespace": item.get("namespace") or "GENERAL",
        }
        for item in items
    ]
    codes.sort(key=lambda c: c["operation_id"])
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

    items = repository.list_codes(
        fields["manufacturer"], fields["device_type"],
        fields["model_number"], fields["button_id"],
    )
    if not items:
        raise errors.AppError("IR_RESOURCE_NOT_FOUND",
                              "No IR codes available for this model")

    all_codes = _shape(items)
    after = fields.get("after_operation_id")
    codes = [c for c in all_codes if after is None or c["operation_id"] > after]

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
