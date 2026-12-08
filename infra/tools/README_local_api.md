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
dictionary, the pagination and encryption secrets, and two registered
controllers — `demo-controller` (has an encryption key) and `other-controller`
(no key) — each with a thing, an active certificate, a policy and an ACTIVE
subscription. `--verify` turns on the registry/subscription checks; the
certificate-to-controller check always runs.

## Two kinds of caller

| Caller | Routes | Identity in the harness |
|---|---|---|
| App user (a person) | `GET /api/v1/ir/...` | `X-Local-Sub` (any value = signed in). |
| Reviewer (a person in group `admin`) | `GET /api/v1/ir/submissions[/{id}]`, `POST .../{id}/approve`, `POST .../{id}/reject` | `X-Local-Sub` plus `X-Local-Groups: admin` (the token's `cognito:groups`) |
| Controller (device) | `POST /api/v1/ir/codes/learn`, `POST /api/v1/ir/codes/download` | `X-Local-Certificate: <controller>` = that controller's certificate signed the request |

For a controller route the harness builds the `requestContext.identity` API
Gateway passes after verifying an AWS signature, and the real Lambda then proves
the certificate is attached to a controller. Other values of
`X-Local-Certificate` are used verbatim as the session name (a non-certificate
signer → 401); `X-Local-Role` changes the role name (another IAM role → 401). A
controller route with no `X-Local-Certificate` is unsigned, so the harness
answers as API Gateway would: `403 Missing Authentication Token`.

## Walkthrough

Start the harness without `--encrypt` so the learn response can be read
directly.

```bash
B=http://127.0.0.1:8000
C=(-H 'Content-Type: application/json' -H 'X-Local-Certificate: demo-controller')
R=(-H 'Content-Type: application/json' -H 'X-Local-Sub: demo-reviewer' -H 'X-Local-Groups: admin')

# controller learns a code (Idempotency-Key required) -> 202, waiting for review
SID=$(curl -s -X POST "$B/api/v1/ir/codes/learn" "${C[@]}" -H 'Idempotency-Key: learn-0001' -d '{
  "manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700",
  "button_id":"POWER_TOGGLE",
  "button_code":{"format":"DECODED","protocol":"SAMSUNG32",
                 "frequency_hz":38000,"bit_length":32,"data":"E0E040BF"}}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["submission_id"])')

# not approved yet -> download is 404
# the reviewer lists pending codes and approves this one
curl -s "$B/api/v1/ir/submissions" "${R[@]}"
curl -s -X POST "$B/api/v1/ir/submissions/$SID/approve" "${R[@]}" -d '{"note":"checked"}'

# controller downloads the model (now has the approved code)
curl -s -X POST "$B/api/v1/ir/codes/download" "${C[@]}" -d '{
  "manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700"}'

# a signer that is not a controller certificate -> 401
curl -s -X POST "$B/api/v1/ir/codes/learn" -H 'Content-Type: application/json' \
  -H 'X-Local-Certificate: someone' -H 'Idempotency-Key: learn-0002' -d '{}'

# the app reads
curl -s "$B/api/v1/ir/manufacturers"
curl -s "$B/api/v1/ir/codes?manufacturer=Samsung&device_type=TV&model_number=UA43AU7700"
```

## Reading encrypted responses

With `--encrypt`, every **controller** response is a JWE envelope (app-user
responses stay plain JSON — keys are per controller):

```json
{"version":"1","format":"JWE_COMPACT","payload":"<5-segment token>"}
```

Pipe any response through the helper instead of writing the decrypt snippet
each time:

```bash
curl -s -X POST "$B/api/v1/ir/codes/download" "${C[@]}" -d '{"manufacturer":"Samsung",
  "device_type":"TV","model_number":"UA43AU7700"}' | ./.venv/bin/python tools/decrypt.py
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

**Proves:** request parsing, validation, authorization (including the reviewer
group), idempotency, the learn → review → download flow, catalog consistency, encryption round-trip, rate limiting, and the
error envelopes — with DynamoDB enforcing real transaction and condition
semantics.

**Does not prove:** API Gateway routing and authorizer wiring, SigV4 signature
verification, the IoT credentials provider and role alias, IAM permissions,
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
