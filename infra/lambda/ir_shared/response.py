"""Response envelope and request helpers shared by all IR handlers.

Wire contract: plaintext JSON in the envelope. Application-level JWE is
implemented in `crypto.py` but switchable and defaulted OFF pending firmware
agreement; the middleware applies it when RESPONSE_ENCRYPTION is enabled.
"""
import json
import os
import time
from decimal import Decimal

from . import errors

API_VERSION = os.environ.get("API_VERSION", "1.0")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class _JsonEncoder(json.JSONEncoder):
    """#17: DynamoDB returns Decimal for numbers, which json cannot serialise."""

    def default(self, obj):
        if isinstance(obj, Decimal):
            return int(obj) if obj == obj.to_integral_value() else float(obj)
        return super().default(obj)


def ok(data: dict, code: str, message: str, status: int = 200,
       request_id: str = "unknown") -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
            "X-Request-Id": request_id,
        },
        "body": json.dumps(
            {
                "success": True,
                "code": code,
                "message": message,
                "data": data,
                "error": None,
                "meta": {
                    "request_id": request_id,
                    "timestamp": _now(),
                    "api_version": API_VERSION,
                },
            },
            cls=_JsonEncoder,
        ),
    }


def error(status: int, code: str, message: str, request_id: str = "unknown",
          retryable: bool = False, details=None) -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
            "X-Request-Id": request_id,
        },
        "body": json.dumps(
            {
                "success": False,
                "code": code,
                "message": message,
                "data": None,
                "error": {
                    "error_code": code,
                    "message": message,
                    "retryable": retryable,
                    "details": details,
                },
                "meta": {
                    "request_id": request_id,
                    "timestamp": _now(),
                    "api_version": API_VERSION,
                },
            },
            cls=_JsonEncoder,
        ),
    }


def body(event: dict) -> dict:
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        import base64

        raw = base64.b64decode(raw).decode("utf-8")
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        raise errors.AppError("INVALID_REQUEST", "Malformed JSON body")
    if not isinstance(parsed, dict):
        raise errors.AppError("INVALID_REQUEST", "Body must be a JSON object")
    return parsed


def is_controller(event: dict) -> bool:
    """R3-20: only controllers may download codes.

    A user or admin token can read the catalog, but bulk code download is a
    controller operation: it is what a device does when it provisions. The
    controller group is the platform's own marker for a device identity.
    """
    claims = (event.get("requestContext", {}).get("authorizer", {}) or {}).get("claims") or {}
    groups = {g.strip() for g in (claims.get("cognito:groups") or "").split(",") if g.strip()}
    return "controller:learn" in groups or "controller" in groups


def query(event: dict) -> dict:
    return event.get("queryStringParameters") or {}


def claim(event: dict, key: str):
    """Read a value from the Cognito authorizer claims."""
    try:
        return event["requestContext"]["authorizer"]["claims"].get(key)
    except (KeyError, TypeError):
        return None


def request_id(event: dict) -> str:
    return event.get("requestContext", {}).get("requestId", "unknown")
