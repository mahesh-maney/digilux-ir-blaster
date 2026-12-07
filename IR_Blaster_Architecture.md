# IR Blaster — Cloud Architecture

**Status (7 Dec 2026):** built, deployed to dev (account `986906626244`, `ap-south-1`) and passing end to end in Postman.
- Infrastructure code: `infra/` (AWS CDK).
- Controller integration guide: `docs/controller-https-api.md`.
- Postman collections: `infra/postman/`.

## 1. What it does
- A controller learns an IR code from a physical remote and uploads it, one button at a time.
- The cloud keeps **one shared library**: one authoritative code per manufacturer + device type + model + button.
- Any other controller downloads a model's codes once, stores them in flash and replays them offline.
- The mobile app only **reads** (catalog, button list, codes). Only controllers **write**.

```mermaid
flowchart LR
 R[Physical remote] -->|IR| C[Controller]
 C -->|device cert, mTLS| P[IoT credentials provider]
 P -->|1-hour AWS credentials| C
 C -->|SigV4: learn, download| G[API Gateway]
 A[Mobile app] -->|Cognito token: GET routes| G
 G --> L[Lambdas] --> D[(DynamoDB)]
 D -->|conflict stream| N[Notifier] --> S[SNS email: RED alert]
```

## 2. What is deployed
- **Stacks:** `digilux-ir-storage`, `digilux-ir-lambda`, `digilux-ir-api`, `digilux-ir-alarms`.
- **API:** API Gateway REST, stage `dev`; throttled at 20 req/s (burst 40), learn at 10 req/s (burst 20).
- **Lambdas (Python 3.12):** `catalog`, `codes`, `learn`, `conflict-notifier`, `dictionary-bootstrap`.
- **DynamoDB** (on-demand, customer-managed KMS key, point-in-time recovery):
  - `digilux-ir-codes`: codes and catalog entries (single table).
  - `digilux-ir-buttons`: the button dictionary.
  - `digilux-ir-conflicts`: rejected conflicting uploads; its stream drives the RED alert.
  - `digilux-ir-audit`, `digilux-ir-idempotency`, `digilux-ir-ratelimit`.
- **Alerts:** SNS topic `digilux-ir-alerts` emails RED conflicts (at most 30 a minute); CloudWatch alarms watch 5xx, latency and stream lag.
- **Secrets:**
  - `digilux-ir-pagination` signs `next_token`.
  - `digilux-ir-encryption` holds the per-controller response keys.
- **Why DynamoDB:** the rest of the Digilux IoT suite is already AWS serverless on DynamoDB; every access pattern is a key lookup; and a conditional write enforces the one-code rule atomically.

## 3. Who can call what
- **App user:** a Cognito ID token from the existing pool (`ap-south-1_h1o8s7257`) and existing groups. Read-only: the five GET routes.
- **Controller:** its IoT device certificate, the same one it uses for MQTT. No Cognito, no new secret.
  1. It calls the IoT credentials provider with mutual TLS, role alias `digilux-ir-controller`.
  2. It receives 1-hour AWS credentials for `digilux-ir-controller-role`. That role may call only learn and download.
  3. It signs the API request with those credentials (SigV4).
- **What IR checks on a controller request:**
  - The signature comes from the controller role.
  - The certificate maps to a thing of an accepted type (`digilux-network-controller`, `digilux-honeywell-network-controller`).
  - The certificate is ACTIVE.
  - The controller's subscription in `digilux_controller_subscriptions` is ACTIVE and not expired.
- **Then, per request:** the rate limit, the `Idempotency-Key` header (learn only), and field validation.
- **Controller ID** always comes from the certificate. A controller ID sent in the body is ignored.
- **Why this matters:** every customer downloads the first code stored, so one bad write affects everyone.
  - A stolen app login can't write.
  - A lost or cloned device can be switched off by deactivating its certificate.
  - Every write and conflict names the exact controller.

### 3.1 What a signed learn request looks like
- The SigV4 signer adds three headers: the AWS SDK on the controller, or Postman's "AWS Signature" auth. Nobody types them by hand.
  ```
  POST /dev/api/v1/ir/codes/learn
  Host: mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com
  Content-Type: application/json
  Idempotency-Key: learn-0001
  X-Amz-Date: 20261207T051500Z
  X-Amz-Security-Token: IQoJb3JpZ2luX2VjE...(about 1,000 characters)
  Authorization: AWS4-HMAC-SHA256 Credential=ASIA5EXAMPLE/20261207/ap-south-1/execute-api/aws4_request,
                 SignedHeaders=content-type;host;x-amz-date;x-amz-security-token, Signature=3f9a1c...e7b2
  ```
- **`X-Amz-Security-Token`:** the session token for the 1-hour credentials AWS IoT issued. It carries the certificate-ID label that ties the request to the device.
- **`Authorization`:** contains:
  - the temporary access key ID (it starts with `ASIA`);
  - the list of headers that were signed;
  - the `Signature`.
- **`X-Amz-Date`:** when the request was signed. AWS refuses a signature more than 5 minutes off from AWS's clock.
- **Never sent:** the secret access key. It stays on the device and is used only to compute the `Signature`, a fingerprint of this exact request (method, path, body and signed headers). So:
  - copying the headers onto another body fails;
  - editing the request fails;
  - replaying it more than 5 minutes later fails.
- **How often they change:** the token and access key change every hour, when new credentials are fetched; the `Signature` changes on every request.
- **Postman note:** Postman sometimes drops the session token, so the collection sets `X-Amz-Security-Token` explicitly. Without it AWS answers "The security token included in the request is invalid."

## 4. How codes are stored
- **Code item:**
  - PK `catalog_key` = `MANUFACTURER#DEVICE_TYPE#MODEL`, normalised to uppercase.
  - SK `BUTTON#<BUTTON_ID>`.
  - Holds `button_code`, `code_hash`, `operation_id`, `submission_count`, first and last controller, and timestamps.
- **Catalog entries** are written idempotently on a button's first insert:
  - `~CATALOG~#MANUFACTURERS` / `M#<MANUFACTURER>`
  - `~CATALOG~#<MANUFACTURER>` / `D#<DEVICE_TYPE>`
  - `~CATALOG~#<MANUFACTURER>#<DEVICE_TYPE>` / `M#<MODEL>`
  - `~CATALOG~#~TYPE~#<DEVICE_TYPE>` / `M#<MANUFACTURER>` (manufacturers by device type)
- No scans. Every read is a Query or GetItem; lists page with an HMAC-signed `next_token`.

## 5. The learn rule: one authoritative code
- A single conditional `UpdateItem`: `attribute_not_exists(catalog_key) OR code_hash = :incoming`.
- **No code yet** → stored, **201 `IR_CODE_INSERTED`**.
- **Same code** → count and last controller updated, **200 `IR_CODE_UPDATED`**.
- **Different code:**
  - The stored code is untouched, and the API returns **409 `IR_CODE_CONFLICT`**.
  - A conflict row is written, and the conflicts stream triggers the RED email.
- **Same code on another model** → a separate item; no conflict.
- **Retries:** the same `Idempotency-Key` replays the original response, for 24 hours. The same key with a different body → 409 `IDEMPOTENCY_KEY_CONFLICT`.
- The first code accepted is not necessarily correct. Admin correction and verification are open (section 11).

## 6. The IR code (`button_code`)
- **DECODED** (protocol recognised):
  `{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"E0E040BF","repeat_count":0}`
- **RAW** (timings in microseconds, starting with a mark):
  `{"format":"RAW","frequency_hz":38000,"timing_unit":"us","starts_with":"MARK","data":[9000,4500,560,1690,560]}`
- **Fields:**
  - `format`: how to read `data`. Optional on learn: a hex string is treated as DECODED, a list as RAW.
  - `protocol`: the encoding recipe the controller's encoder uses. Stored as `UNKNOWN` if absent.
  - `data`: the message (hex) or the mark/space timings.
  - `bit_length`: 1–2048 bits. For widths that aren't whole hex digits, the value sits in the low bits (RC5 13-bit: `1A0C`).
  - `frequency_hz`: the carrier, 20–60 kHz; 38 kHz if omitted.
  - `repeat_count`: extra frames for hold-to-repeat buttons, 0–100; 0 if omitted.
  - `code_hash`: SHA-256 of the canonical code. Used for same-or-conflict on learn, and lets a controller skip unchanged codes.
- **Canonical form:** DECODED hex is lowercased and padded to `bit_length`. RAW is stored as protocol `RAW` with `frequency_khz`, and is also compared by a tolerant timing signature, so small capture jitter is not a conflict.
- **Air conditioners:** a learned AC button replays the full state that was captured (mode, temperature, fan). A state-based design is still pending.

## 7. Button dictionary
- **102 buttons** across **7 device types:** `TV`, `AC`, `STB`, `FAN`, `AUDIO`, `PROJECTOR`, `MEDIA`. Common aliases are accepted (`Television` → `TV`).
- `button_id` (e.g. `POWER_TOGGLE`) and `operation_id` (uint16) are permanent, one to one, and never reused.
- Operation ID ranges:
  - 1–39 common
  - 100s TV
  - 200s AC
  - 300s STB
  - 400s audio
  - 500s fan
  - 600s projector
  - 700s media
- Engineering owns the dictionary; the `dictionary-bootstrap` Lambda seeds it. Controllers cannot create buttons.
- A button must apply to the device type: common buttons apply to all, the rest to their own category. Otherwise learn returns 422 `INVALID_BUTTON_ID`.

## 8. API
- **Base URL:** `https://mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com/dev/api/v1/ir`
- **Every response** uses one envelope:
  `{"success":true,"code":"…","message":"…","data":{…},"error":null,"meta":{"request_id":"…","timestamp":"…","api_version":"1.0"}}`
- **Errors** set `"success":false`, `"data":null` and `"error":{"error_code","message","retryable","details"}`.

| Method | Route | Caller | Input |
|---|---|---|---|
| GET | `/manufacturers` | app | optional `device_type`, `limit`, `next_token` |
| GET | `/device-types` | app | `manufacturer` |
| GET | `/models` | app | `manufacturer`, `device_type` |
| GET | `/buttons` | app | `device_type` |
| GET | `/codes` | app | `manufacturer`, `device_type`, `model_number`, optional `button_id` |
| POST | `/codes/download` | controller | body: same as `/codes`, optional `after_operation_id` |
| POST | `/codes/learn` | controller | body below + header `Idempotency-Key` |

### Learn — `POST /codes/learn`
- Request:
  ```json
  {"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700","button_id":"POWER_TOGGLE",
   "button_code":{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"E0E040BF"}}
  ```
- 201 (200 is identical, with `IR_CODE_UPDATED` and `"action":"UPDATED"`):
  ```json
  {"success":true,"code":"IR_CODE_INSERTED","message":"IR code accepted",
   "data":{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700","button_id":"POWER_TOGGLE","operation_id":3,"action":"INSERTED"}}
  ```
- 409 conflict:
  ```json
  {"success":false,"code":"IR_CODE_CONFLICT","data":null,
   "error":{"error_code":"IR_CODE_CONFLICT","retryable":false,
            "details":{"button_id":"POWER_TOGGLE","operation_id":3,"action":"REJECTED","severity":"RED","conflict_id":"4b2cfb3d7d1183fa01b625509954efb9"}}}
  ```

### Download — `POST /codes/download` (same response as `GET /codes`)
- Request: `{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700"}`
- 200:
  ```json
  {"success":true,"code":"IR_CODES_RETRIEVED",
   "data":{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700","code_set_version":1,
           "total_codes":2,"returned_codes":2,"after_operation_id":null,
           "codes":[{"button_id":"POWER_TOGGLE","operation_id":3,"code_hash":"55f23a83…",
                     "button_code":{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"e0e040bf","repeat_count":0}},
                    {"button_id":"VOLUME_UP","operation_id":4,"code_hash":"cefc3062…",
                     "button_code":{"format":"RAW","protocol":"RAW","frequency_khz":38,"timing_unit":"us","starts_with":"MARK","data":[9000,4500,561,1683,561],"repeat_count":0}}]}}
  ```
- Codes come in `operation_id` order. If a response is cut short, resume with `after_operation_id`.
- No codes for the model → 404 `IR_RESOURCE_NOT_FOUND`. The controller can then start learning.

### Catalog — GET routes (`data` shown)
- `/manufacturers?device_type=TV` → `{"manufacturers":["SAMSUNG"],"device_type":"TV","next_token":null}`
- `/device-types?manufacturer=Samsung` → `{"manufacturer":"Samsung","device_types":["TV"],"next_token":null}`
- `/models?manufacturer=Samsung&device_type=TV` → `{"manufacturer":"Samsung","device_type":"TV","models":["UA43AU7700"],"next_token":null}`
- `/buttons?device_type=TV&limit=2` → `{"dictionary_version":1,"device_type":"TV","buttons":[{"button_id":"POWER_ON","operation_id":1,"display_name":"Power On"},{"button_id":"POWER_OFF","operation_id":2,"display_name":"Power Off"}],"next_token":"v1.k1.…"}`
- **Paging:** pass `next_token` back unchanged with the same query to get the next page; `null` means the last page.

### Status codes
- **200 / 201:** success.
- **400 `INVALID_REQUEST`:** a bad or missing field, an unsupported `device_type`, or a bad `next_token`.
- **401 `AUTHENTICATION_FAILED`:** the signature isn't from a registered controller certificate.
- **403 `CONTROLLER_NOT_AUTHORIZED`:**
  - The device is unregistered, its certificate is inactive, or its subscription has lapsed.
  - Also returned when an app user calls learn.
- **404 `IR_RESOURCE_NOT_FOUND`:** no codes for the model.
- **409:**
  - `IR_CODE_CONFLICT`: don't retry.
  - `IDEMPOTENCY_KEY_CONFLICT`: send a new key.
- **422:**
  - `INVALID_BUTTON_ID`: unknown, or not valid for the device type.
  - `INVALID_BUTTON_CODE`: a malformed code.
- **429 `RATE_LIMITED`:** wait for `Retry-After`.
- **5xx or timeout:** retry learn with the same `Idempotency-Key`.

## 9. Encryption
- **In transit:** always HTTPS (TLS 1.2+).
- **At rest:** every table uses a customer-managed KMS key.
- **Response encryption:** JWE compact, A256GCM, one key per controller (`CTRL-<thing>`). It's built but **off in dev** (`responseEncryption: "off"`) until firmware agrees the format. When it's on, every controller response becomes `{"version":"1","format":"JWE_COMPACT","payload":"…"}`.

## 10. Seeding from public IR databases
- `scripts/07_convert_to_api_format.py` converts IRDB and Flipper-IRDB into learn-ready RAW records: **23,672 codes for 1,918 models**.
- Results and gaps: `docs/ir-data-conversion-report.md`.
- **Not loaded.** Loading first needs:
  - a "seed" marker, so that a verified learned code can replace a seeded one instead of raising a conflict;
  - a review of the mapping tables;
  - the IRDB licence steps (notify the project, add its attribution).

## 11. Open items
- **False conflicts on DECODED codes:** `repeat_count` and `frequency_hz` are in `code_hash`, so a longer press gives a 409. Proposed fix: compare only `protocol`, `bit_length` and `data`.
- **Code format with firmware:** whether RAW should be required, and a fixed protocol list. Needs the SA's decision.
- **Response encryption:** agree it with firmware, then switch it on.
- **AC state model:** state-based button IDs or protocol state generation.
- **Admin correction:** how to verify, publish or replace a bad first code; who receives alerts; how long conflicts are kept.
- **Catalog names:** lists return normalised UPPERCASE (`SAMSUNG`), not display names.
- **Logging gap:** the catalog Lambda's log group shows no log streams in dev.
- **Sizing:** load and cost not yet measured. The original planning assumptions were ~120M uploads at 100k controllers, peak ~460/s; on-demand DynamoDB covers that.
