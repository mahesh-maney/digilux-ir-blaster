"""Centralised error dictionary and application exception (COM-04, COM-09, COM-10).

One registry maps an application error code to its HTTP status, default
message, whether it is retryable, and whether a Retry-After header applies.
Handlers raise AppError; the shared middleware renders the envelope.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class ErrorSpec:
    http_status: int
    message: str
    wire_code: str
    retryable: bool = False
    retry_after_seconds: int | None = None


ERRORS: dict[str, ErrorSpec] = {
    # 4xx — client
    "INVALID_REQUEST": ErrorSpec(400, "Request is malformed or missing required fields", wire_code="DGIR001"),
    "AUTHENTICATION_FAILED": ErrorSpec(401, "Authentication failed", wire_code="DGIR101"),
    "ACCESS_DENIED": ErrorSpec(403, "Access denied", wire_code="DGIR104"),
    "CONTROLLER_NOT_AUTHORIZED": ErrorSpec(403, "Controller is not authorized for this operation", wire_code="DGIR103"),
    "REVIEWER_NOT_AUTHORIZED": ErrorSpec(403, "Your account is not permitted to review IR codes", wire_code="DGIR102"),
    "IR_RESOURCE_NOT_FOUND": ErrorSpec(404, "Requested IR resource was not found", wire_code="DGIR201"),
    "SUBMISSION_NOT_FOUND": ErrorSpec(404, "No IR code submission with this id", wire_code="DGIR202"),
    "SUBMISSION_ALREADY_REVIEWED": ErrorSpec(409, "This submission has already been reviewed", wire_code="DGIR203"),
    "MASTER_CODE_EXISTS": ErrorSpec(409, "A different master code already exists for this button", wire_code="DGIR204"),
    "BUTTON_DECISION_REQUIRED": ErrorSpec(409, "This button is not in the dictionary; approve with "
                                               "button_id (an existing button) or new_button",
                                          wire_code="DGIR205"),
    "BUTTON_ALREADY_EXISTS": ErrorSpec(409, "A button with this name is already in the dictionary", wire_code="DGIR206"),
    "IR_CODE_CONFLICT": ErrorSpec(409, "A conflicting authoritative code already exists", wire_code="DGIR207"),
    "IDEMPOTENCY_KEY_CONFLICT": ErrorSpec(409, "Idempotency-Key reused with a different payload", wire_code="DGIR208"),
    "PAYLOAD_TOO_LARGE": ErrorSpec(413, "Request payload exceeds the permitted size", wire_code="DGIR004"),
    "UNSUPPORTED_MEDIA_TYPE": ErrorSpec(415, "Content-Type must be application/json", wire_code="DGIR005"),
    "INVALID_BUTTON_ID": ErrorSpec(422, "button_id is not in the permitted dictionary", wire_code="DGIR003"),
    "INVALID_BUTTON_CODE": ErrorSpec(422, "button_code is malformed or unsupported", wire_code="DGIR002"),
    # A device type outside the fixed vocabulary. Its own code so the message
    # can say what actually went wrong instead of the generic DGIR001 text.
    "DEVICE_TYPE_NOT_FOUND": ErrorSpec(400, "This device type is not found", wire_code="DGIR006"),
    "MANUFACTURER_NOT_FOUND": ErrorSpec(400, "This manufacturer is not found", wire_code="DGIR007"),
    # 429 — throttling (COM-10: Retry-After is mandatory here)
    "RATE_LIMIT_EXCEEDED": ErrorSpec(429, "Rate limit exceeded", wire_code="DGIR401", retryable=True, retry_after_seconds=1),
    # 5xx — server
    "INTERNAL_SERVER_ERROR": ErrorSpec(500, "An internal error occurred", wire_code="DGIR501"),
    "SERVICE_UNAVAILABLE": ErrorSpec(503, "Service temporarily unavailable", wire_code="DGIR503", retryable=True, retry_after_seconds=5),
    "CONFIGURATION_ERROR": ErrorSpec(500, "Service is misconfigured", wire_code="DGIR502"),
}


class AppError(Exception):
    """Raise this anywhere; the middleware converts it into the wire envelope.

    `ERRORS` is the single mapping code -> (HTTP status, message, retryable,
    Retry-After). The wire `message` always comes from that mapping; a message
    passed here is kept for logs only, never sent to the client.
    """

    def __init__(self, code: str, message: str | None = None, *, details=None,
                 retry_after_seconds: int | None = None):
        if code not in ERRORS:
            raise ValueError(f"Unknown error code: {code}")
        spec = ERRORS[code]
        super().__init__(message or spec.message)
        self.code = code
        # Internal context for logs; the response renderer uses the mapping.
        self.detail_message = message
        self.message = spec.message
        # The client-facing code, e.g. "DGIR204" for MASTER_CODE_EXISTS.
        self.wire_code = spec.wire_code
        self.status = spec.http_status
        self.retryable = spec.retryable
        self.details = details
        self.retry_after = (
            retry_after_seconds
            if retry_after_seconds is not None
            else spec.retry_after_seconds
        )


def message_for(code: str) -> str:
    """The standard, client-facing message for an error code."""
    spec = ERRORS.get(code)
    return spec.message if spec else "An unexpected error occurred"


def wire_code_for(code: str) -> str:
    """The client-facing code for an internal error symbol."""
    spec = ERRORS.get(code)
    return spec.wire_code if spec else code
