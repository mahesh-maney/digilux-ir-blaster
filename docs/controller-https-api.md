# IR API for controllers (HTTPS)

How a controller learns IR codes and downloads a model's codes. Dev account
`986906626244`, region `ap-south-1`.

A controller uses the same API as the app, but different routes and a
different proof of identity. The app signs in with Cognito. A controller proves
who it is with **its IoT device certificate**, the one it already uses for MQTT.
No Cognito login, no new secret.

## In one picture

```
controller                     AWS IoT credentials provider          IR API (API Gateway)
    |  1. GET /role-aliases/digilux-ir-controller/credentials              |
    |     (mutual TLS with device.crt + device.key)                         |
    |-------------------------------->|                                     |
    |  { accessKeyId, secretAccessKey, sessionToken, expiration }  (1 h)    |
    |<--------------------------------|                                     |
    |  2. POST /api/v1/ir/codes/learn   (signed with those credentials)     |
    |---------------------------------------------------------------------->|
    |     IR checks: the signature, then the certificate -> your thing,     |
    |     then that the thing is registered with an ACTIVE subscription     |
    |  202 { success, code, data }   (code waits for a reviewer)           |
    |<----------------------------------------------------------------------|
```

This is the same mechanism as the optional HTTP key-request path in
`digilux_ota_artifact_key`, but with IR's own role alias.

## Endpoints

| What | Value |
|---|---|
| Credentials endpoint | `https://c27s7gu7mesr0.credentials.iot.ap-south-1.amazonaws.com` |
| Role alias | `digilux-ir-controller` |
| API base URL | `https://mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com/dev` |
| Signing | AWS Signature V4, service `execute-api`, region `ap-south-1` |

## Step 1: get credentials (once an hour)

```
GET /role-aliases/digilux-ir-controller/credentials
Host: c27s7gu7mesr0.credentials.iot.ap-south-1.amazonaws.com
x-amzn-iot-thingname: <your thing name>
```

- **TLS:** use mutual TLS with `/etc/digilux/certs/device.crt` and `device.key`, and
  verify the server with `root-ca.pem`.
- **Thing name header:** `x-amzn-iot-thingname` must be the thing your certificate is
  attached to. If it isn't, AWS returns 403.
- **Caching:** the response holds `accessKeyId`, `secretAccessKey`, `sessionToken` and
  `expiration`. Cache them and fetch new ones about 5 minutes before `expiration`.

## Step 2: call IR

Every request needs these headers:

| Header | Value |
|---|---|
| `Content-Type` | `application/json` |
| `Authorization`, `X-Amz-Date`, `X-Amz-Security-Token` | added by the SigV4 signer |
| `Idempotency-Key` | **learn only**, required: 8–128 chars of `A-Z a-z 0-9 . _ : -`, new for each new learn; **reuse it when retrying the same learn** |
| `X-Controller-Id` | optional: only needed if your certificate is attached to more than one thing |

Never put your identity in the body. IR takes it from the certificate. A
`controller_id` field in the body is ignored.

### Learn a code: `POST /api/v1/ir/codes/learn`

A learned code is **not** published straight away. IR records it as a
submission; a Digilux reviewer approves it into the shared library (or rejects
it). Until then no controller can download it, including yours, so keep using
the code you captured locally.

```json
{
  "manufacturer": "Samsung",
  "device_type": "TV",
  "model_number": "UA43AU7700",
  "button_id": "POWER_TOGGLE",
  "button_code": {"format": "DECODED", "protocol": "SAMSUNG32",
                  "frequency_hz": 38000, "bit_length": 32, "data": "E0E040BF"}
}
```

A raw capture uses
`{"format": "RAW", "frequency_hz": 38000, "timing_unit": "us", "starts_with": "MARK", "data": [9000, 4500, 560, 1690, ...]}`.

`bit_length` can be any width from 1 to 2048. For widths that are not whole hex digits
(Philips RC5 13 or 14 bits, Sony 12, 15 or 20 bits), put the value in the low bits and
pad the first hex digit with zeros: RC5 13-bit is `{"bit_length": 13, "data": "1A0C"}`.
A value wider than `bit_length` is refused. Leading zero digits don't matter: `"0A90"` and
`"A90"` at 12 bits are the same code.

| HTTP | `code` | Meaning | Controller should |
|---|---|---|---|
| 202 | `IR_CODE_SUBMITTED` | received; waiting for review. `data.submission_id` identifies it, `data.review_status` is `PENDING` (or `APPROVED` if this exact code is already approved) | done |
| 409 | `IDEMPOTENCY_KEY_CONFLICT` | this `Idempotency-Key` was used for a different request | use a new key |
| 400 / 422 | validation codes | bad field, unknown button, or invalid code shape | fix the request |
| 401 | `AUTHENTICATION_FAILED` | the signature didn't come from a registered controller certificate | check the role alias and certificate |
| 403 | `CONTROLLER_NOT_AUTHORIZED` | the controller is not registered, its certificate is inactive, or its subscription is not ACTIVE | stop |
| 429 | `RATE_LIMITED` | too many requests | wait for `Retry-After` |
| 5xx / timeout | | temporary | retry with the **same** `Idempotency-Key` |

### Download a model: `POST /api/v1/ir/codes/download`

```json
{"manufacturer": "Samsung", "device_type": "TV", "model_number": "UA43AU7700",
 "button_id": "POWER_TOGGLE", "after_operation_id": 12}
```

`button_id` (one button) and `after_operation_id` (only codes after that one, to
resume) are optional. The response `data` holds `codes` (each with `button_id`,
`operation_id`, `button_code` and `code_hash`) in `operation_id` order, plus
`total_codes` and `returned_codes`. Only **approved** codes are returned. A model
with no approved codes returns 404 `IR_RESOURCE_NOT_FOUND`; the controller can
then learn it.

### Response encryption

Encryption is **off in dev today**: responses are plain JSON. When it is
switched on, every response becomes a JWE envelope:

```json
{"version": "1", "format": "JWE_COMPACT", "payload": "<protected>..<iv>.<ciphertext>.<tag>"}
```

Decrypt it with A256GCM using your controller's key (`CTRL-<thing>`). The
protected header segment, as ASCII text, is the additional authenticated data.

**Check the body, not only the HTTP status.** If IR can't encrypt a response
(for example, no key exists for your controller), it returns a body with
`"success": false` and code `SERVICE_UNAVAILABLE`, and keeps the original HTTP
status.

## Python example

This uses `requests`, which the agent already has, and `botocore` for signing.

```python
import calendar, json, time, uuid, requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

CERT = ("/etc/digilux/certs/device.crt", "/etc/digilux/certs/device.key")
CA = "/etc/digilux/certs/root-ca.pem"
CREDS_URL = ("https://c27s7gu7mesr0.credentials.iot.ap-south-1.amazonaws.com"
             "/role-aliases/digilux-ir-controller/credentials")
API = "https://mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com/dev"
THING = "<thing name from /etc/digilux/ota-agent.env>"

_cache = {}

def credentials():
    c = _cache.get("c")
    if not c or c["expires"] - time.time() < 300:
        r = requests.get(CREDS_URL, cert=CERT, verify=CA, timeout=10,
                         headers={"x-amzn-iot-thingname": THING})
        r.raise_for_status()
        j = r.json()["credentials"]
        c = {"creds": Credentials(j["accessKeyId"], j["secretAccessKey"], j["sessionToken"]),
             "expires": calendar.timegm(time.strptime(j["expiration"], "%Y-%m-%dT%H:%M:%SZ"))}
        _cache["c"] = c
    return c["creds"]

def call(path, body, idempotency_key=None):
    data = json.dumps(body)
    headers = {"Content-Type": "application/json"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    req = AWSRequest(method="POST", url=API + path, data=data, headers=headers)
    SigV4Auth(credentials(), "execute-api", "ap-south-1").add_auth(req)
    return requests.post(API + path, data=data, headers=dict(req.headers), timeout=15)

key = "learn-" + uuid.uuid4().hex          # keep it for retries of THIS learn
r = call("/api/v1/ir/codes/learn", {
    "manufacturer": "Samsung", "device_type": "TV", "model_number": "UA43AU7700",
    "button_id": "POWER_TOGGLE",
    "button_code": {"format": "DECODED", "protocol": "SAMSUNG32",
                    "frequency_hz": 38000, "bit_length": 32, "data": "E0E040BF"}},
    idempotency_key=key)
print(r.status_code, r.text[:200])   # JWE envelope when encryption is on
```

## Quick test from a shell

```bash
curl --cert device.crt --key device.key --cacert root-ca.pem \
  -H "x-amzn-iot-thingname: <thing>" \
  https://c27s7gu7mesr0.credentials.iot.ap-south-1.amazonaws.com/role-aliases/digilux-ir-controller/credentials
```

- **Success:** a JSON body with `credentials`. Your certificate and IoT policy allow
  the role alias.
- **403:** the thing name doesn't match the certificate, or the policy lacks
  `iot:AssumeRoleWithCertificate` on `rolealias/digilux-ir-controller`.

Postman can also do both steps: see `infra/postman/README.md`.
