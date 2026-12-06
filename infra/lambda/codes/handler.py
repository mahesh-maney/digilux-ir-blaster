"""Code retrieval:
    POST /api/v1/ir/codes/download
    GET  /api/v1/ir/codes?manufacturer=&device_type=&model_number=[&button_id=]

Both share one retrieval function.
"""
from ir_shared import errors, middleware, repository
from ir_shared.validators import validate_download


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

    items = repository.list_codes(
        fields["manufacturer"], fields["device_type"],
        fields["model_number"], fields["button_id"],
    )
    if not items:
        raise errors.AppError("IR_RESOURCE_NOT_FOUND",
                              "No IR codes available for this model")

    codes = _shape(items)
    return ({"manufacturer": fields["manufacturer"],
             "device_type": fields["device_type"],
             "model_number": fields["model_number"],
             "code_set_version": 1,
             "total_codes": len(codes),
             "codes": codes},
            "IR_CODES_RETRIEVED", "IR codes retrieved successfully", 200)


handler = middleware.handle(_dispatch, permission="read", route_class="codes",
                            limit=20, burst=40)
