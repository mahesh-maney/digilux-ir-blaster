"""POST /api/v1/ir/codes/learn  (controller:learn)

One authoritative code per model/operation:
  201 IR_CODE_INSERTED  — first code for this key
  200 IR_CODE_UPDATED   — same code, metadata/counter updated
  409 IR_CODE_CONFLICT  — different code, master preserved, RED ALERT recorded

Identity comes from verified credentials (Cognito claim), never the body.
"""
from ir_shared import repository, response
from ir_shared.button_dictionary import is_valid, operation_id

REQUIRED = ("manufacturer", "device_type", "model_number", "button_id", "button_code")


def handler(event, context):
    rid = response.request_id(event)
    principal = (
        response.claim(event, "sub")
        or response.claim(event, "cognito:username")
        or "unknown"
    )

    # Replay protection: API Gateway forwards the Idempotency-Key header.
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    idem_key = headers.get("idempotency-key")
    if not idem_key:
        return response.error(
            400, "INVALID_REQUEST", "Idempotency-Key header is required", rid,
        )

    try:
        payload = response.body(event)
    except ValueError as exc:
        return response.error(400, "INVALID_REQUEST", str(exc), rid)

    missing = [k for k in REQUIRED if payload.get(k) in (None, "")]
    if missing:
        return response.error(
            400, "INVALID_REQUEST", f"Missing required fields: {', '.join(missing)}", rid,
        )

    button_id = str(payload["button_id"]).strip().upper()
    if not is_valid(button_id):
        return response.error(
            422, "INVALID_BUTTON_ID", f"Unknown button_id: {button_id}", rid,
        )

    result = repository.upsert_code(
        controller_id=principal,
        request_id=idem_key,
        manufacturer=payload["manufacturer"],
        device_type=payload["device_type"],
        model_number=payload["model_number"],
        button_id=button_id,
        button_code=payload["button_code"],
        operation_id=operation_id(button_id),
    )

    base = {
        "manufacturer": payload["manufacturer"],
        "device_type": payload["device_type"],
        "model_number": payload["model_number"],
        "button_id": button_id,
        "operation_id": operation_id(button_id),
    }

    if result["action"] == "CONFLICT":
        body = dict(base, severity="RED", conflict_id=result["conflict_id"],
                    action="REJECTED")
        return response.error(
            409, "IR_CODE_CONFLICT",
            "A different authoritative code already exists for this operation",
            rid, details=body,
        )

    status = 201 if result["action"] == "INSERTED" else 200
    app_code = "IR_CODE_INSERTED" if result["action"] == "INSERTED" else "IR_CODE_UPDATED"
    return response.ok(
        dict(base, action=result["action"]),
        app_code,
        "IR code accepted",
        status=status,
        request_id=rid,
    )
