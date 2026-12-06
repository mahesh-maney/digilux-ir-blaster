"""Learn an IR code — controllers only, over MQTT.

Entry: controllers/{controllerId}/ir/learn/request, via device/handler.py,
which proves the sending certificate belongs to the controller before this
runs. There is no REST route: a user token can never learn.

Flow (mirrors the required learning order):
  1 authenticate      device.py -> certificate bound to the topic's controller (LRN-04)
  2 genuine controller registry (thing + active cert + policy) and
                      subscription ACTIVE/not expired              (LRN-01/02)
  3 rate limiting     middleware, per identity and route class
  4 payload validation schema, size, permitted values              (LRN-10/16/17)
  5 normalisation     identifiers, then IR code canonicalisation   (LRN-11/13)
  6 idempotency       durable, fingerprint-compared                 (LRN-05…08)
  7 dictionary        button exists and applies to the device type  (LRN-12)
  8 atomic operation  conditional update + derived catalog markers  (LRN-09)
  9 audit and metrics crystallised by the middleware and this handler (LRN-14)
 10 encrypt + status  middleware (JWE when enabled)
"""
from ir_shared import audit, config, errors, idempotency, ir_code, middleware, registry, repository
from ir_shared.validators import (
    validate_button_for_device,
    validate_idempotency_key,
    validate_learn,
)

ROUTE = "learn"


def _dispatch(request):
    idem_key = validate_idempotency_key(request.header("Idempotency-Key"))

    fields = validate_learn(request.body)
    button_id = fields["button_id"]
    validate_button_for_device(button_id, fields["device_type"])

    # Normalise before hashing so equivalent requests are one identity (LRN-13).
    canonical_code = ir_code.validate(fields["button_code"])
    # #5: operation_id comes from the authoritative table, not the seed module.
    from ir_shared import dictionary

    op_id = dictionary.resolve(button_id, fields["device_type"])["operation_id"]

    fingerprint = repository.request_hash(
        fields["manufacturer"], fields["device_type"], fields["model_number"],
        button_id, canonical_code,
    )

    claimed = idempotency.claim(request.actor, ROUTE, idem_key, fingerprint)
    # #4: credentials are checked before any replay. Returning a stored outcome
    # to a revoked controller would let it keep collecting learned codes after
    # its subscription lapsed. The mutation is not re-run — only the right to
    # receive a response is re-established.
    if config.VERIFY_CONTROLLER:
        registry.verify(request.controller_id)
        # #1 (round 4): identity provisioning must include an encryption key.
        # Accepting a learn from a controller we cannot encrypt a response for
        # would record codes the device can never receive.
        if config.encryption_enabled():
            from ir_shared import crypto

            crypto.assert_provisioned(request.controller_id)

    if claimed["state"] == "REPLAY":
        outcome = claimed["outcome"]
        audit.record("BUSINESS", "codes:learn", "REPLAY", actor=request.actor,
                     target=outcome.get("target", ""), request_id=request.request_id)
        # R3-07: a stored 409 must replay as a 409 with the conflict error code,
        # not be smuggled through the success envelope.
        stored_status = outcome.get("status", 200)
        if stored_status >= 400:
            raise errors.AppError(
                outcome.get("code", "IR_CODE_CONFLICT"),
                details=outcome.get("data") or {},
            )
        return (outcome.get("data", {}), outcome.get("code", "IR_CODE_UPDATED"),
                "Idempotent replay of the original request", stored_status)

    target = "/".join((repository.normalize(fields["manufacturer"]),
                       repository.normalize(fields["device_type"]),
                       repository.normalize(fields["model_number"]),
                       repository.normalize(button_id)))
    base = {
        "manufacturer": fields["manufacturer"],
        "device_type": fields["device_type"],
        "model_number": fields["model_number"],
        "button_id": button_id,
        "operation_id": op_id,
    }

    # #2: the repository owns completion composition because only it knows the
    # outcome (INSERT / UPDATE / CONFLICT). Every outcome is written in the same
    # transaction as its business effect.
    idem_ctx = {"principal": request.actor, "route": ROUTE, "key": idem_key,
                "fingerprint": fingerprint}

    try:
        result = repository.upsert_code(
            controller_id=request.controller_id,
            request_id=idem_key,
            manufacturer=fields["manufacturer"],
            device_type=fields["device_type"],
            model_number=fields["model_number"],
            button_id=button_id,
            button_code=canonical_code,
            operation_id=op_id,
            idem=idem_ctx,
        )
    except errors.AppError:
        # A rejected request is not a completed business mutation; release the
        # claim so a corrected retry is possible.
        idempotency.fail(request.actor, ROUTE, idem_key)
        raise
    except Exception:
        idempotency.fail(request.actor, ROUTE, idem_key)
        raise

    if result["action"] == "CONFLICT":
        # The request reached a definite business conclusion, so the outcome is
        # recorded: a replay returns the same 409 rather than mutating again.
        data = {**base, "action": "REJECTED", "severity": "RED",
                "conflict_id": result["conflict_id"]}
        audit.record("BUSINESS", "codes:learn", "CONFLICT", actor=request.actor,
                     target=target, request_id=request.request_id,
                     details={"conflict_id": result["conflict_id"]})
        idempotency.complete(request.actor, ROUTE, idem_key,
                             {"status": 409, "code": "IR_CODE_CONFLICT",
                              "data": data, "target": target})
        raise errors.AppError("IR_CODE_CONFLICT", details=data)

    inserted = result["action"] == "INSERTED"
    data = {**base, "action": result["action"]}
    code = "IR_CODE_INSERTED" if inserted else "IR_CODE_UPDATED"
    status = 201 if inserted else 200

    audit.record("BUSINESS", "codes:learn", result["action"], actor=request.actor,
                 target=target, request_id=request.request_id,
                 details={"catalog_maintained": result.get("catalog_maintained")})
    # The INSERT path already recorded completion inside its transaction (#3).
    # Only an UPDATE, or a transactional insert that could not include it,
    # needs the separate write.
    if not result.get("completion_recorded"):
        idempotency.complete(request.actor, ROUTE, idem_key,
                             {"status": status, "code": code, "data": data,
                              "target": target})

    return (data, code, "IR code accepted", status)


# Retained only so the previously deployed learn Lambda keeps a valid handler
# until it is removed. With the Cognito resolver every call is refused
# (users have no learn permission); controllers use device/handler.py.
handler = middleware.handle(_dispatch, permission="learn", route_class=ROUTE,
                            limit=10, burst=20)
