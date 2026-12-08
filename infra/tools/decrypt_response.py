"""Decrypt an encrypted IR controller response (dev testing aid).

Copy the response body in Postman, then:

    pbpaste | ./.venv/bin/python tools/decrypt_response.py

Uses the test controller's key from the generated Postman environment
(.local/postman/digilux-ir-dev-ready.postman_environment.json), or pass
--key <base64url key>. Prints the protected header and the decrypted JSON.
"""
import argparse
import base64
import datetime
import json
import os
import sys

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

INFRA = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(INFRA, ".local", "postman", "digilux-ir-dev-ready.postman_environment.json")


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key", help="base64url AES-256 key (default: from the Postman env file)")
    args = ap.parse_args()

    raw = sys.stdin.read().strip()
    body = json.loads(raw) if raw.startswith("{") else {"payload": raw}
    token = body.get("payload")
    if not token or body.get("format", "JWE_COMPACT") != "JWE_COMPACT":
        sys.exit("Not an encrypted response (no JWE_COMPACT payload).")

    key = args.key
    if not key:
        values = {v["key"]: v["value"] for v in json.load(open(ENV_FILE))["values"]}
        key = values["encryptionKeyB64"]

    protected, encrypted_key, iv, ciphertext, tag = token.split(".")
    header = json.loads(b64d(protected))
    expires = datetime.datetime.fromtimestamp(header.get("exp", 0), datetime.timezone.utc)
    print(f"header: {json.dumps(header)}  (expires {expires:%Y-%m-%d %H:%M:%S}Z)", file=sys.stderr)
    print(f"sizes: iv {len(b64d(iv))} B, ciphertext {len(b64d(ciphertext))} B, "
          f"tag {len(b64d(tag))} B, encrypted_key {len(encrypted_key)} B (alg dir)", file=sys.stderr)
    try:
        plain = AESGCM(b64d(key)).decrypt(b64d(iv), b64d(ciphertext) + b64d(tag),
                                          protected.encode())
    except InvalidTag:
        sys.exit("Decryption failed: wrong key, or the response was altered.")
    print(json.dumps(json.loads(plain), indent=2))


if __name__ == "__main__":
    main()
