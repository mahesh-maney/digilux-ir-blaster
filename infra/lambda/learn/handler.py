"""POST /api/v1/ir/codes/learn   (controller:learn)

One authoritative code per model/operation:
  201 IR_CODE_INSERTED | 200 IR_CODE_UPDATED | 409 IR_CODE_CONFLICT

Identity comes from verified Cognito claims, never the request body.
Audit and business metrics are emitted by the shared middleware.
"""
from ir_shared import audit, errors, middleware, repository
from ir_shared.button_dictionary import is_valid, operation_id
from ir_shared.validators import validate_learn


def _dispatch(request):
    idem_key = request.header("Idempotency-Key")
    if not idem_key:
        raise errors.AppError("INVALID_REQUEST", "Idempotency-Key header is required")
    if len(idem_key) > 128:
        raise errors.AppError("INVALID_REQUEST", "Idempotency-Key is too long")

    fields = validate_learn(request.body)
    if not is_valid(fields["button_id"]):
        raise errors.AppError("INVALID_BUTTON_ID",
                              f"Unknown button_id: {fields['button_id']}",
                              details={"button_id": fields["button_id"]})

    op_id = operation_id(fields["button_id"])
    result = repository.upsert_code(
        controller_id=request.controller_id,
        request_id=idem_key,
        manufacturer=fields["manufacturer"],
        device_type=fields["device_type"],
        model_number=fields["model_number"],
        button_id=fields["button_id"],
        button_code=fields["button_code"],
        operation_id=op_id,
    )

    target = f"{fields['manufacturer']}/{fields['device_type']}/{fields['model_number']}/{fields['button_id']}"
    base = {
        "manufacturer": fields["manufacturer"],
        "device_type": fields["device_type"],
        "model_number": fields["model_number"],
        "button_id": fields["button_id"],
        "operation_id": op_id,
    }

    if result["action"] == "CONFLICT":
        audit.record("BUSINESS", "codes:learn", "CONFLICT", actor=request.actor,
                     target=target, request_id=request.request_id,
                     details={"conflict_id": result["conflict_id"]})
        raise errors.AppError(
            "IR_CODE_CONFLICT",
            details={**base, "severity": "RED", "conflict_id": result["conflict_id"],
                     "action": "REJECTED"},
        )

    audit.record("BUSINESS", "codes:learn", result["action"], actor=request.actor,
                 target=target, request_id=request.request_id)

    inserted = result["action"] == "INSERTED"
    return (dict(base, action=result["action"]),
            "IR_CODE_INSERTED" if inserted else "IR_CODE_UPDATED",
            "IR code accepted",
            201 if inserted else 200)


handler = middleware.handle(_dispatch, permission="learn", route_class="learn",
                            limit=10, burst=20)
