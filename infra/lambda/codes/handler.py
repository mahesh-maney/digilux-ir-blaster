"""Code retrieval:
    POST /api/v1/ir/codes/download
    GET  /api/v1/ir/codes?manufacturer=&device_type=&model_number=[&button_id=]

Both share one retrieval function.
"""
import json

from ir_shared import audit, errors, middleware, repository, response
from ir_shared.validators import validate_download

# R3-21: a full model payload must fit an API Gateway response (10 MB max,
# 6 MB for a Lambda synchronous response). Stop short of the limit and tell the
# client how to fetch the remainder rather than returning a truncated body.
MAX_RESPONSE_BYTES = 5 * 1024 * 1024


def _shape(items):
    codes = [
        {
            "button_id": item["button_id"],
            "operation_id": int(item["operation_id"]),
            "button_code": item["button_code"],
            "code_hash": item.get("code_hash"),
        }
        for item in items
    ]
    codes.sort(key=lambda c: c["operation_id"])
    return codes


def _dispatch(request):
    payload = request.query if request.method == "GET" else request.body
    fields = validate_download(payload)

    # R3-20: download is controller-only.
    if not response.is_controller(request.event):
        audit.record("SECURITY", "codes:download", "ACCESS_DENIED",
                     actor=request.actor,
                     target="/".join((fields["manufacturer"], fields["device_type"],
                                      fields["model_number"])),
                     request_id=request.request_id)
        raise errors.AppError(
            "ACCESS_DENIED", "IR code download requires a controller identity")

    items = repository.list_codes(
        fields["manufacturer"], fields["device_type"],
        fields["model_number"], fields["button_id"],
    )
    if not items:
        raise errors.AppError("IR_RESOURCE_NOT_FOUND",
                              "No IR codes available for this model")

    codes = _shape(items)

    # R3-21: fail explicitly and early rather than letting the gateway truncate.
    size = len(json.dumps(codes).encode("utf-8"))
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
                 target="/".join((fields["manufacturer"], fields["device_type"],
                                  fields["model_number"])),
                 request_id=request.request_id,
                 details={"code_count": len(codes), "bytes": size})

    return ({"manufacturer": fields["manufacturer"],
             "device_type": fields["device_type"],
             "model_number": fields["model_number"],
             "code_set_version": 1,
             "total_codes": len(codes),
             "codes": codes},
            "IR_CODES_RETRIEVED", "IR codes retrieved successfully", 200)


handler = middleware.handle(_dispatch, permission="read", route_class="codes",
                            limit=20, burst=40)
