#!/usr/bin/env python3
"""Decrypt a JWE response from the local harness.

    curl -s ... | ./.venv/bin/python tools/decrypt.py
    echo '<json envelope>' | ./.venv/bin/python tools/decrypt.py

The seeded per-controller key in `tools/local_api.py` is 32 bytes of 'k'.
Pass --key-b64 to use a different one.
"""
import argparse
import base64
import json
import sys


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--key-b64", default=None,
                        help="base64url key; defaults to the harness seed")
    args = parser.parse_args()

    raw = sys.stdin.read().strip()
    if not raw:
        print("no input on stdin", file=sys.stderr)
        return 1

    try:
        envelope = json.loads(raw)
    except ValueError:
        print("input is not JSON; is the harness running?\n" + raw[:200], file=sys.stderr)
        return 1

    if "payload" not in envelope:
        # An error response rendered without encryption (e.g. gateway-level).
        print(json.dumps(envelope, indent=2))
        return 0

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = (base64.urlsafe_b64decode(args.key_b64) if args.key_b64 else b"k" * 32)
    p, _, iv, ct, tag = envelope["payload"].split(".")
    d = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    plain = AESGCM(key).decrypt(d(iv), d(ct) + d(tag), p.encode())
    print(json.dumps(json.loads(plain), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
