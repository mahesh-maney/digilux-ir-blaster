"""Response envelope and request helpers shared by all IR handlers.

Wire contract: plain JSON in the envelope, protected in transit by TLS.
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


def _encoder():
    return _JsonEncoder


def measure_bytes(payload) -> int:
    """#3: exact serialised size using the response encoder."""
    return len(json.dumps(payload, cls=_JsonEncoder, separators=(",", ":")).encode("utf-8"))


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
