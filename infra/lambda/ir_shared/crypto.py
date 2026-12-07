"""Application-level response encryption — JWE compact serialisation (COM-01).

Format
------
RFC 7516 compact serialisation is FIVE base64url segments:

    BASE64URL(protected) . BASE64URL(encrypted_key) . BASE64URL(iv)
      . BASE64URL(ciphertext) . BASE64URL(tag)

With `alg=dir` there is no wrapped key, so `encrypted_key` is the empty string —
the segment must still be present. Four segments is not a JWE and no standard
library will parse it.

Key binding (R3-03)
-------------------
A key is not usable for arbitrary recipients: the secrets payload maps an
authenticated controller identity to its own key. Encryption therefore requires
the caller's verified controller id, and fails closed when it is absent. The
key id (`kid`) is derived from that identity, so a controller cannot request
another controller's key material.

Key rotation and cache (R3-24)
------------------------------
Keys are cached with a TTL. A `kid` missing from the cache triggers a re-read,
which is how a rotated key becomes visible without a redeploy. The cache is
bounded so a rotating secret cannot grow it without limit.
"""
import base64
import json
import os
import secrets
import time

import boto3

from . import applog, config, errors

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # pragma: no cover - reported by require_available()
    AESGCM = None

ENC = "A256GCM"
ALG = "dir"
# #12: the maximum propagation delay for a key rotation or revocation.
KEY_CACHE_SECONDS = int(os.environ.get("ENCRYPTION_KEY_CACHE_SECONDS", "300"))
MAX_CACHE_ENTRIES = 512

_secrets = boto3.client(
    "secretsmanager", region_name=os.environ.get("AWS_REGION", "ap-south-1")
)
# kid -> (loaded_at, key bytes)
_cache: dict[str, tuple[float, bytes]] = {}


def assert_provisioned(controller_id: str) -> None:
    """#1: fail early if this identity has no encryption key provisioned.

    Checked at request admission, not at response time, so a misprovisioned
    controller is rejected before any state change.
    """
    payload = _secret_payload()
    kid = _resolve_kid(controller_id, payload)   # raises if unprovisioned
    key = _key_from(payload, kid)
    if len(key) != 32:
        raise errors.AppError("CONFIGURATION_ERROR", "Encryption key must be 32 bytes")
    _cache[kid] = (time.time(), key)


def require_available() -> None:
    """Fail fast when encryption is enforced but the dependency is missing."""
    if config.RESPONSE_ENCRYPTION != "off" and AESGCM is None:
        raise errors.AppError(
            "CONFIGURATION_ERROR",
            "cryptography is not packaged in this Lambda; response encryption "
            "cannot be enforced",
        )


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def kid_for(controller_id: str, version: int | None = None) -> str:
    """Recipient key id, bound to the verified identity and a key version.

    #1/#19: the identity is the *only* source of the kid. A client cannot
    influence which key encrypts its response, and including the version in the
    kid means a rotated key is a different kid — an old cached key is never
    silently reused for a new generation.
    """
    if not controller_id:
        raise errors.AppError(
            "AUTHENTICATION_FAILED",
            "An authenticated controller identity is required to encrypt a response",
        )
    verified = str(controller_id).strip()
    if not verified or len(verified) > 128 or "#" in verified:
        raise errors.AppError("AUTHENTICATION_FAILED", "Invalid controller identity")
    base = f"CTRL-{verified}"
    return base if version is None else f"{base}-V{version}"


def _resolve_kid(controller_id: str, payload: dict) -> str:
    """Pick the newest version proval for this identity (#19).

    Keys are stored as {"CTRL-<id>-V1": ..., "CTRL-<id>-V2": ...}. The highest
    version wins, so rotation is a new secret entry rather than an in-place
    overwrite, and a rollback is simply removing the newest entry.
    """
    keys = payload.get("keys") or payload
    base = kid_for(controller_id)
    versions = []
    for name in keys:
        if name == base:
            versions.append((0, name))
        elif name.startswith(base + "-V"):
            suffix = name[len(base) + 2:]
            if suffix.isdigit():
                versions.append((int(suffix), name))
    if not versions:
        raise errors.AppError(
            "AUTHENTICATION_FAILED", "No key is provisioned for this controller")
    return max(versions)[1]


def _secret_payload() -> dict:
    secret_id = os.environ.get("ENCRYPTION_KEY_SECRET")
    if not secret_id:
        raise errors.AppError("CONFIGURATION_ERROR", "ENCRYPTION_KEY_SECRET is not set")
    try:
        return json.loads(_secrets.get_secret_value(SecretId=secret_id)["SecretString"])
    except Exception as exc:  # noqa: BLE001
        applog.error("encryption key material unavailable", error=type(exc).__name__)
        raise errors.AppError("SERVICE_UNAVAILABLE", "Encryption is unavailable")


def _key_from(payload: dict, kid: str) -> bytes:
    keys = payload.get("keys") or payload
    if kid not in keys:
        raise errors.AppError("AUTHENTICATION_FAILED",
                              "No key is provisioned for this controller")
    entry = keys[kid]
    raw = entry.get("key") if isinstance(entry, dict) else entry
    key = _b64d(raw)
    if len(key) != 32:
        raise errors.AppError("CONFIGURATION_ERROR", "Encryption key must be 32 bytes")
    return key


def invalidate_key_cache(controller_id: str | None = None) -> None:
    """Drop cached key material so a rotation or revocation takes effect.

    Propagation bound: ENCRYPTION_KEY_CACHE_SECONDS (default 300s) is the
    maximum time a warm container can keep serving with a stale key. Targeted
    eviction makes an administrative revocation immediate for warm containers
    that receive the call.
    """
    if controller_id is None:
        _cache.clear()
        return
    base = kid_for(controller_id)
    for kid in [k for k in _cache if k == base or k.startswith(base + "-V")]:
        _cache.pop(kid, None)


def _load_key(kid: str) -> bytes:
    now = time.time()
    cached = _cache.get(kid)
    if cached and (now - cached[0]) < KEY_CACHE_SECONDS:
        return cached[1]

    secret_id = os.environ.get("ENCRYPTION_KEY_SECRET")
    if not secret_id:
        raise errors.AppError("CONFIGURATION_ERROR", "ENCRYPTION_KEY_SECRET is not set")
    try:
        payload = json.loads(
            _secrets.get_secret_value(SecretId=secret_id)["SecretString"]
        )
    except Exception as exc:  # noqa: BLE001 - never leak secret material
        applog.error("encryption key material unavailable", error=type(exc).__name__)
        raise errors.AppError("SERVICE_UNAVAILABLE", "Encryption is unavailable")

    keys = payload.get("keys") or payload  # accept both shapes
    if kid not in keys:
        raise errors.AppError("AUTHENTICATION_FAILED", "No key is provisioned for this controller")
    entry = keys[kid]
    raw = entry.get("key") if isinstance(entry, dict) else entry
    key = _b64d(raw)
    if len(key) != 32:
        raise errors.AppError("CONFIGURATION_ERROR", "Encryption key must be 32 bytes")

    if len(_cache) > MAX_CACHE_ENTRIES:
        _cache.clear()
    _cache[kid] = (now, key)
    return key


def encrypt(payload: dict, *, controller_id: str, request_id: str) -> str:
    """Return a five-segment JWE compact token."""
    if AESGCM is None:
        require_available()  # raises with a useful message
        raise errors.AppError("CONFIGURATION_ERROR", "cryptography is unavailable")

    # NB: the parameter is the RESPONSE payload. The key material is a separate
    # name — an earlier version assigned the secret payload over this variable
    # and encrypted the key material into the response body.
    secret_payload = _secret_payload()
    kid = _resolve_kid(controller_id, secret_payload)
    key = _key_from(secret_payload, kid)
    protected = _b64e(json.dumps(
        {"alg": ALG, "enc": ENC, "kid": kid, "request_id": request_id,
         "exp": int(time.time()) + 300},
        separators=(",", ":"),
    ).encode())

    iv = secrets.token_bytes(12)  # 96-bit, fresh per response
    sealed = AESGCM(key).encrypt(iv, json.dumps(payload).encode(), protected.encode())
    ciphertext, tag = sealed[:-16], sealed[-16:]

    segments = [protected, "", _b64e(iv), _b64e(ciphertext), _b64e(tag)]
    assert len(segments) == 5
    return ".".join(segments)


def maybe_encrypt(envelope: dict, *, controller_id: str | None,
                  request_id: str) -> dict:
    """Apply the configured mode. Never changes the HTTP status (R3-04).

    off      plaintext (development only)
    observe  encrypt when a recipient identity is known
    enforce  encrypt whenever an identity is known; if there is none, the body
             must carry no sensitive detail and the caller is told via headers

    Recipients are controllers only (keys are provisioned per controller).
    App users on the REST API have no controller id, so their responses are
    protected by TLS alone and marked `X-Encryption: unavailable`.
    """
    mode = config.RESPONSE_ENCRYPTION
    if mode == "off":
        return envelope

    target = controller_id or (envelope.get("_recipient") or None)
    if not target:
        if mode == "enforce":
            # Authentication failures and gateway errors have no trusted
            # recipient. Their bodies are already non-sensitive; mark them so
            # the exception is explicit rather than accidental.
            envelope = dict(envelope)
            envelope["headers"] = {**envelope.get("headers", {}),
                                   "X-Encryption": "unavailable"}
            return envelope
        return envelope

    try:
        body = json.loads(envelope["body"])
    except (KeyError, ValueError):
        return envelope

    out = dict(envelope)
    out["body"] = json.dumps({
        "version": "1",
        "format": "JWE_COMPACT",
        "payload": encrypt(body, controller_id=target, request_id=request_id),
    })
    out["headers"] = {**out.get("headers", {}),
                      "X-Encryption": "JWE",
                      "X-Encryption-Key-Id": kid_for(target)}
    return out
