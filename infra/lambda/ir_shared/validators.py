"""Request validation and application-level authorization (COM-02, COM-05).

Identity comes from what API Gateway verified, never from the request body:
Cognito claims for the app, an AWS signature for a controller. Gateway
authorisation proves the credential is valid; this module decides whether that
identity may perform the specific operation.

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
#   user        any signed-in user of the platform pool (mobile app) -> read
#   reviewer    a user in the platform's existing reviewer group
#               (REVIEWER_GROUP, "admin" by default)          -> read + review
#   viewer      a user whose Cognito sub is in REVIEW_VIEWERS  -> read +
#               review:view (sees submissions, cannot approve or reject).
#               Matched on `sub`, never email: users can edit their email.
#   controller  a device proven by its IoT certificate (AWS-signed)  -> read+learn
# A user token can never learn or bulk-download, whatever groups it carries,
# and a controller can never review.
USER_PERMISSIONS = frozenset({"read", "learn"})
VIEWER_PERMISSIONS = frozenset({"read", "learn", "review:view"})
REVIEWER_PERMISSIONS = frozenset({"read", "learn", "review", "review:view"})
CONTROLLER_PERMISSIONS = frozenset({"read", "learn"})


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
    """Resolve the caller API Gateway verified.

    Cognito routes (the app) carry token claims; AWS_IAM routes (controllers)
    carry the signing principal. A route has exactly one authorizer, so the
    two never meet on one request.
    """
    claims = (event.get("requestContext", {}).get("authorizer", {}) or {}).get("claims") or {}
    if claims:
        return user_identity(claims)
    from . import controller_auth
    if controller_auth.is_signed_request(event):
        controller_id, certificate_id = controller_auth.authenticate(event)
        return controller_identity(controller_id, certificate_id)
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
        "controller_id": None,
    }


def controller_identity(controller_id: str, certificate_id: str) -> dict:
    """Identity for a controller whose certificate has already been verified."""
    return {
        "kind": "controller",
        "principal": controller_id,
        "username": controller_id,
        "roles": set(CONTROLLER_PERMISSIONS),
        "controller_id": controller_id,
        "certificate_id": certificate_id,
    }


def require(identity_ctx: dict, permission: str) -> None:
    """Deny unless the identity carries the permission."""
    if permission not in identity_ctx["roles"]:
        code = {"learn": "CONTROLLER_NOT_AUTHORIZED",
                "review": "REVIEWER_NOT_AUTHORIZED",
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
        "button_id": _button(payload, "button_id", required=False),
        "after_operation_id": _cursor(payload.get("after_operation_id")),
    }


def _cursor(value):
    """Optional download cursor: the last operation_id already received."""
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise errors.AppError("INVALID_REQUEST", "after_operation_id must be an integer",
                              details={"field": "after_operation_id"})
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise errors.AppError("INVALID_REQUEST", "after_operation_id must be an integer",
                              details={"field": "after_operation_id"})
    if not 0 <= number <= 65535:
        raise errors.AppError("INVALID_REQUEST", "after_operation_id must be 0-65535",
                              details={"field": "after_operation_id"})
    return number


def validate_learn(payload: dict) -> dict:
    from . import repository

    manufacturer_raw = payload.get("manufacturer")
    if isinstance(manufacturer_raw, int) and not isinstance(manufacturer_raw, bool):
        name = repository.manufacturer_name(manufacturer_raw)
        if name is None:
            raise errors.AppError("MANUFACTURER_NOT_FOUND",
                                  details={"field": "manufacturer",
                                           "manufacturer": manufacturer_raw})
        manufacturer = name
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
    if isinstance(button_raw, int) and not isinstance(button_raw, bool):
        from . import dictionary
        entry = dictionary.lookup_value(device_type, button_raw)
        if entry is None:
            raise errors.AppError("INVALID_BUTTON_ID", "Unknown button_id",
                                  details={"field": "button_id",
                                           "button_id": button_raw,
                                           "device_type": device_type})
        button_id = entry["button_id"]
    else:
        # Legacy name form kept for older clients/tests.
        button_id = _button(payload, "button_id")

    validated = {
        "manufacturer": manufacturer,
        "device_type": device_types.canonical(device_type),
        "model_number": _string(payload, "model_number", pattern=_MODEL, max_len=64),
        # Any name the controller learned; the dictionary check is the
        # reviewer's (see dictionary.classify).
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
    # #5: no static dictionary at runtime. Validation is delegated to the
    # authoritative table-backed lookup.
    from . import dictionary

    dictionary.resolve(button_id, device_type)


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
    button_id = _button(payload, "button_id", required=False)
    add_device_type = payload.get("add_device_type", False)
    if not isinstance(add_device_type, bool):
        raise errors.AppError("INVALID_REQUEST", "add_device_type must be a boolean",
                              details={"field": "add_device_type"})
    if add_device_type and not button_id:
        raise errors.AppError("INVALID_REQUEST", "add_device_type needs button_id",
                              details={"field": "add_device_type"})
    new_button = payload.get("new_button")
    if button_id and new_button is not None:
        raise errors.AppError("INVALID_REQUEST",
                              "Give button_id (an existing button) or new_button, not both",
                              details={"field": "new_button"})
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
            "namespace": validate_namespace(payload), "button_id": button_id,
            "add_device_type": add_device_type,
            "new_button": None if new_button is None else _new_button(new_button),
            "manufacturer": manufacturer, "device_type": device_type,
            "model_number": model_number}


def _new_button(value) -> dict:
    """{"button_id"?, "display_name", "device_types": [...]} for a button the
    reviewer adds. button_id defaults to the learned name."""
    if not isinstance(value, dict):
        raise errors.AppError("INVALID_REQUEST", "new_button must be an object",
                              details={"field": "new_button"})
    name = _button(value, "button_id", required=False)
    display = value.get("display_name")
    if not isinstance(display, str) or not display.strip() or len(display.strip()) > 64:
        raise errors.AppError("INVALID_REQUEST",
                              "new_button.display_name must be 1-64 characters",
                              details={"field": "new_button.display_name"})
    types = value.get("device_types")
    if not isinstance(types, list) or not types:
        raise errors.AppError("INVALID_REQUEST",
                              "new_button.device_types must be a non-empty list",
                              details={"field": "new_button.device_types"})
    clean = []
    for t in types:
        canon = device_types.canonical(t) if isinstance(t, str) else ""
        if not device_types.is_supported(canon):
            raise errors.AppError("DEVICE_TYPE_NOT_FOUND",
                                  details={"field": "new_button.device_types",
                                           "device_type": t})
        if canon not in clean:
            clean.append(canon)
    return {"button_id": name, "display_name": display.strip(), "device_types": sorted(clean)}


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
    for field in ("replace_master", "button_id", "new_button", "add_device_type"):
        if payload.get(field):
            raise errors.AppError("INVALID_REQUEST",
                                  f"{field} is not allowed in bulk; approve that "
                                  "submission on its own", details={"field": field})
    return {"action": action, "submission_ids": clean,
            "reason": None, "note": _review_text(payload, "note", False),
            "namespace": validate_namespace(payload)}
