"""Tamper-resistant, query-bound pagination tokens (CAT-02, CAT-03, CAT-04, CAT-10).

A token is `v1.<kid>.<payload>.<signature>`:

  payload   base64url JSON {"r": route, "q": query binding, "k": last key}
  signature HMAC-SHA256 over "v1|kid|route|query|lastkey" with a key held in
            Secrets Manager (never in environment variables)

Properties
- Tamper-resistant: any change to the payload invalidates the signature.
- Query-bound: the binding is a hash of the canonical query parameters, so a
  token issued for one manufacturer cannot be replayed against another.
- Route-bound: a token from /manifests is rejected on /models.
- Validated eagerly: a malformed or unsigned token is a 400, never silently
  ignored (CAT-04), and the decoded structure is checked before use (CAT-10).
"""
import base64
import hashlib
import hmac
import json
import os

import boto3

from . import applog, errors

VERSION = "v1"
_key_cache: dict[str, bytes] = {}
_secrets = boto3.client(
    "secretsmanager", region_name=os.environ.get("AWS_REGION", "ap-south-1")
)

# Parameters that identify the query, excluding paging controls themselves.
_BINDING_EXCLUDE = {"next_token", "limit"}


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _load_key(kid: str) -> bytes:
    if kid in _key_cache:
        return _key_cache[kid]
    secret_id = os.environ.get("PAGINATION_SECRET")
    if not secret_id:
        raise errors.AppError("CONFIGURATION_ERROR", "PAGINATION_SECRET is not set")
    try:
        payload = json.loads(
            _secrets.get_secret_value(SecretId=secret_id)["SecretString"]
        )
    except Exception as exc:  # noqa: BLE001 - never leak secret details
        applog.error("pagination key unavailable", error=type(exc).__name__)
        raise errors.AppError("SERVICE_UNAVAILABLE", "Pagination is unavailable") from exc
    if kid not in payload:
        raise errors.AppError("INVALID_REQUEST", "Pagination token is not recognized")
    # Keys are base64url, padded or not (the dev secret is unpadded, like the
    # encryption keys). Strict decoding of an unpadded key raised
    # binascii.Error, a 500 on every request that needed a next_token.
    try:
        key = _b64d(str(payload[kid]).strip())
    except (ValueError, TypeError) as exc:
        raise errors.AppError("CONFIGURATION_ERROR", "Pagination key is not base64") from exc
    if len(key) < 32:
        raise errors.AppError("CONFIGURATION_ERROR", "Pagination key is too short")
    _key_cache[kid] = key
    return key


def _binding(route: str, params: dict) -> str:
    significant = {
        k: str(v) for k, v in (params or {}).items()
        if k not in _BINDING_EXCLUDE and v is not None
    }
    canonical = json.dumps(significant, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{route}|{canonical}".encode("utf-8")).hexdigest()[:32]


def _sign(kid: str, route: str, binding: str, last_key: dict) -> str:
    message = "|".join((VERSION, kid, route, binding,
                        json.dumps(last_key, sort_keys=True, separators=(",", ":"))))
    return hmac.new(_load_key(kid), message.encode("utf-8"), hashlib.sha256).hexdigest()


def encode(route: str, params: dict, last_key: dict, kid: str | None = None) -> str:
    kid = kid or os.environ.get("PAGINATION_KEY_ID", "k1")
    binding = _binding(route, params)
    payload = _b64e(json.dumps(
        {"r": route, "q": binding, "k": last_key}, sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8"))
    return f"{VERSION}.{kid}.{payload}.{_sign(kid, route, binding, last_key)}"


def decode(token: str, route: str, params: dict) -> dict:
    """Return the validated last key, or raise INVALID_REQUEST."""
    if not token:
        return None
    if not isinstance(token, str) or len(token) > 2048:
        raise errors.AppError("INVALID_REQUEST", "next_token is malformed")

    parts = token.split(".")
    if len(parts) != 4 or parts[0] != VERSION:
        raise errors.AppError("INVALID_REQUEST", "next_token is malformed")
    _, kid, payload_b64, signature = parts

    try:
        payload = json.loads(_b64d(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise errors.AppError("INVALID_REQUEST", "next_token is malformed")

    if not isinstance(payload, dict):
        raise errors.AppError("INVALID_REQUEST", "next_token is malformed")

    # CAT-10: validate structure before touching anything derived from it.
    route_in_token = payload.get("r")
    binding = payload.get("q")
    last_key = payload.get("k")
    if not isinstance(route_in_token, str) or not isinstance(binding, str):
        raise errors.AppError("INVALID_REQUEST", "next_token is malformed")
    if not isinstance(last_key, dict):
        raise errors.AppError("INVALID_REQUEST", "next_token is malformed")
    if not last_key:
        raise errors.AppError("INVALID_REQUEST", "next_token is malformed")
    for key, value in last_key.items():
        if not isinstance(key, str):
            raise errors.AppError("INVALID_REQUEST", "next_token is malformed")
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            raise errors.AppError("INVALID_REQUEST", "next_token is malformed")

    expected = _sign(kid, route_in_token, binding, last_key)
    if not hmac.compare_digest(expected, signature):
        raise errors.AppError("INVALID_REQUEST", "next_token failed verification")

    # CAT-03: a valid token for the wrong route or query is not valid here.
    if route_in_token != route:
        raise errors.AppError("INVALID_REQUEST", "next_token is not valid for this endpoint")
    if binding != _binding(route, params):
        raise errors.AppError("INVALID_REQUEST", "next_token is not valid for these filters")

    return last_key
