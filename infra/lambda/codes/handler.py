"""POST /api/v1/ir/codes/download  and  GET /api/v1/ir/codes

Download all codes for a model, or one code if button_id is supplied.
Both share the same retrieval function, as specified.
"""
from ir_shared import repository, response


def _payload(event):
    if event.get("httpMethod") == "GET":
        q = response.query(event)
        return {
            "manufacturer": q.get("manufacturer"),
            "device_type": q.get("device_type"),
            "model_number": q.get("model_number"),
            "button_id": q.get("button_id"),
        }
    return response.body(event)


def _validate(p):
    missing = [k for k in ("manufacturer", "device_type", "model_number") if not p.get(k)]
    if missing:
        return f"Missing required fields: {', '.join(missing)}"
    return None


def _shape(items):
    codes = [
        {
            "button_id": i["button_id"],
            "operation_id": int(i["operation_id"]),
            "button_code": i["button_code"],
            "code_hash": i.get("code_hash"),
        }
        for i in items
    ]
    codes.sort(key=lambda c: c["operation_id"])
    return codes


def handler(event, context):
    rid = response.request_id(event)
    try:
        payload = _payload(event)
    except ValueError as exc:
        return response.error(400, "INVALID_REQUEST", str(exc), rid)

    problem = _validate(payload)
    if problem:
        return response.error(400, "INVALID_REQUEST", problem, rid)

    manufacturer = payload["manufacturer"]
    device_type = payload["device_type"]
    model_number = payload["model_number"]
    button_id = payload.get("button_id")

    items = repository.list_codes(manufacturer, device_type, model_number, button_id)

    if not items:
        return response.error(
            404, "IR_RESOURCE_NOT_FOUND",
            "No IR codes available for this model", rid,
        )

    codes = _shape(items)
    return response.ok(
        {
            "manufacturer": manufacturer,
            "device_type": device_type,
            "model_number": model_number,
            "code_set_version": 1,
            "total_codes": len(codes),
            "codes": codes,
        },
        "IR_CODES_RETRIEVED",
        "IR codes retrieved successfully",
        request_id=rid,
    )
