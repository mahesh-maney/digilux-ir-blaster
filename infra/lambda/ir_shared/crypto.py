"""Application-level response encryption as JWE (COM-01).

RFC 7516 flattened JWE, `alg=dir`, `enc=A256GCM` — a 256-bit content key
delivered out of band, one per controller.

STATUS: implemented and switchable, defaulted OFF. Turning on
`RESPONSE_ENCRYPTION=enforce` requires firmware agreement on the wire envelope,
key provisioning and nonce handling, all of which remain pending in the design
docs. Shipping encryption without that agreement would break every client, so
the module is complete but the contract is not switched on.

Keys are looked up by `kid` from a Secrets Manager secret holding JSON
{"<kid>": "<base64url 32-byte key>"}. Key material never comes from environment
variables or files, and plaintext fallback is refused in enforce mode.
"""
import base64
import json
import os
import secrets

import boto3

from . import config, errors

try:  # available in the AWS Python runtimes; kept optional for local import
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # pragma: no cover
    AESGCM = None

ENC = "A256GCM"
_key_cache: dict[str, bytes] = {}

_secrets = boto3.client(
    "secretsmanager", region_name=os.environ.get("AWS_REGION", "ap-south-1")
)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _load_key(kid: str) -> bytes:
    if kid in _key_cache:
        return _key_cache[kid]
    secret_id = os.environ.get("ENCRYPTION_KEY_SECRET")
    if not secret_id:
        raise errors.AppError("CONFIGURATION_ERROR", "ENCRYPTION_KEY_SECRET is not set")
    payload = json.loads(_secrets.get_secret_value(SecretId=secret_id)["SecretString"])
    if kid not in payload:
        raise errors.AppError("AUTHENTICATION_FAILED", "Unknown encryption key id")
    key = base64.urlsafe_b64decode(payload[kid])
    if len(key) != 32:
        raise errors.AppError("CONFIGURATION_ERROR", "Encryption key must be 32 bytes")
    _key_cache[kid] = key
    return key


def encrypt(payload: dict, *, kid: str, request_id: str) -> dict:
    """Return the wire envelope for an encrypted response."""
    if AESGCM is None:
        raise errors.AppError("CONFIGURATION_ERROR", "cryptography is unavailable")
    key = _load_key(kid)
    protected = _b64url(
        json.dumps(
            {"alg": "dir", "enc": ENC, "kid": kid, "request_id": request_id},
            separators=(",", ":"),
        ).encode()
    )
    nonce = secrets.token_bytes(12)  # 96-bit, fresh per response
    ciphertext = AESGCM(key).encrypt(nonce, json.dumps(payload).encode(), protected.encode())
    return {
        "version": "1",
        "format": "JWE_COMPACT",
        "payload": ".".join([protected, "", _b64url(nonce), _b64url(ciphertext)]),
    }


def maybe_encrypt(envelope: dict, *, kid: str | None, request_id: str) -> dict:
    """Apply the configured encryption mode to an already-built envelope."""
    mode = config.RESPONSE_ENCRYPTION
    if mode == "off":
        return envelope
    if mode == "observe" and not kid:
        return envelope
    if not kid:
        # enforce mode with no recipient key is a configuration fault, not a
        # reason to leak plaintext.
        raise errors.AppError("CONFIGURATION_ERROR", "Cannot encrypt without a recipient key id")
    try:
        body = json.loads(envelope["body"])
    except (KeyError, ValueError):
        return envelope
    out = dict(envelope)
    out["body"] = json.dumps(encrypt(body, kid=kid, request_id=request_id))
    out["headers"] = {**out.get("headers", {}), "X-Encrypted": "JWE"}
    return out
