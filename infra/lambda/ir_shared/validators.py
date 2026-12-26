"""Request validation and application-level authorization (COM-02, COM-05).

Identity comes from Cognito claims verified by API Gateway, never from the
request body. Gateway authorisation proves the credential is valid; this
module decides whether that identity may perform the specific operation.

Field validation enforces type, length, character set and permitted values —
the spec's "validate datatype, length, format and permitted values".
"""
import os
import re

from . import device_types, errors

# ── identifier rules ──────────────────────────────────────────────────────────
_IDENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._\-/&()+,]{0,127}$")
_BUTTON = re.compile(r"^[A-Z0-9][A-Z0-9_]{0,63}$")
_BUTTON_SEPARATORS = re.compile(r"[\s\-./]+")


def canonical_button(value: str) -> str:
    """Button names in one form: upper-case, separators as '_'.
    "power btn", "Power-Btn" and "POWER_BTN" are one name."""
    text = _BUTTON_SEPARATORS.sub("_", (value or "").strip().upper())
    return re.sub(r"_+", "_", text).strip("_")


def _button(payload, field, required=True):
    value = (payload or {}).get(field)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise errors.AppError("INVALID_REQUEST", f"{field} is required",
                              details={"field": field})
    name = canonical_button(value)
    if not _BUTTON.match(name):
        raise errors.AppError("INVALID_REQUEST",
                              f"{field} must be 1-64 characters of letters, digits, spaces, "
                              "'_', '-', '.' or '/'", details={"field": field})
    return name
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._\-/&()+,]{0,63}$")

# Code namespace: GENERAL (the default, every code that isn't tagged) or a
# custom tag set by the learn or approve request. Stored upper-case.
GENERAL_NAMESPACE = "GENERAL"
_NAMESPACE = re.compile(r"^[A-Z0-9][A-Z0-9_\-]{0,63}$")


def validate_namespace(payload: dict):
    """Optional `namespace`: None when absent or empty, else its upper-case form."""
    value = (payload or {}).get("namespace")
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or not _NAMESPACE.match(value.strip().upper()):
        raise errors.AppError("INVALID_REQUEST",
                              "namespace must be 1-64 characters of A-Z, 0-9, '_' or '-'",
                              details={"field": "namespace"})
    return value.strip().upper()

MAX_CODE_BYTES = 64 * 1024
MAX_STRING_BYTES = 8 * 1024

# Permissions by identity kind. IR creates no Cognito groups of its own:
#   user        any signed-in user of the platform pool (mobile app) -> read + learn
#   reviewer    a user in the platform's existing reviewer group
#               (REVIEWER_GROUP, "admin" by default)          -> read + review
#   viewer      a user whose Cognito sub is in REVIEW_VIEWERS  -> read +
#               review:view (sees submissions, cannot approve or reject).
#               Matched on `sub`, never email: users can edit their email.
# A user token is never a controller, whatever groups it carries.
USER_PERMISSIONS = frozenset({"read", "learn"})
VIEWER_PERMISSIONS = frozenset({"read", "learn", "review:view"})
REVIEWER_PERMISSIONS = frozenset({"read", "learn", "review", "review:view"})


def reviewer_group() -> str:
    return os.environ.get("REVIEWER_GROUP", "admin").strip()


def review_viewers() -> set:
    """Cognito subs allowed to view submissions read-only (REVIEW_VIEWERS)."""
    raw = os.environ.get("REVIEW_VIEWERS", "")
    return {s.strip().lower() for s in raw.split(",") if s.strip()}


def token_groups(claims: dict) -> set:
    """`cognito:groups` as API Gateway passes it: "a,b" from a REST API
    Cognito authorizer, "[a b]" from an HTTP API, or a list."""
    raw = claims.get("cognito:groups") or ""
    if isinstance(raw, (list, tuple)):
        return {str(g).strip() for g in raw if str(g).strip()}
    return {g for g in re.split(r"[\s,]+", str(raw).strip("[]")) if g}

# ── identity and authorization ────────────────────────────────────────────────

def identity(event) -> dict:
    """Resolve the Cognito user API Gateway verified on this request."""
    claims = (event.get("requestContext", {}).get("authorizer", {}) or {}).get("claims") or {}
    if claims:
        return user_identity(claims)
    raise errors.AppError("AUTHENTICATION_FAILED")


def user_identity(claims: dict) -> dict:
    """A signed-in user of the pool. The only group IR reads is the reviewer
    group; a user is never a controller, whatever groups the token carries.

    The Cognito methods declare OAuth scopes, so API Gateway validates the
    caller's *access* token. Its claims differ from an ID token's: `username`
    (not `cognito:username`), no `email` or other profile attributes. `sub`
    and `cognito:groups` are in both and are what authorization uses.
    """
    principal = (claims.get("sub") or claims.get("username")
                 or claims.get("cognito:username"))
    if not principal:
        raise errors.AppError("AUTHENTICATION_FAILED")
    reviewer = reviewer_group() in token_groups(claims) if reviewer_group() else False
    viewer = str(claims.get("sub") or "").lower() in review_viewers()
    roles = REVIEWER_PERMISSIONS if reviewer else VIEWER_PERMISSIONS if viewer else USER_PERMISSIONS
    return {
        "kind": "user",
        "principal": principal,
        "username": (claims.get("username") or claims.get("cognito:username")
                     or principal),
        "email": claims.get("email"),
        "roles": set(roles),
    }


def require(identity_ctx: dict, permission: str) -> None:
    """Deny unless the identity carries the permission."""
    if permission not in identity_ctx["roles"]:
        code = {"review": "REVIEWER_NOT_AUTHORIZED",
                "review:view": "REVIEWER_NOT_AUTHORIZED"}.get(permission, "ACCESS_DENIED")
        details = {"required": permission, "identity": identity_ctx.get("kind")}
        if permission in ("review", "review:view"):
            details["required_group"] = reviewer_group()
        raise errors.AppError(code, details=details)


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
        "manufacturer_id": validate_id(payload, "manufacturer"),
        "device_type_id": validate_id(payload, "device_type"),
        "model_number": _string(payload, "model_number", pattern=_MODEL, max_len=64),
        "button_id": validate_optional_int(payload, "button_id"),
        "button_name": _button(payload, "button_name", required=False),
        "after_button_id": validate_optional_int(payload, "after_button_id"),
    }


def validate_optional_int(payload: dict, field: str, maximum: int = 65535):
    """Optional non-negative integer request field (absent/empty -> None)."""
    value = (payload or {}).get(field)
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise errors.AppError("INVALID_REQUEST", f"{field} must be an integer",
                              details={"field": field})
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise errors.AppError("INVALID_REQUEST", f"{field} must be an integer",
                              details={"field": field})
    if not 0 <= number <= maximum:
        raise errors.AppError("INVALID_REQUEST", f"{field} must be 0-{maximum}",
                              details={"field": field})
    return number


def validate_learn(payload: dict) -> dict:
    from . import repository

    manufacturer_raw = payload.get("manufacturer")
    manufacturer_id = None
    if isinstance(manufacturer_raw, int) and not isinstance(manufacturer_raw, bool):
        name = repository.manufacturer_name(manufacturer_raw)
        if name is None:
            raise errors.AppError("MANUFACTURER_NOT_FOUND",
                                  details={"field": "manufacturer",
                                           "manufacturer": manufacturer_raw})
        manufacturer = name
        manufacturer_id = int(manufacturer_raw)
    else:
        manufacturer = _string(payload, "manufacturer", pattern=_IDENT, max_len=128)

    device_raw = payload.get("device_type")
    if isinstance(device_raw, int) and not isinstance(device_raw, bool):
        endpoint = device_raw
    elif isinstance(device_raw, str) and device_raw.strip().isdigit():
        endpoint = int(device_raw.strip())
    else:
        endpoint = None
    if endpoint is not None:
        device_type = device_types.from_endpoint_code(endpoint)
        if device_type is None:
            raise errors.AppError("DEVICE_TYPE_NOT_FOUND",
                                  details={"field": "device_type",
                                           "device_type": device_raw})
    else:
        device_type = _string(payload, "device_type", pattern=_IDENT, max_len=64)
        if not device_types.is_supported(device_type):
            raise errors.AppError("DEVICE_TYPE_NOT_FOUND",
                                  details={"field": "device_type",
                                           "device_type": device_type})

    button_raw = payload.get("button_id")
    button_name_raw = payload.get("button_name")
    if button_raw is not None and button_name_raw is not None:
        raise errors.AppError("INVALID_REQUEST",
                              "Give button_id (integer) or button_name (string), not both",
                              details={"field": "button_name"})
    if isinstance(button_raw, int) and not isinstance(button_raw, bool):
        from . import dictionary
        entry = dictionary.lookup_value(device_type, button_raw)
        if entry is None:
            raise errors.AppError("INVALID_BUTTON_ID", "Unknown button_id",
                                  details={"field": "button_id",
                                           "button_id": button_raw,
                                           "device_type": device_type})
        button_name = entry["button_name"]
        button_id = entry["button_id"]
    elif button_raw is not None:
        raise errors.AppError("INVALID_REQUEST",
                              "button_id must be an integer; use button_name for a learned name",
                              details={"field": "button_id"})
    else:
        from . import dictionary
        button_name = _button(payload, "button_name")
        resolved = dictionary.resolve(button_name, device_type)
        button_name, button_id = resolved["button_name"], resolved["button_id"]

    validated = {
        "manufacturer": manufacturer,
        "manufacturer_id": manufacturer_id,
        "device_type": device_types.canonical(device_type),
        "model_number": _string(payload, "model_number", pattern=_MODEL, max_len=64),
        "button_name": button_name,
        "button_id": button_id,
    }
    # button_code is vendor-defined and opaque: no format, hex, RAW/DECODED,
    # frequency, bit length or metadata validation. Only a JSON object is
    # required (the decode recipe travels inside it under `metadata`).
    code = payload.get("button_code")
    if not isinstance(code, dict) or not code:
        raise errors.AppError("INVALID_REQUEST", "button_code is required",
                              details={"field": "button_code"})
    validated["button_code"] = code
    validated["namespace"] = validate_namespace(payload) or GENERAL_NAMESPACE
    device_id = payload.get("device_id")
    if device_id is not None:
        if (not isinstance(device_id, str)
                or not re.match(r"^[A-Za-z0-9][A-Za-z0-9:_\-]{0,127}$", device_id.strip())):
            raise errors.AppError("INVALID_REQUEST", "device_id is invalid",
                                  details={"field": "device_id"})
        device_id = device_id.strip()
    validated["device_id"] = device_id
    return validated


MAX_IDEMPOTENCY_KEY = 128
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


def validate_idempotency_key(value) -> str | None:
    """LRN-17: optional bounded identifier. Absent/blank skips idempotency.
    A present key must be 8-128 characters of A-Z a-z 0-9 . _ : -."""
    if value is None or not str(value).strip():
        return None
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


def validate_button_for_device(button_name: str, device_type: str) -> None:
    """LRN-12: a button must be applicable to the declared device type."""
    # #5: no static dictionary at runtime. Validation is delegated to the
    # authoritative table-backed lookup.
    from . import dictionary

    dictionary.resolve(button_name, device_type)


def canonical_device_type(device_type: str) -> str:
    """Delegates to the single vocabulary (DIC-04)."""
    return device_types.canonical(device_type)


def validate_id(params: dict, field: str) -> int:
    """A required non-negative integer id (manufacturer id, endpoint code).

    Names are no longer accepted on the catalog/code read routes: the client
    gets ids from /manufacturers and /device-types and sends those.
    """
    raw = (params or {}).get(field)
    if raw is None or str(raw).strip() == "":
        raise errors.AppError("INVALID_REQUEST", f"{field} is required",
                              details={"field": field})
    if isinstance(raw, bool):
        raise errors.AppError("INVALID_REQUEST", f"{field} must be an integer",
                              details={"field": field})
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise errors.AppError("INVALID_REQUEST", f"{field} must be an integer",
                              details={"field": field})
    if value < 0:
        raise errors.AppError("INVALID_REQUEST", f"{field} must be a non-negative integer",
                              details={"field": field})
    return value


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


# ── review payloads ───────────────────────────────────────────────────────────
_SUBMISSION_ID = re.compile(r"^[0-9a-f]{32}$")
MAX_REVIEW_TEXT = 500


def validate_submission_id(value) -> str:
    text = str(value or "").strip().lower()
    if not _SUBMISSION_ID.match(text):
        raise errors.AppError("INVALID_REQUEST", "submission id is malformed",
                              details={"field": "submission_id"})
    return text


def _review_text(payload: dict, field: str, required: bool):
    value = (payload or {}).get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise errors.AppError("INVALID_REQUEST", f"{field} is required",
                                  details={"field": field})
        return None
    if not isinstance(value, str):
        raise errors.AppError("INVALID_REQUEST", f"{field} must be a string",
                              details={"field": field})
    value = value.strip()
    if len(value) > MAX_REVIEW_TEXT:
        raise errors.AppError("INVALID_REQUEST",
                              f"{field} must be at most {MAX_REVIEW_TEXT} characters",
                              details={"field": field})
    return value


def validate_approve(payload: dict) -> dict:
    replace = (payload or {}).get("replace_master", False)
    if not isinstance(replace, bool):
        raise errors.AppError("INVALID_REQUEST", "replace_master must be true or false",
                              details={"field": "replace_master"})
    payload = payload or {}
    for unsupported in ("new_button", "add_device_type"):
        if payload.get(unsupported) is not None:
            raise errors.AppError("INVALID_REQUEST",
                                  f"{unsupported} is not supported: the button dictionary is "
                                  "fixed to the 232-button mapping",
                                  details={"field": unsupported})
    button_name = _button(payload, "button_name", required=False)
    manufacturer = _string(payload, "manufacturer", pattern=_IDENT, max_len=128,
                           required=False)
    device_type = _string(payload, "device_type", pattern=_IDENT, max_len=64,
                          required=False)
    if device_type is not None:
        device_type = device_types.canonical(device_type)
        if not device_types.is_supported(device_type):
            raise errors.AppError("DEVICE_TYPE_NOT_FOUND",
                                  details={"field": "device_type",
                                           "device_type": device_type})
    model_number = _string(payload, "model_number", pattern=_MODEL, max_len=64,
                           required=False)
    return {"note": _review_text(payload, "note", False), "replace_master": replace,
            "namespace": validate_namespace(payload), "button_name": button_name,
            "manufacturer": manufacturer, "device_type": device_type,
            "model_number": model_number}


def validate_reject(payload: dict) -> dict:
    return {"reason": _review_text(payload, "reason", True)}


def validate_bulk(payload: dict, max_ids: int) -> dict:
    """Bulk review body: an action, 1..max_ids unique submission ids, and the
    reason (reject, required) or note (approve, optional) for the whole batch."""
    payload = payload or {}
    action = str(payload.get("action") or "").strip().lower()
    if action not in ("approve", "reject"):
        raise errors.AppError("INVALID_REQUEST", "action must be approve or reject",
                              details={"field": "action"})
    ids = payload.get("submission_ids")
    if not isinstance(ids, list) or not ids:
        raise errors.AppError("INVALID_REQUEST", "submission_ids must be a non-empty list",
                              details={"field": "submission_ids"})
    if len(ids) > max_ids:
        raise errors.AppError("INVALID_REQUEST",
                              f"at most {max_ids} submission_ids per request",
                              details={"field": "submission_ids", "max": max_ids})
    clean = []
    for value in ids:
        sid = validate_submission_id(value)
        if sid not in clean:
            clean.append(sid)
    if action == "reject":
        return {"action": action, "submission_ids": clean,
                "reason": _review_text(payload, "reason", True), "note": None,
                "namespace": None}
    for field in ("replace_master", "button_name", "new_button", "add_device_type"):
        if payload.get(field):
            raise errors.AppError("INVALID_REQUEST",
                                  f"{field} is not allowed in bulk; approve that "
                                  "submission on its own", details={"field": field})
    return {"action": action, "submission_ids": clean,
            "reason": None, "note": _review_text(payload, "note", False),
            "namespace": validate_namespace(payload)}
