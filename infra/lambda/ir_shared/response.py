"""Response envelope and request helpers shared by all IR handlers.

Wire contract: plain JSON in the envelope, protected in transit by TLS.

Every response carries exactly `success`, `code`, `message` and `data`.
There is no `error` object and no `meta` object: the error code is the
top-level `code`, error details are top-level `details` when present, and the
request id travels in the `X-Request-Id` header.
"""
import json
from decimal import Decimal

from . import errors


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
            },
            cls=_JsonEncoder,
        ),
    }


def error(status: int, code: str, message: str, request_id: str = "unknown",
          retryable: bool = False, details=None) -> dict:
    # The wire code and message are the standard ones for the code
    # (errors.ERRORS, e.g. DGIR204); caller-supplied text is internal only.
    wire_code = code
    if code in errors.ERRORS:
        message = errors.message_for(code)
        wire_code = errors.wire_code_for(code)
    payload = {
        "success": False,
        "code": wire_code,
        "message": message,
        "data": None,
    }
    if details is not None:
        payload["details"] = details
    if retryable:
        payload["retryable"] = True
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
            "X-Request-Id": request_id,
        },
        "body": json.dumps(payload, cls=_JsonEncoder),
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
