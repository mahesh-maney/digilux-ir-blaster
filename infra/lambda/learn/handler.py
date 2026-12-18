"""Learn an IR code — controllers only.

Entry: POST /api/v1/ir/codes/learn, AWS-signed with credentials the IoT
credentials provider issued for the controller's certificate. API Gateway
verifies the signature; ir_shared/controller_auth.py proves which controller's
certificate it was. The app's Cognito token can never learn.

Flow (mirrors the required learning order):
  1 authenticate      signature -> certificate -> thing (controller_auth) (LRN-04)
  2 genuine controller registry (thing + active cert + policy) and
                      subscription ACTIVE/not expired              (LRN-01/02)
  3 rate limiting     middleware, per identity and route class
  4 payload validation schema, size, permitted values              (LRN-10/16/17)
  5 normalisation     identifiers, then IR code canonicalisation   (LRN-11/13);
                      optional `namespace` tag, GENERAL when absent
  6 idempotency       durable, fingerprint-compared                 (LRN-05…08)
  7 dictionary        classify the learned button name: KNOWN (in the
                      dictionary for this device type, directly or via a
                      reviewer's alias) or NEW_BUTTON. Never refused: a
                      reviewer corrects or adds the button when approving
  8 record            a submission for review, never the master table:
                      a reviewer approves it into the master (review/)
  9 audit and metrics crystallised by the middleware and this handler (LRN-14)
 10 status           middleware
"""
from ir_shared import (
    applog, audit, config, device_ownership, errors, idempotency, ir_code, metrics,
    middleware, registry, repository, submissions,
)
from ir_shared.validators import (
    GENERAL_NAMESPACE,
    validate_idempotency_key,
    validate_learn,
)

ROUTE = "learn"


def _dispatch(request):
    idem_key = validate_idempotency_key(request.header("Idempotency-Key"))

    fields = validate_learn(request.body)
    # A firmware endpoint code is the same device type as its name; the stored
    # row and the response carry the canonical name.
    fields["device_type"] = repository.canonical_device_type(fields["device_type"])
    learned_button = fields["button_id"]

    # Normalise before hashing so equivalent requests are one identity (LRN-13).
    canonical_code = ir_code.validate(fields["button_code"])
    # #5: operation_id comes from the authoritative table, not the seed module.
    from ir_shared import dictionary

    button = dictionary.classify(learned_button, fields["device_type"])
    button_id, op_id = button["button_id"], button["operation_id"]

    # Identity of the request as sent (the learned name), so a retry matches
    # even if a reviewer adds an alias in between.
    fingerprint = repository.request_hash(
        fields["manufacturer"], fields["device_type"], fields["model_number"],
        learned_button, canonical_code,
    )
    namespace = fields["namespace"]
    if namespace != GENERAL_NAMESPACE:
        # Same key + different namespace is a different request. GENERAL keeps
        # the original fingerprint, so stored outcomes of untagged learns match.
        import hashlib

        fingerprint = hashlib.sha256(f"{fingerprint}|namespace={namespace}".encode()).hexdigest()

    # The callers are the Flutter app (Cognito user) and, for now, controllers.
    # The app sends a device_id; the user id always comes from the token.
    is_user = request.identity.get("kind") == "user"
    device_id = fields.get("device_id") or (None if is_user else request.controller_id)
    if is_user and not device_id:
        raise errors.AppError("INVALID_REQUEST", "device_id is required",
                              details={"field": "device_id"})
    ownership = {"verified": None, "thing_name": None}
    if is_user:
        ownership = device_ownership.verify(request.actor, device_id)
    device_actor = request.controller_id if not is_user else device_id

    claimed = idempotency.claim(request.actor, ROUTE, idem_key, fingerprint)
    # #4: credentials are checked before any replay. Returning a stored outcome
    # to a revoked controller would let it keep collecting learned codes after
    # its subscription lapsed. The mutation is not re-run — only the right to
    # receive a response is re-established.
    if not is_user and config.VERIFY_CONTROLLER:
        registry.verify(request.controller_id)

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
        "button_name": button_id,
        "operation_id": op_id,
        "button_status": button["status"],
        "learned_button_name": learned_button,
        "legacy_code": button.get("legacy_code"),
        "namespace": namespace,
        "device_id": device_id,
        "submitted_by_user_id": request.actor if is_user else None,
        "device_verified": ownership["verified"],
    }

    def response_data(result):
        return {**base, "action": "SUBMITTED",
                "submission_id": result["submission_id"],
                "review_status": result["review_status"]}

    def completion(result):
        return {"status": 202, "code": "IR_CODE_SUBMITTED",
                "data": response_data(result), "target": target}

    # Learn never writes the master table: the code waits in the submissions
    # table until a reviewer approves it. The submission and the idempotency
    # completion are written in one transaction.
    idem_ctx = {"principal": request.actor, "route": ROUTE, "key": idem_key,
                "fingerprint": fingerprint}
    try:
        result = submissions.record(
            controller_id=device_actor,
            manufacturer=fields["manufacturer"],
            device_type=fields["device_type"],
            model_number=fields["model_number"],
            button_id=button_id,
            button_code=canonical_code,
            operation_id=op_id,
            namespace=namespace,
            learned_button_id=learned_button,
            button_status=button["status"],
            legacy_code=button.get("legacy_code"),
            submitted_by_user_id=request.actor if is_user else None,
            device_id=device_id,
            device_verified=ownership["verified"],
            device_thing_name=ownership["thing_name"],
            idem=idem_ctx,
            completion=completion,
        )
    except Exception:
        # Nothing was recorded; release the claim so a retry can succeed.
        idempotency.fail(request.actor, ROUTE, idem_key)
        raise

    audit.record("BUSINESS", "codes:learn", "SUBMITTED", actor=request.actor,
                 target=target, request_id=request.request_id,
                 details={"submission_id": result["submission_id"],
                          "review_status": result["review_status"],
                          "reopened": result["reopened"],
                          "submission_count": result["submission_count"]})
    metrics.emit("CodeSubmitted", 1, Route=ROUTE)
    applog.info("code submitted for review", request_id=request.request_id,
                submission_id=result["submission_id"], target=target,
                controller_id=request.controller_id,
                review_status=result["review_status"], reopened=result["reopened"],
                submission_count=result["submission_count"],
                controller_count=result["controller_count"])
    if not result.get("completion_recorded"):
        idempotency.complete(request.actor, ROUTE, idem_key, completion(result))

    return (response_data(result), "IR_CODE_SUBMITTED",
            "IR code received and awaiting review", 202)


handler = middleware.handle(_dispatch, permission="learn", route_class=ROUTE,
                            limit=config.RATE_LIMIT_LIMIT, burst=config.RATE_LIMIT_BURST)
