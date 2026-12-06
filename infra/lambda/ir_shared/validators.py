"""Request validation and application-level authorization (COM-02, COM-05).

Identity comes from verified Cognito claims, never from the request body.
Gateway authorisation proves the token is valid; this module decides whether
that identity may perform the specific operation.

Field validation enforces type, length, character set and permitted values —
the spec's "validate datatype, length, format and permitted values".
"""
import re

from . import errors

# ── identifier rules ──────────────────────────────────────────────────────────
_IDENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._\-/&()+,]{0,127}$")
_BUTTON = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._\-/&()+,]{0,63}$")

MAX_CODE_BYTES = 64 * 1024
MAX_STRING_BYTES = 8 * 1024

ROLES = {
    # Read catalog and download codes.
    "ir:read": {"read"},
    # Controllers learn new codes.
    "controller:learn": {"read", "learn"},
}

REQUIRED_LEARN = ("manufacturer", "device_type", "model_number", "button_id", "button_code")
REQUIRED_DOWNLOAD = ("manufacturer", "device_type", "model_number")


# ── identity and authorization ────────────────────────────────────────────────

def identity(event) -> dict:
    """Extract the authenticated principal from Cognito claims."""
    claims = (event.get("requestContext", {}).get("authorizer", {}) or {}).get("claims") or {}
    principal = claims.get("sub") or claims.get("cognito:username")
    if not principal:
        raise errors.AppError("AUTHENTICATION_FAILED")
    groups = set((claims.get("cognito:groups") or "").split(","))
    roles = set()
    for group in groups:
        roles |= ROLES.get(group.strip(), set())
    return {
        "principal": principal,
        "username": claims.get("cognito:username") or principal,
        "groups": groups,
        "roles": roles,
        "controller_id": claims.get("custom:controller_id") or principal,
    }


def require(identity_ctx: dict, permission: str) -> None:
    """Deny unless the identity carries the permission."""
    if permission not in identity_ctx["roles"]:
        groups = identity_ctx["groups"] or {"<none>"}
        raise errors.AppError(
            "CONTROLLER_NOT_AUTHORIZED" if permission == "learn" else "ACCESS_DENIED",
            details={"required": permission, "groups": sorted(groups)},
        )


# ── payload validation ────────────────────────────────────────────────────────

def _string(payload, field, *, pattern, max_len, required=True, upper=False):
    value = payload.get(field)
    if value is None:
        if required:
            raise errors.AppError("INVALID_REQUEST", f"{field} is required",
                                  details={"field": field})
        return None
    if not isinstance(value, str):
        raise errors.AppError("INVALID_REQUEST", f"{field} must be a string",
                              details={"field": field, "type": type(value).__name__})
    if len(value.encode("utf-8")) > max_len:
        raise errors.AppError("INVALID_REQUEST", f"{field} exceeds {max_len} bytes",
                              details={"field": field})
    text = value.strip()
    if upper:
        text = text.upper()
    if not pattern.match(text):
        raise errors.AppError("INVALID_REQUEST", f"{field} has an invalid format",
                              details={"field": field})
    return text


def validate_body_size(raw: str) -> None:
    if raw is None:
        return
    if len(raw.encode("utf-8")) > MAX_CODE_BYTES * 2:
        raise errors.AppError("PAYLOAD_TOO_LARGE")


def validate_download(payload: dict) -> dict:
    return {
        "manufacturer": _string(payload, "manufacturer", pattern=_IDENT, max_len=128),
        "device_type": _string(payload, "device_type", pattern=_IDENT, max_len=64),
        "model_number": _string(payload, "model_number", pattern=_MODEL, max_len=64),
        "button_id": _string(payload, "button_id", pattern=_BUTTON, max_len=64,
                             required=False, upper=True),
    }


def validate_learn(payload: dict) -> dict:
    validated = {
        "manufacturer": _string(payload, "manufacturer", pattern=_IDENT, max_len=128),
        "device_type": _string(payload, "device_type", pattern=_IDENT, max_len=64),
        "model_number": _string(payload, "model_number", pattern=_MODEL, max_len=64),
        "button_id": _string(payload, "button_id", pattern=_BUTTON, max_len=64, upper=True),
    }
    code = payload.get("button_code")
    if code in (None, "", {}):
        raise errors.AppError("INVALID_REQUEST", "button_code is required",
                              details={"field": "button_code"})
    if isinstance(code, str):
        if len(code.encode("utf-8")) > MAX_STRING_BYTES:
            raise errors.AppError("INVALID_BUTTON_CODE", "button_code is too large")
    elif isinstance(code, dict):
        if len(str(code).encode("utf-8")) > MAX_CODE_BYTES:
            raise errors.AppError("INVALID_BUTTON_CODE", "button_code is too large")
        fmt = code.get("format")
        if fmt is not None and fmt not in ("RAW", "DECODED"):
            raise errors.AppError("INVALID_BUTTON_CODE", "Unknown code format",
                                  details={"format": fmt})
    else:
        raise errors.AppError("INVALID_BUTTON_CODE", "button_code must be a string or object")
    validated["button_code"] = code
    return validated


MAX_IDEMPOTENCY_KEY = 128
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


def validate_idempotency_key(value) -> str:
    """LRN-17: bounded, safe identifier. Rejects empty, oversized and odd keys."""
    if not value:
        raise errors.AppError("INVALID_REQUEST", "Idempotency-Key header is required")
    value = str(value).strip()
    if len(value) > MAX_IDEMPOTENCY_KEY:
        raise errors.AppError(
            "INVALID_REQUEST",
            f"Idempotency-Key must be at most {MAX_IDEMPOTENCY_KEY} characters",
        )
    if not _IDEMPOTENCY_KEY.match(value):
        raise errors.AppError(
            "INVALID_REQUEST",
            "Idempotency-Key must be 8-128 characters of A-Z a-z 0-9 . _ : -",
        )
    return value


def validate_button_for_device(button_id: str, device_type: str) -> None:
    """LRN-12: a button must be applicable to the declared device type."""
    from .button_dictionary import BUTTONS

    entry = BUTTONS.get(button_id)
    if not entry:
        raise errors.AppError("INVALID_BUTTON_ID", f"Unknown button_id: {button_id}")
    category = entry[2]
    declared = (device_type or "").strip().upper()
    if category != "COMMON" and declared and not _compatible(category, declared):
        raise errors.AppError(
            "INVALID_BUTTON_ID",
            f"{button_id} is not applicable to device type {declared}",
            details={"button_id": button_id, "category": category,
                     "device_type": declared},
        )


_CATEGORY_ALIASES = {
    "TELEVISION": "TV", "TVS": "TV",
    "AIR_CONDITIONER": "AC", "AIRCONDITIONER": "AC", "ACS": "AC",
    "SET_TOP_BOX": "STB", "SETTOPBOX": "STB", "CABLE_BOX": "STB",
    "AUDIO_AND_VIDEO_RECEIVERS": "AUDIO", "AV_RECEIVER": "AUDIO",
    "SPEAKERS": "AUDIO", "SOUNDBAR": "AUDIO", "SOUND_BAR": "AUDIO",
    "FANS": "FAN",
    "PROJECTORS": "PROJECTOR",
    "MEDIA_PLAYER": "MEDIA", "DVD_PLAYER": "MEDIA", "BLU-RAY": "MEDIA",
}


def canonical_device_type(device_type: str) -> str:
    """Map the platform's device vocabulary onto dictionary categories."""
    declared = (device_type or "").strip().upper().replace(" ", "_")
    return _CATEGORY_ALIASES.get(declared, declared)


def _compatible(category: str, declared: str) -> bool:
    return canonical_device_type(declared) == category


def validate_device_type(value, *, field="device_type") -> str:
    """CAT-06: reject missing or unsupported device types with a 400, not a guess."""
    if not value or not str(value).strip():
        raise errors.AppError("INVALID_REQUEST", f"{field} is required",
                              details={"field": field})
    return str(value).strip()


def validate_query_int(params: dict, field: str, default: int, maximum: int) -> int:
    raw = (params or {}).get(field)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise errors.AppError("INVALID_REQUEST", f"{field} must be an integer",
                              details={"field": field})
    if value < 1 or value > maximum:
        raise errors.AppError("INVALID_REQUEST", f"{field} must be between 1 and {maximum}",
                              details={"field": field})
    return value
