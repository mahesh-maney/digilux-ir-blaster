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
    retryable: bool = False
    retry_after_seconds: int | None = None


ERRORS: dict[str, ErrorSpec] = {
    # 4xx — client
    "INVALID_REQUEST": ErrorSpec(400, "Request is malformed or missing required fields"),
    "AUTHENTICATION_FAILED": ErrorSpec(401, "Authentication failed"),
    "ACCESS_DENIED": ErrorSpec(403, "Access denied"),
    "CONTROLLER_NOT_AUTHORIZED": ErrorSpec(403, "Controller is not authorized for this operation"),
    "REVIEWER_NOT_AUTHORIZED": ErrorSpec(403, "Your account is not permitted to review IR codes"),
    "IR_RESOURCE_NOT_FOUND": ErrorSpec(404, "Requested IR resource was not found"),
    "SUBMISSION_NOT_FOUND": ErrorSpec(404, "No IR code submission with this id"),
    "SUBMISSION_ALREADY_REVIEWED": ErrorSpec(409, "This submission has already been reviewed"),
    "MASTER_CODE_EXISTS": ErrorSpec(409, "A different master code already exists for this button"),
    "BUTTON_DECISION_REQUIRED": ErrorSpec(409, "This button is not in the dictionary; approve with "
                                               "button_id (an existing button) or new_button"),
    "BUTTON_ALREADY_EXISTS": ErrorSpec(409, "A button with this name is already in the dictionary"),
    "IR_CODE_CONFLICT": ErrorSpec(409, "A conflicting authoritative code already exists"),
    "IDEMPOTENCY_KEY_CONFLICT": ErrorSpec(409, "Idempotency-Key reused with a different payload"),
    "PAYLOAD_TOO_LARGE": ErrorSpec(413, "Request payload exceeds the permitted size"),
    "UNSUPPORTED_MEDIA_TYPE": ErrorSpec(415, "Content-Type must be application/json"),
    "INVALID_BUTTON_ID": ErrorSpec(422, "button_id is not in the permitted dictionary"),
    "INVALID_BUTTON_CODE": ErrorSpec(422, "button_code is malformed or unsupported"),
    # 429 — throttling (COM-10: Retry-After is mandatory here)
    "RATE_LIMIT_EXCEEDED": ErrorSpec(429, "Rate limit exceeded", retryable=True, retry_after_seconds=1),
    # 5xx — server
    "INTERNAL_SERVER_ERROR": ErrorSpec(500, "An internal error occurred"),
    "SERVICE_UNAVAILABLE": ErrorSpec(503, "Service temporarily unavailable", retryable=True, retry_after_seconds=5),
    "CONFIGURATION_ERROR": ErrorSpec(500, "Service is misconfigured"),
}


class AppError(Exception):
    """Raise this anywhere; the middleware converts it into the wire envelope."""

    def __init__(self, code: str, message: str | None = None, *, details=None,
                 retry_after_seconds: int | None = None):
        if code not in ERRORS:
            raise ValueError(f"Unknown error code: {code}")
        spec = ERRORS[code]
        super().__init__(message or spec.message)
        self.code = code
        self.message = message or spec.message
        self.status = spec.http_status
        self.retryable = spec.retryable
        self.details = details
        self.retry_after = (
            retry_after_seconds
            if retry_after_seconds is not None
            else spec.retry_after_seconds
        )
