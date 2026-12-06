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

| Caller | Transport | Harness route | Identity |
|---|---|---|---|
| App user (a person) | REST, read only | `GET /api/v1/ir/...` | `X-Local-Sub` (any value = signed in). No groups. |
| Controller (device) | MQTT | `POST /local/mqtt/controllers/{id}/ir/{learn\|codes}/request` | the certificate of `X-Local-Certificate` (default: the controller in the path) |

The MQTT route builds the event the IoT rule produces and runs the real device
Lambda. The reply comes back as: HTTP status = reply `status`, body = reply
envelope, headers `X-Mqtt-Topic`, `X-Mqtt-Request-Id`, `X-Mqtt-Bytes`.
`202 {"published": false}` = dropped without a reply (sender not proven).

## Walkthrough

```bash
B=http://127.0.0.1:8000
M=$B/local/mqtt/controllers/demo-controller/ir

# controller learns a code (request_id is also the idempotency key)
curl -s -X POST "$M/learn/request" -d '{"request_id":"demo-0001",
  "manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700",
  "button_id":"POWER_TOGGLE",
  "button_code":{"format":"DECODED","protocol":"SAMSUNG32",
                 "frequency_hz":38000,"bit_length":32,"data":"E0E040BF"}}'

# same request again (MQTT redelivery) -> stored outcome, no second write
# controller downloads the model, chunked; repeat with after_operation_id
curl -s -X POST "$M/codes/request" -d '{"request_id":"dl-000001",
  "manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700"}'

# spoofing: topic says demo-controller, certificate is other-controller -> 202, dropped
curl -s -X POST "$M/learn/request" -H 'X-Local-Certificate: other-controller' \
  -d '{"request_id":"spoof-001","manufacturer":"Samsung"}'

# the app reads
curl -s "$B/api/v1/ir/manufacturers"
curl -s "$B/api/v1/ir/codes?manufacturer=Samsung&device_type=TV&model_number=UA43AU7700"
```

## Reading encrypted responses

With `--encrypt`, every **controller** reply is a JWE envelope (app-user
REST responses stay plain JSON — keys are per controller):

```json
{"version":"1","format":"JWE_COMPACT","payload":"<5-segment token>"}
```

Pipe any response through the helper instead of writing the decrypt snippet
each time:

```bash
curl -s -X POST "$M/codes/request" -d '{"request_id":"dl-000002","manufacturer":"Samsung",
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

**Proves:** request parsing, validation, authorization, idempotency, conflict
detection, catalog consistency, encryption round-trip, rate limiting, and the
error envelopes — with DynamoDB enforcing real transaction and condition
semantics.

**Does not prove:** API Gateway routing and authorizer wiring, the IoT rule's
SQL and Lambda trigger, IAM permissions, Lambda packaging, cold starts, VPC, or
the Cognito token flow. Those only surface on a deploy.

**Shell gotcha (zsh):** variables are *not* word-split, so
`H='-H A -H B'; curl $H ...` sends one malformed header. Put headers inline, or
use an array: `H=(-H "A: b" -H "C: d"); curl "${H[@]}" ...`.

**`request_id` (the idempotency key) must be 8-128 characters** of `A-Z a-z 0-9 . _ : -`.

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
