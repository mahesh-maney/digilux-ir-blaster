"""Learn an IR code — the Flutter app (Cognito access token).

Entry: POST /api/v1/ir/codes/learn, `write` scope. Controllers never call
this route. The user id always comes from the access-token claim `sub`; the
app sends `device_id` as a separate, best-effort ownership claim.

Flow:
  1 authenticate      Cognito access token; user id = sub           (LRN-04)
  2 rate limiting     middleware, per identity and route class
  3 payload validation top-level fields only; button_code is opaque  (LRN-10/16/17)
  4 idempotency       durable, fingerprint-compared                 (LRN-05…08)
  5 dictionary        classify the learned button name: KNOWN or NEW_BUTTON.
                      Never refused: a reviewer corrects/adds at approval
  6 already approved  if the master has a code for model+button, ignore the
                      learn (no writes) and return 208 IR_CODE_ALREADY_APPROVED
  7 record            a submission for review, never the master table:
                      same user + model + button overwrites the row; a new
                      row for another user; a REJECTED row reopens to PENDING
  8 audit and metrics crystallised by the middleware and this handler
  9 status            middleware
"""
from ir_shared import (
    applog, audit, config, device_ownership, errors, idempotency, metrics,
    middleware, repository, submissions,
)
from ir_shared.validators import (
    GENERAL_NAMESPACE,
    validate_idempotency_key,
    validate_learn,
)

ROUTE = "learn"
ALREADY_APPROVED_CODE = "IR_CODE_ALREADY_APPROVED"
ALREADY_APPROVED_MESSAGE = (
    "This IR code has already been learned and approved. No changes were made."
)


def _dispatch(request):
    idem_key = validate_idempotency_key(request.header("Idempotency-Key"))

    fields = validate_learn(request.body)
    # A firmware endpoint code is the same device type as its name; the stored
    # row and the response carry the canonical name.
    fields["device_type"] = repository.canonical_device_type(fields["device_type"])
    learned_button = fields["button_id"]
    button_code = fields["button_code"]

    # operation_id comes from the authoritative table, not the seed module.
    from ir_shared import dictionary

    button = dictionary.classify(learned_button, fields["device_type"])
    button_id, op_id = button["button_id"], button["operation_id"]

    # Identity of the request as sent (the learned name), so a retry matches
    # even if a reviewer adds an alias in between. The whole button_code object
    # (metadata included) is part of the fingerprint.
    fingerprint = repository.request_hash(
        fields["manufacturer"], fields["device_type"], fields["model_number"],
        learned_button, button_code,
    )
    namespace = fields["namespace"]
    if namespace != GENERAL_NAMESPACE:
        # Same key + different namespace is a different request. GENERAL keeps
        # the original fingerprint, so stored outcomes of untagged learns match.
        import hashlib

        fingerprint = hashlib.sha256(f"{fingerprint}|namespace={namespace}".encode()).hexdigest()

    is_user = request.identity.get("kind") == "user"
    user_id = request.actor if is_user else request.controller_id
    device_id = fields.get("device_id") or (None if is_user else request.controller_id)
    if is_user and not device_id:
        raise errors.AppError("INVALID_REQUEST", "device_id is required",
                              details={"field": "device_id"})
    ownership = {"verified": None, "thing_name": None}
    if is_user:
        ownership = device_ownership.verify(request.actor, device_id)

    claimed = idempotency.claim(request.actor, ROUTE, idem_key, fingerprint)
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
        return (outcome.get("data"),
                outcome.get("code", "IR_CODE_UPDATED"),
                outcome.get("message") or "Idempotent replay of the original request",
                stored_status)

    target = "/".join((repository.normalize(fields["manufacturer"]),
                       repository.normalize(fields["device_type"]),
                       repository.normalize(fields["model_number"]),
                       repository.normalize(button_id)))

    already_approved_outcome = {
        "status": 208, "code": ALREADY_APPROVED_CODE, "data": None,
        "message": ALREADY_APPROVED_MESSAGE, "target": target,
    }

    def already_approved():
        idempotency.complete(request.actor, ROUTE, idem_key, already_approved_outcome)
        audit.record("BUSINESS", "codes:learn", "ALREADY_APPROVED",
                     actor=request.actor, target=target,
                     request_id=request.request_id)
        metrics.emit("CodeAlreadyApproved", 1, Route=ROUTE)
        applog.info("learn ignored: master already exists",
                    request_id=request.request_id, target=target,
                    user_id=user_id)
        return (None, ALREADY_APPROVED_CODE, ALREADY_APPROVED_MESSAGE, 208)

    # The master is the source of truth: once a code is approved for this
    # model+button, any later learn for it (any user, any namespace) is
    # ignored and the caller is told it already exists.
    if repository.get_code(fields["manufacturer"], fields["device_type"],
                           fields["model_number"], button_id):
        return already_approved()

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
        "submitted_by_user_id": user_id,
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
            user_id=user_id,
            manufacturer=fields["manufacturer"],
            device_type=fields["device_type"],
            model_number=fields["model_number"],
            button_id=button_id,
            button_code=button_code,
            operation_id=op_id,
            namespace=namespace,
            learned_button_id=learned_button,
            button_status=button["status"],
            legacy_code=button.get("legacy_code"),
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
    if result.get("already_approved"):
        return already_approved()

    audit.record("BUSINESS", "codes:learn", "SUBMITTED", actor=request.actor,
                 target=target, request_id=request.request_id,
                 details={"submission_id": result["submission_id"],
                          "review_status": result["review_status"],
                          "reopened": result["reopened"],
                          "submission_count": result["submission_count"],
                          "device_count": result["device_count"],
                          "manufacturer": fields["manufacturer"],
                          "device_type": fields["device_type"],
                          "model_number": fields["model_number"],
                          "button_name": button_id,
                          "learned_button_name": learned_button,
                          "namespace": namespace})
    metrics.emit("CodeSubmitted", 1, Route=ROUTE)
    applog.info("code submitted for review", request_id=request.request_id,
                submission_id=result["submission_id"], target=target,
                user_id=user_id,
                review_status=result["review_status"], reopened=result["reopened"],
                submission_count=result["submission_count"],
                device_count=result["device_count"])
    if not result.get("completion_recorded"):
        idempotency.complete(request.actor, ROUTE, idem_key, completion(result))

    return (response_data(result), "IR_CODE_SUBMITTED",
            "IR code received and awaiting review", 202)


handler = middleware.handle(_dispatch, permission="learn", route_class=ROUTE,
                            limit=config.RATE_LIMIT_LIMIT, burst=config.RATE_LIMIT_BURST)
