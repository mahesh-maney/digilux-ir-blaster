# Local API harness

Run the real Lambda handlers behind real HTTP, with moto standing in for
DynamoDB, SNS, Secrets Manager and IoT. No AWS account, no deploy, no Docker.

```bash
./.venv/bin/python tools/local_api.py                       # plain responses
./.venv/bin/python tools/local_api.py --encrypt             # JWE enforced
./.venv/bin/python tools/local_api.py --verify              # IoT + subscription checks
./.venv/bin/python tools/local_api.py --rate-limit          # token bucket on
./.venv/bin/python tools/local_api.py --encrypt --verify --rate-limit --port 8000
```

The server binds `127.0.0.1` only and seeds itself on start: the full button
dictionary, the pagination and encryption secrets, and — under `--verify` — a
thing, an active certificate, a policy and an ACTIVE subscription for
`demo-controller`.

## Identity

Cognito claims are simulated with headers:

| Header | Default | Meaning |
|---|---|---|
| `X-Local-Sub` | `demo-controller` | authenticated principal |
| `X-Local-Groups` | `controller:learn` | `ir:read` for readers, `controller:learn` for devices |
| `X-Local-Controller` | `demo-controller` | controller id used for verification and key selection |

## Walkthrough

```bash
B=http://127.0.0.1:8000

# catalog
curl -s "$B/api/v1/ir/buttons?device_type=TV"
curl -s "$B/api/v1/ir/manufacturers"

# learn
curl -s -X POST "$B/api/v1/ir/codes/learn" \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-0001' \
  -d '{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700",
       "button_id":"POWER_TOGGLE",
       "button_code":{"format":"DECODED","protocol":"SAMSUNG32",
                      "frequency_hz":38000,"bit_length":32,"data":"E0E040BF"}}'

# replay the same request (same Idempotency-Key) — returns the stored outcome
# download (controllers only; 403 for X-Local-Groups: ir:read)
curl -s -X POST "$B/api/v1/ir/codes/download" \
  -H 'Content-Type: application/json' \
  -d '{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700"}'
```

## Reading encrypted responses

With `--encrypt`, every body is a JWE envelope:

```json
{"version":"1","format":"JWE_COMPACT","payload":"<5-segment token>"}
```

Pipe any response through the helper instead of writing the decrypt snippet
each time:

```bash
curl -s "$B/api/v1/ir/buttons?device_type=TV" -H 'X-Local-Controller: demo-controller' \
| ./.venv/bin/python tools/decrypt.py
```

The seeded key for `demo-controller` is 32 bytes of `k`. If you need to do it
by hand:

```python
import base64, json
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
p, _, iv, ct, tag = env["payload"].split(".")
D = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
json.loads(AESGCM(b"k"*32).decrypt(D(iv), D(ct) + D(tag), p.encode()))
```

## What this proves and what it does not

**Proves:** request parsing, validation, authorization, idempotency, conflict
detection, catalog consistency, encryption round-trip, rate limiting, and the
error envelopes — with DynamoDB enforcing real transaction and condition
semantics.

**Does not prove:** API Gateway routing and authorizer wiring, IAM permissions,
Lambda packaging, cold starts, VPC, or the Cognito token flow. Those only
surface on a deploy.

**Shell gotcha (zsh):** variables are *not* word-split, so
`H='-H A -H B'; curl $H ...` sends one malformed header. Put headers inline, or
use an array: `H=(-H "A: b" -H "C: d"); curl "${H[@]}" ...`.

**`Idempotency-Key` must be 8-128 characters** of `A-Z a-z 0-9 . _ : -`.

**Always restart after `--encrypt` changes:** handler modules read configuration
at import time, so the flags only take effect on a fresh process.

## Known local-only differences

- moto's DynamoDB does not enforce `ReturnValuesOnConditionCheckFailure`; the
  limiter degrades to its local counter when a call fails there.
- `MessageDeduplicationId` behaviour is not replicated; SNS parameter validity
  *is* (moto rejects FIFO parameters on a standard topic, which is how that
  defect was originally found).
- The bootstrap migration's final `ResponseURL` PUT is skipped; the migration
  logic itself runs.
