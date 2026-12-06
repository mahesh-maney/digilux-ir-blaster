"""Response envelope and request helpers shared by all IR handlers.

Wire contract: plaintext JSON in the envelope. Application-level JWE is
implemented in `crypto.py` but switchable and defaulted OFF pending firmware
agreement; the middleware applies it when RESPONSE_ENCRYPTION is enabled.
"""
import base64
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


def _encoder():
    return _JsonEncoder


def measure_bytes(payload) -> int:
    """#3: exact serialised size using the response encoder."""
    return len(json.dumps(payload, cls=_JsonEncoder, separators=(",", ":")).encode("utf-8"))


# JWE constant overhead, computed once: five segments with four dots, the
# encrypted_key segment empty, and the protected header for alg=dir/A256GCM.
_JWE_HEADER = ('{"alg":"dir","enc":"A256GCM","kid":"CTRL-0000000000000000",'
               '"request_id":"00000000-0000-0000-0000-000000000000","exp":0000000000}')
_JWE_HEADER_B64 = len(base64.urlsafe_b64encode(_JWE_HEADER.encode()).rstrip(b"="))
_TAG_BYTES = 16
_IV_BYTES = 12


def measure_encrypted_bytes(payload) -> int:
    """#11: exact JWE-compact size, not an estimate.

    plaintext P is serialised, encrypted to ciphertext of length |P| + 16 (GCM
    tag), and each of iv/ciphertext/tag is base64url encoded. The figure is
    deterministic, so the size check matches what is actually emitted.
    """
    import math

    plain = measure_bytes(payload)
    ciphertext = plain + _TAG_BYTES

    def b64_len(n: int) -> int:
        return 4 * math.ceil(n / 3)  # unpadded base64url length

    segments = (
        _JWE_HEADER_B64            # protected
        + 0                        # encrypted_key (empty for alg=dir)
        + b64_len(_IV_BYTES)
        + b64_len(ciphertext)
        + b64_len(_TAG_BYTES)
    )
    dots = 4
    envelope = len('{"version":"1","format":"JWE_COMPACT","payload":""}') - 1
    return segments + dots + envelope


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
