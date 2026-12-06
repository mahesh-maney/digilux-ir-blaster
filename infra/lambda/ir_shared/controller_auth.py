"""Controller authentication for the HTTPS API (AWS Signature Version 4).

How a controller calls IR:

  1. It presents its X.509 device certificate (mutual TLS) to the AWS IoT
     credentials provider:
         GET https://<credentials endpoint>/role-aliases/<CONTROLLER_ROLE_ALIAS>/credentials
     AWS IoT checks the certificate and returns short-lived AWS credentials for
     the IR controller role.
  2. It signs POST /api/v1/ir/codes/learn or /codes/download with them.
     API Gateway (AWS_IAM authorization) verifies the signature and that the
     role may invoke that route, then hands the verified caller to Lambda in
     requestContext.identity.

What this module proves, in order — every step fails closed:

  a. The caller assumed the IR controller role in this account. Any other IAM
     principal (a person, another service) is refused even if some policy lets
     it invoke the API.
  b. The session belongs to a device certificate. The credentials provider
     names the session after the certificate ID (64 hex characters); anything
     else is refused.
  c. That certificate is attached to a thing in the IoT registry. The thing is
     the controller id. If the certificate is attached to more than one thing,
     the caller must name one with the X-Controller-Id header, and it must be
     one of them.

Nothing in the request body can choose the identity. Entitlement (thing type,
certificate ACTIVE, subscription ACTIVE) is checked afterwards by
registry.verify on the learn path, exactly as before.
"""
import os
import re
import time

import boto3

from . import applog, errors

ROLE_NAME = os.environ.get("CONTROLLER_ROLE_NAME", "digilux-ir-controller-role")
_REGION = os.environ.get("AWS_REGION", "ap-south-1")
_CACHE_SECONDS = int(os.environ.get("CERT_CACHE_SECONDS", "30"))

_CERTIFICATE_ID = re.compile(r"^[0-9a-f]{64}$")
_CONTROLLER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_\-]{0,127}$")
_ASSUMED_ROLE = re.compile(
    r"^arn:aws:sts::(?P<account>\d{12}):assumed-role/(?P<role>[^/]+)/(?P<session>[^/]+)$")

_iot = boto3.client("iot", region_name=_REGION)
_things_cache: dict = {}
_ACCOUNT_ID = None


def _account_id() -> str:
    global _ACCOUNT_ID
    if _ACCOUNT_ID is None:
        _ACCOUNT_ID = os.environ.get("AWS_ACCOUNT_ID") or boto3.client(
            "sts", region_name=_REGION).get_caller_identity()["Account"]
    return _ACCOUNT_ID


def is_signed_request(event) -> bool:
    """True when API Gateway verified a SigV4 signature for this request."""
    ident = (event.get("requestContext") or {}).get("identity") or {}
    return bool(ident.get("userArn") or ident.get("caller"))


def _reject(reason: str, **details):
    applog.warn("controller authentication failed", reason=reason, **details)
    raise errors.AppError("AUTHENTICATION_FAILED",
                          details={"reason": reason, **details})


def _things_for(certificate_id: str) -> list:
    cached = _things_cache.get(certificate_id)
    if cached and time.time() - cached[0] < _CACHE_SECONDS:
        return cached[1]
    cert_arn = f"arn:aws:iot:{_REGION}:{_account_id()}:cert/{certificate_id}"
    things = []
    try:
        for page in _iot.get_paginator("list_principal_things").paginate(principal=cert_arn):
            things.extend(page.get("things", []))
    except _iot.exceptions.ResourceNotFoundException:
        things = []
    _things_cache[certificate_id] = (time.time(), things)
    return things


def _header(event, name: str):
    for key, value in (event.get("headers") or {}).items():
        if key.lower() == name.lower():
            return value
    return None


def authenticate(event) -> tuple:
    """Return (controller_id, certificate_id) for a verified controller, or raise."""
    ident = (event.get("requestContext") or {}).get("identity") or {}
    match = _ASSUMED_ROLE.match(ident.get("userArn") or "")
    if not match:
        _reject("caller is not an assumed role")
    if match["account"] != _account_id():
        _reject("caller is from another account")
    if match["role"] != ROLE_NAME:
        _reject("caller did not use the IR controller role", role=match["role"])

    certificate_id = match["session"].lower()
    if not _CERTIFICATE_ID.match(certificate_id):
        _reject("session is not a device certificate")

    things = _things_for(certificate_id)
    if not things:
        _reject("certificate is not attached to any controller",
                certificate=certificate_id[:12])

    requested = (_header(event, "X-Controller-Id") or "").strip()
    if requested:
        if not _CONTROLLER_ID.match(requested) or requested not in things:
            _reject("certificate is not attached to the requested controller",
                    certificate=certificate_id[:12])
        return requested, certificate_id
    if len(things) > 1:
        _reject("certificate is attached to several things; send X-Controller-Id",
                certificate=certificate_id[:12])
    return things[0], certificate_id
