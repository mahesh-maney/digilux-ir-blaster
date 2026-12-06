"""Genuine, active controller verification (LRN-01, LRN-02).

A controller is accepted only if BOTH hold:

  1. IoT registry  — the thing exists, has at least one attached certificate
                     whose status is ACTIVE, and that certificate has a policy
                     bound to it.
  2. Entitlement   — digilux_controller_subscriptions has a row for the
                     controller with status ACTIVE and subscriptionExpiresAt in
                     the future.

Each failure maps to a distinct audit outcome so operations can tell a genuine
revocation from a provisioning mistake.

Caching: certificate/thing status is cached for CERT_CACHE_SECONDS (default 30)
because it changes rarely. Subscription status is NEVER cached — revocation
must take effect on the next request.
"""
import os
import time

import boto3
from botocore.exceptions import ClientError

from . import applog, errors

REGION = os.environ.get("AWS_REGION", "ap-south-1")
SUBSCRIPTIONS_TABLE = os.environ.get("SUBSCRIPTIONS_TABLE", "")
CONTROLLER_THING_TYPES = {
    t.strip()
    for t in os.environ.get(
        "CONTROLLER_THING_TYPES", "digilux-network-controller"
    ).split(",")
    if t.strip()
}
CERT_CACHE_SECONDS = int(os.environ.get("CERT_CACHE_SECONDS", "30"))

_iot = boto3.client("iot", region_name=REGION)
_ddb = boto3.resource("dynamodb", region_name=REGION)
_cert_cache: dict[str, tuple[float, str]] = {}


def _unauthorized(reason: str, **details):
    return errors.AppError(
        "CONTROLLER_NOT_AUTHORIZED",
        "Controller is not authorized to learn codes",
        details={"reason": reason, **details},
    )


def _cert_status(controller_id: str) -> str:
    """Return ACTIVE / INACTIVE / NOT_REGISTERED / NO_POLICY, with short cache."""
    cached = _cert_cache.get(controller_id)
    if cached and (time.time() - cached[0]) < CERT_CACHE_SECONDS:
        return cached[1]

    try:
        thing = _iot.describe_thing(thingName=controller_id)
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in ("ResourceNotFoundException", "InvalidRequestException"):
            status = "NOT_REGISTERED"
        else:
            raise errors.AppError("SERVICE_UNAVAILABLE", "IoT registry unavailable")
    else:
        status = _evaluate_thing(controller_id, thing)

    _cert_cache[controller_id] = (time.time(), status)
    return status


def _evaluate_thing(controller_id: str, thing: dict) -> str:
    thing_type = (thing.get("thingTypeName") or "").strip()
    if CONTROLLER_THING_TYPES and thing_type not in CONTROLLER_THING_TYPES and thing_type:
        return "WRONG_THING_TYPE"

    try:
        principals = _iot.list_thing_principals(thingName=controller_id).get("principals", [])
    except ClientError as exc:
        raise errors.AppError("SERVICE_UNAVAILABLE", "IoT registry unavailable") from exc

    if not principals:
        return "NO_CERTIFICATE"

    active_with_policy = False
    for arn in principals:
        cert_id = arn.rsplit("/", 1)[-1]
        try:
            cert = _iot.describe_certificate(certificateId=cert_id).get("certificateDescription", {})
        except ClientError:
            continue
        if cert.get("status") != "ACTIVE":
            continue
        try:
            policies = _iot.list_attached_policies(target=arn, recursive=True).get("policies", [])
        except ClientError:
            policies = []
        if policies:
            active_with_policy = True
            break

    return "ACTIVE" if active_with_policy else "CERT_INACTIVE"


def _subscription(controller_id: str) -> str:
    """Return ACTIVE / NOT_SUBSCRIBED / EXPIRED / SUSPENDED."""
    if not SUBSCRIPTIONS_TABLE:
        raise errors.AppError("CONFIGURATION_ERROR", "SUBSCRIPTIONS_TABLE is not set")
    try:
        item = _ddb.Table(SUBSCRIPTIONS_TABLE).get_item(
            Key={"controllerId": controller_id}, ConsistentRead=True
        ).get("Item")
    except ClientError:
        raise errors.AppError("SERVICE_UNAVAILABLE", "Subscription store unavailable")

    if not item:
        return "NOT_SUBSCRIBED"
    status = str(item.get("status", "")).upper()
    if status != "ACTIVE":
        return "SUSPENDED"
    expires = str(item.get("subscriptionExpiresAt", ""))
    if expires and expires <= time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()):
        return "EXPIRED"
    return "ACTIVE"


def verify(controller_id: str) -> dict:
    """Raise CONTROLLER_NOT_AUTHORIZED unless the controller is genuine and active."""
    cert = _cert_status(controller_id)
    if cert != "ACTIVE":
        applog.warn("controller registry check failed", controller=controller_id, reason=cert)
        raise _unauthorized(f"registry:{cert}", registry=cert)

    sub = _subscription(controller_id)
    if sub != "ACTIVE":
        applog.warn("controller entitlement check failed", controller=controller_id, reason=sub)
        raise _unauthorized(f"entitlement:{sub}", entitlement=sub)

    return {"controller": controller_id, "registry": cert, "entitlement": sub}
