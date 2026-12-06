"""Controller entry point over MQTT (IoT Core rule -> this Lambda).

Controllers talk to the cloud only over MQTT, authenticated by their X.509
certificate. The IR operations a controller performs arrive here:

    controllers/{controllerId}/ir/learn/request   -> learn a code
    controllers/{controllerId}/ir/codes/request   -> download a model's codes

and the outcome is published to the matching `.../response` topic.

Rule SQL (see stacks/lambda_stack.py):

    SELECT encode(*, 'base64') AS payload_b64,
           topic(2) AS controller_id, topic(4) AS operation,
           principal() AS principal, clientid() AS client_id,
           timestamp() AS received_at
    FROM 'controllers/+/ir/+/request'

The payload is base64-wrapped so nothing the device sends can collide with or
overwrite the fields the rule adds.

Identity: the controller id in the topic is a *claim*, not a proof — the
platform's device policy currently lets any certificate publish to any topic.
The proof is `principal()`, the id of the certificate that actually sent the
message. The request is processed only if that certificate is attached to the
thing named in the topic. A mismatch is audited and dropped without a reply, so
this function cannot be used to push messages at another controller.

Request payload (JSON):
    {"request_id": "<8-128 chars, also the idempotency key>", ...operation fields}

Response payload (JSON, on controllers/{id}/ir/{operation}/response):
    {"request_id", "operation", "status": <HTTP-style code>,
     "response": <the same envelope the REST API returns; JWE when enabled>}
"""
import base64
import binascii
import json
import os
import re
import time
import uuid

import boto3

from ir_shared import applog, audit, errors, metrics, middleware, response, validators

TOPIC_ROOT = "controllers"
RESPONSE_TOPIC = TOPIC_ROOT + "/{controller_id}/ir/{operation}/response"
# AWS IoT's hard limit for a single message.
MQTT_MESSAGE_LIMIT = 128 * 1024

_CONTROLLER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_\-]{0,127}$")
_CERTIFICATE_ID = re.compile(r"^[0-9a-f]{64}$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:\-]{8,128}$")

_REGION = os.environ.get("AWS_REGION", "ap-south-1")
_iot = boto3.client("iot", region_name=_REGION)
_iot_data = None


def _operations():
    """Operation name -> (dispatch function, permission, route class, limit, burst).

    Imported lazily so each handler module's configuration is read once, at the
    same point the REST entry points read it.
    """
    from codes.handler import _dispatch as codes_dispatch
    from learn.handler import _dispatch as learn_dispatch

    return {
        "learn": (learn_dispatch, "learn", "learn", 10, 20),
        "codes": (codes_dispatch, "read", "codes", 20, 40),
    }


def _publisher():
    """iot-data client bound to this account's ATS data endpoint (cached)."""
    global _iot_data
    if _iot_data is None:
        endpoint = os.environ.get("IOT_DATA_ENDPOINT") or _iot.describe_endpoint(
            endpointType="iot:Data-ATS")["endpointAddress"]
        _iot_data = boto3.client("iot-data", region_name=_REGION,
                                 endpoint_url=f"https://{endpoint}")
    return _iot_data


# ── identity ──────────────────────────────────────────────────────────────────

class IdentityRejected(Exception):
    """The sender could not be proven to be the controller named in the topic."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def verify_sender(controller_id: str, principal: str) -> str:
    """Prove the sending certificate belongs to `controller_id`.

    Returns the certificate id. Raises IdentityRejected otherwise. Certificate
    status, policy and subscription are checked later by registry.verify, on
    the same path the learn handler already uses.
    """
    if not controller_id or not _CONTROLLER_ID.match(controller_id):
        raise IdentityRejected("invalid controller id in topic")
    certificate_id = (principal or "").strip().lower()
    if not _CERTIFICATE_ID.match(certificate_id):
        # IAM users, Cognito identities and the console test client are not
        # controllers, whatever topic they publish to.
        raise IdentityRejected("sender is not authenticated by a device certificate")

    cert_arn = f"arn:aws:iot:{_REGION}:{_account_id()}:cert/{certificate_id}"
    things = []
    try:
        for page in _iot.get_paginator("list_principal_things").paginate(principal=cert_arn):
            things.extend(page.get("things", []))
    except _iot.exceptions.ResourceNotFoundException:
        raise IdentityRejected("certificate is not registered")
    if controller_id not in things:
        raise IdentityRejected("certificate is not attached to the controller in the topic")
    return certificate_id


_ACCOUNT_ID = None


def _account_id() -> str:
    global _ACCOUNT_ID
    if _ACCOUNT_ID is None:
        _ACCOUNT_ID = os.environ.get("AWS_ACCOUNT_ID") or boto3.client(
            "sts", region_name=_REGION).get_caller_identity()["Account"]
    return _ACCOUNT_ID


# ── request decoding ──────────────────────────────────────────────────────────

def _decode_payload(event: dict) -> dict:
    raw = event.get("payload_b64")
    if not raw:
        raise errors.AppError("INVALID_REQUEST", "Empty message")
    if len(raw) > (MQTT_MESSAGE_LIMIT * 4) // 3 + 4:
        raise errors.AppError("PAYLOAD_TOO_LARGE")
    try:
        text = base64.b64decode(raw, validate=True).decode("utf-8")
        payload = json.loads(text)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise errors.AppError("INVALID_REQUEST", "Message must be a JSON object")
    if not isinstance(payload, dict):
        raise errors.AppError("INVALID_REQUEST", "Message must be a JSON object")
    return payload


def _request_id(payload: dict) -> str:
    value = payload.get("request_id")
    if not isinstance(value, str) or not _REQUEST_ID.match(value.strip()):
        raise errors.AppError(
            "INVALID_REQUEST",
            "request_id is required: 8-128 characters of A-Z a-z 0-9 . _ : -",
            details={"field": "request_id"})
    return value.strip()


def _as_http_event(controller_id: str, operation: str, request_id: str,
                   payload: dict) -> dict:
    """Present the MQTT request in the shape the shared handlers consume.

    Only transport fields are mapped. Identity is NOT carried here; it is
    supplied separately by the verified resolver passed to the middleware.
    """
    body = {k: v for k, v in payload.items() if k != "request_id"}
    return {
        "httpMethod": "POST",
        "path": f"mqtt:{TOPIC_ROOT}/{controller_id}/ir/{operation}/request",
        "headers": {"Content-Type": "application/json",
                    "Idempotency-Key": request_id},
        "body": json.dumps(body),
        "requestContext": {"requestId": request_id},
    }


# ── reply ─────────────────────────────────────────────────────────────────────

def _publish(controller_id: str, operation: str, request_id: str, envelope: dict):
    status = envelope.get("statusCode", 500)
    try:
        inner = json.loads(envelope.get("body") or "{}")
    except ValueError:
        inner = {"success": False, "code": "INTERNAL_SERVER_ERROR"}
    message = json.dumps({"request_id": request_id, "operation": operation,
                          "status": status, "response": inner},
                         separators=(",", ":"))
    if len(message.encode("utf-8")) > MQTT_MESSAGE_LIMIT:
        # Never truncate: replace with an explicit, small error.
        metrics.emit("ResponseTooLarge", 1, Route=f"mqtt-{operation}")
        too_big = response.error(413, "PAYLOAD_TOO_LARGE",
                                 "Response exceeds the MQTT message size", request_id)
        status = 413
        message = json.dumps({"request_id": request_id, "operation": operation,
                              "status": 413,
                              "response": json.loads(too_big["body"])},
                             separators=(",", ":"))
    topic = RESPONSE_TOPIC.format(controller_id=controller_id, operation=operation)
    _publisher().publish(topic=topic, qos=1, payload=message.encode("utf-8"))
    applog.info("mqtt response published", request_id=request_id,
                operation=operation, status=status,
                bytes=len(message.encode("utf-8")))
    return status


def _error_envelope(exc: errors.AppError, request_id: str) -> dict:
    return response.error(exc.status, exc.code, exc.message, request_id,
                          retryable=exc.retryable, details=exc.details)


# ── entry point ───────────────────────────────────────────────────────────────

def handler(event, context):
    started = time.time()
    controller_id = str(event.get("controller_id") or "")
    operation = str(event.get("operation") or "")
    trace_id = str(uuid.uuid4())

    # 1. Prove the sender. Failures are dropped without a reply.
    try:
        certificate_id = verify_sender(controller_id, str(event.get("principal") or ""))
    except IdentityRejected as exc:
        applog.warn("mqtt sender rejected", trace_id=trace_id,
                    topic_controller=controller_id[:128], reason=exc.reason)
        metrics.emit("AuthDenied", 1, Route="mqtt")
        audit.record("SECURITY", "mqtt:identity", "IDENTITY_REJECTED",
                     actor=str(event.get("principal") or "unknown")[:128],
                     target=controller_id[:128] or "unknown", request_id=trace_id,
                     details={"reason": exc.reason,
                              "client_id": str(event.get("client_id") or "")[:128]})
        return {"published": False, "reason": exc.reason}

    identity = validators.controller_identity(controller_id, certificate_id)

    # 2. Decode the message. From here on the sender is proven, so every
    #    outcome — including malformed input — gets a reply on its own topic.
    request_id = trace_id
    try:
        payload = _decode_payload(event)
        request_id = _request_id(payload)
        if operation not in _operations():
            raise errors.AppError("IR_RESOURCE_NOT_FOUND",
                                  f"Unknown IR operation '{operation[:32]}'",
                                  details={"supported": sorted(_operations())})
    except errors.AppError as exc:
        metrics.emit("ValidationFailed", 1, Route="mqtt")
        status = _publish(controller_id, operation or "unknown", request_id,
                          _error_envelope(exc, request_id))
        return {"published": True, "status": status}

    # 3. Run the shared handler: validation, controller registry and
    #    subscription checks, rate limiting, idempotency, audit, encryption.
    dispatch, permission, route_class, limit, burst = _operations()[operation]
    wrapped = middleware.handle(dispatch, permission=permission,
                                route_class=route_class, limit=limit, burst=burst,
                                identity_fn=lambda _event: identity)
    envelope = wrapped(_as_http_event(controller_id, operation, request_id, payload),
                       context)

    status = _publish(controller_id, operation, request_id, envelope)
    metrics.emit("LatencyMs", int((time.time() - started) * 1000),
                 Route=f"mqtt-{operation}")
    return {"published": True, "status": status}
