"""The learned IR code payload (`button_code`) is stored as sent.

Vendors ship codes in different shapes — some encoded, some decoded, with the
decode mechanism travelling inside `button_code.metadata`. Structure, hex,
format, frequency, bit length and metadata are therefore vendor-defined and are
not validated. The only requirement is a non-empty JSON object.

The whole object (all fields, metadata included) is the code's identity:
`code_hash` and the idempotency fingerprint hash this canonical form.
"""
from . import errors


def validate(code) -> dict:
    """Require a non-empty JSON object; return it unchanged."""
    if not isinstance(code, dict) or not code:
        raise errors.AppError(
            "INVALID_REQUEST", "button_code must be a non-empty object",
            details={"field": "button_code"},
        )
    return code


def identity_code(button_code):
    """Every field of the object, metadata included, is part of the identity."""
    return button_code
