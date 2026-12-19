# Digilux IR Blaster — Complete Documentation

# IR Blaster — Cloud Architecture

**Status (8 Dec 2026):** built, deployed to dev (account `986906626244`, `ap-south-1`) and passing end to end in Postman.
**Review of learned codes (sections 5 and 8.1): built and tested locally, not yet deployed to dev.**
- Infrastructure code: `infra/` (AWS CDK).
- App learn/download details are in section 3 below.
- Postman collections: `infra/postman/`.

## 1. What it does
- The Flutter app posts a captured IR code, one button at a time. The controller only captures; it does not call the API.
- The upload does **not** go into the library directly. It waits in a review queue until a reviewer approves it.
- The cloud keeps **one shared library** (the master table): one approved code per manufacturer + device type + model + button.
- The app downloads a model's codes and ships them to the device, which stores and replays them offline.
- The mobile app **reads** the catalog and codes and **submits** learned codes; only a reviewer (Cognito group `admin`) puts a code into the master table.

```mermaid
flowchart LR
 R[Physical remote] -->|IR| C[Controller]
 C -->|captured code| A[Mobile app]
 A -->|Cognito access token: learn, download, GETs| G[API Gateway]
 V[Reviewer, group admin] -->|Cognito token: submissions| G
 G -->|learn| Q[(submissions)]
 G -->|approve| M[(master: codes)]
 G -->|download, catalog| M
```

## 2. What is deployed
- **Stacks:** `digilux-ir-storage`, `digilux-ir-lambda`, `digilux-ir-review-ui`, `digilux-ir-api`, `digilux-ir-alarms`.
- **Review web page:** `https://<ir-api>/dev/review`. It is one HTML file in a private S3 bucket (`digilux-ir-review-ui`), served over HTTPS by the IR API itself. There is no CloudFront and the bucket is not public. The page and the API share one origin, so no CORS is opened. Sign-in is Cognito OAuth authorization-code flow with PKCE; the page sends the **access token** (no ID token); only the `admin` group can use it.
- **API:** API Gateway REST, stage `dev`; throttled at 20 req/s (burst 40), learn at 10 req/s (burst 20).
- **Lambdas (Python 3.12):** `catalog`, `codes`, `learn`, `review`, `conflict-notifier`, `dictionary-bootstrap`.
- **DynamoDB** (on-demand, customer-managed KMS key, point-in-time recovery):
  - `digilux-ir-codes`: the **master table**: approved codes and catalog entries (single table).
  - `digilux-ir-submissions`: learned codes waiting for, or after, review. See section 5.
  - `digilux-ir-buttons`: the button dictionary.
  - `digilux-ir-conflicts`: conflicts from the earlier direct-write learn; its stream drives the RED alert. Learn no longer creates conflicts, so this table only holds history.
  - `digilux-ir-audit`, `digilux-ir-idempotency`, `digilux-ir-ratelimit`.
- **Alerts:** SNS topic `digilux-ir-alerts` emails the alert list. 22 CloudWatch alarms notify it: every master replacement, API 5xx, Lambda errors, throttles and latency, auth denials, rate limiting, and audit or limiter failures.
- **Secret:** `digilux-ir-pagination` signs `next_token`.
- **Why DynamoDB:** the rest of the Digilux IoT suite is already AWS serverless on DynamoDB; every access pattern is a key lookup; and one transaction marks a submission approved and writes the master code together.

## 3. Who can call what
- **App user:** a Cognito **access token** from the existing pool (`ap-south-1_h1o8s7257`). `smarthome_server/read` for the GET routes; `smarthome_server/write` for `learn` and `download`. ID tokens are rejected (401).
- **Learn and download are app routes.** Every signed-in user may learn and download. The Flutter app receives the captured code and posts it.
- **Reviewer:** the same access token carrying `smarthome_server/write`, with the user in the existing Cognito group **`admin`** (`reviewerGroup` in config). Only reviewers may list, approve or reject submissions. Anyone else gets **403 `DGIR102`**.
- **Viewer:** the same access token, for a user whose Cognito `sub` is listed in `reviewViewers` in config. Viewers may list and open submissions but not approve, reject or bulk-review.
- **Device identity is no longer an API credential.** Controllers do not call the IR API. The app sends a `device_id` (the platform `deviceId`); IR checks ownership best-effort against `digilux_device_data` (`userId-index`, `userId = sub`) and records `device_verified` — it never rejects a learn for an unknown or unverified device.
- **Per request:** rate limit (per user), the `Idempotency-Key` header (learn only), token/scope checks, and structural validation. Business rules (unknown device, unknown button, custom namespace, duplicate) never reject a learn; it is stored as a submission for review.
- **Why this matters:** every customer downloads approved codes, so one bad code affects everyone. Review still gates the master; the app user and device are recorded on each submission; every approval names the reviewer.

### 3.1 What a learn request looks like
```
POST /dev/api/v1/ir/codes/learn
Host: mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com
Content-Type: application/json
Authorization: <Cognito access token with smarthome_server/write>
Idempotency-Key: learn-0001

{"device_id":"0f0e1d2c-…","manufacturer":"Samsung","device_type":"TV",
 "model_number":"UA43AU7700","button_id":"POWER_TOGGLE",
 "button_code":{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,
                "bit_length":32,"data":"E0E040BF"}}
```
- The user id is taken from the token (`sub`); a user id in the body is ignored.
- `device_id` is required for app learns; ownership is checked and stored, never used to reject.
- The controller IoT role alias still exists for device credentials, but it no longer authorizes these routes.

## 4. How codes are stored
- **Master code item** (`digilux-ir-codes`):
  - PK `catalog_key` = `MANUFACTURER#DEVICE_TYPE#MODEL`, normalised to uppercase.
  - SK `BUTTON#<BUTTON_ID>`.
  - Holds `button_code`, `code_hash`, `operation_id`, first and last submitting device (legacy `controller_*` names), `submission_count`, timestamps, and the approval: `approved_submission_id`, `approved_by`, `approved_at`.
- **Catalog entries** are written in the same transaction as a model's first approved code:
  - `~CATALOG~#MANUFACTURERS` / `M#<MANUFACTURER>`
  - `~CATALOG~#<MANUFACTURER>` / `D#<DEVICE_TYPE>`
  - `~CATALOG~#<MANUFACTURER>#<DEVICE_TYPE>` / `M#<MODEL>`
  - `~CATALOG~#~TYPE~#<DEVICE_TYPE>` / `M#<MANUFACTURER>` (manufacturers by device type)
- **Manufacturer ids** (`digilux-ir-manufacturers`): PK `~REGISTRY~`, SK `M#<MANUFACTURER>` holds a stable numeric `manufacturer_id`; SK `~NEXT-ID~` is the allocation counter. Ids are allocated when a code is approved (or seeded) and healed on read; `GET /manufacturers` returns `{name, id}` objects. The canonical name stays the key segment in the codes table — no stored code depends on the registry.
- **Submission item** (`digilux-ir-submissions`, PK `submission_id` = hash(model+button+**user_id**)): one row per user per model+button. Holds the code and its master-table key, `review_status` (PENDING or REJECTED), `queued_at`, `user_id`, `first_submitted_by`/`last_submitted_by` (user ids), `device_id`, `device_count`/`devices_sample`, `submission_count`. Indexes: `status-index` (`review_status`, `queued_at`) lists a status oldest first; `user-index` (`user_id`, `catalog_key`) finds one user's PENDING rows for a model (download fallback).
- No scans. Every read is a Query or GetItem; lists page with an HMAC-signed `next_token`.

## 5. Learn and review: one approved code
- **Learn never writes the master table**, under any condition. The learn Lambda's IAM role can only READ the master (the already-approved check and the transaction guard); only the review Lambda can write it.
- **Learn** records the code in `digilux-ir-submissions` and returns **202 `IR_CODE_SUBMITTED`** with a `submission_id` and `review_status`.
  - Row identity is the **user id** (Cognito `sub`) + model + button: the same user learning again overwrites the row (payload replaced, `submission_count`++, `queued_at` refreshed); a different user gets a separate row even for the identical code.
  - Device ids seen for that user's row are tracked in `devices_sample` (bounded) with `device_count`.
  - If the master already has a code for model+button, the learn is ignored (no writes; any user, any namespace) and returns **208 `IR_CODE_ALREADY_APPROVED`** with a success envelope, `data: null` and a message. The condition is re-checked inside the learn transaction so an approval racing a learn wins.
- **Submission states:** `PENDING` or `REJECTED` only. There is no APPROVED or SUPERSEDED row: an approval writes the master and **deletes** the submission row in the same transaction.
- **Approve** (reviewer): writes the master and deletes the row in one transaction.
  - No master yet → the code is inserted and the model appears in the catalog.
  - Same code already the master → nothing changes but the approval details; row deleted.
  - **A different master exists** → refused with **409 `DGIR204` (MASTER_CODE_EXISTS)**, showing both codes. The reviewer either rejects the submission or approves again with `"replace_master": true`. The replaced code is kept in the audit table and as `replaced_code_hash` on the master.
- **Reject** (reviewer, reason required): marks the row REJECTED. The master is untouched.
- **Learning the same row again:**
  - PENDING → payload replaced, counts and `queued_at` refreshed.
  - REJECTED → payload replaced, back to PENDING for review; the earlier rejection stays visible in `last_rejection`.
- **Master user fields (audit):** `created_by_user_id`, `last_learned_by` (user ids), `created_by_device_id`, `approved_by`. One master row per model+button, always unique.
- **Every step is logged and audited:** learn, approve, reject, refused attempts (e.g. approving over a different master) and denied callers each write an app log line (IDs and outcome, no code content), an audit row naming the submitter/device or reviewer, and a CloudWatch metric. A master replacement also emails the alert list. Audit rows are kept 90 days (`auditRetentionDays`).
- **Approved rows are deleted** from the transactional table; the master row and the audit table are the history. Retention per status is set in `infra/config/<env>.json` (`submissionRetentionDays`): REJECTED 90 days, PENDING never expires.
- **Until approval** a learned code is not in the catalog and not shared with other users; the caller's own PENDING codes are returned by download/`GET /codes` as a fallback (see Download).
- **Retries:** the same `Idempotency-Key` replays the original response, for 24 hours. The same key with a different body → 409 `IDEMPOTENCY_KEY_CONFLICT`.

## 6. The IR code (`button_code`)
- `button_code` is an **opaque, vendor-defined JSON object**: stored exactly as sent. There is no hex, format, RAW/DECODED, frequency, bit-length or metadata validation; only a non-empty object is required. Vendors may ship encoded or decoded payloads, with the decode mechanism inside the object (conventionally under `metadata`).
- Example: `{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"E0E040BF","metadata":{"decode":"samsung32"}}`
- **`code_hash`** = SHA-256 of the entire canonical object (nested keys sorted, numbers normalised); `metadata` IS part of the identity: changing it changes the code hash and idempotency fingerprint. There is no `raw_signature` and no jitter tolerance any more: captures compare by exact whole-object hash.
- A code is stored as the exact object sent; a master row holds one unique code per model+button regardless of user or namespace.
- **Air conditioners:** a learned AC button replays the full state that was captured (mode, temperature, fan). A state-based design is still pending.

## 7. Button dictionary
- **112 buttons**, all **COMMON** — manufacturer- and device-type agnostic — imported from the SA product remote mapping (TV, DTH, Amplifier, Projector, Media).
- The SA's numeric `irCodeValue` is carried as `legacy_code` (it may repeat, e.g. Media power 129/130); it is not the operation ID.
- `button_id` (e.g. `TV_POWER`) and `operation_id` (uint16) are permanent, one to one, and never reused. The vocabulary may grow: an unknown learned name becomes `NEW_BUTTON` until a reviewer adds it.
- Naming: requests send the button as `button_id` (learn body, `/codes` filter); every response returns it as `button_name`. The stored attribute is still `button_id`.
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
  `{"success":true,"code":"…","message":"…","data":{…}}`
- **Errors** set `"success":false` and `"data":null`. `"code"` is a structured error code — `DG` (company) + `IR` (module) + class digit + sequence, e.g. `DGIR204` — and `"message"` is the standard message for that code. One mapping, `ERRORS` in `infra/lambda/ir_shared/errors.py` (symbolic name → DGIR code, message, HTTP status, retryability, Retry-After), is the only source. Classes: `0xx` input, `1xx` identity, `2xx` state/conflict, `4xx` throttling, `5xx` server. `"details"` is present when the error has any. There is no `error` or `meta` object; the request id is in the `X-Request-Id` header.

| Method | Route | Caller | Input |
|---|---|---|---|
| GET | `/manufacturers` | app | optional `device_type` code, `limit`, `next_token` |
| GET | `/device-types` | app | `manufacturer` id (optional; omitted returns the five firmware endpoint types as `{id, name}`, paginated with `limit`/`next_token`) |
| GET | `/models` | app | `manufacturer` id, `device_type` code |
| GET | `/buttons` | app | `device_type` code |
| GET | `/codes` | app | `manufacturer` id, `device_type` code, `model_number`, optional `button_id` |
| POST | `/codes/download` | app (`write` scope) | body: same as `/codes`, optional `after_operation_id` |
| POST | `/codes/learn` | app (`write` scope) | body below + header `Idempotency-Key` |
| GET | `/submissions` | reviewer | optional `status` (default `PENDING`), `manufacturer`, `device_type`, `limit` (max 100), `next_token` |
| GET | `/submissions/{submission_id}` | reviewer | — |
| POST | `/submissions/{submission_id}/approve` | reviewer | body: optional `note`, optional `replace_master` (true/false) |
| POST | `/submissions/{submission_id}/reject` | reviewer | body: `reason` (required, up to 500 characters) |
| POST | `/submissions/bulk` | reviewer | body: `action` (`approve`/`reject`), `submission_ids` (1–50), `reason` (reject, required) or `note` (approve, optional) |
| GET | `/review` | anyone | the review web page (static; every call it makes is authorized) |

### Learn — `POST /codes/learn`
- Request (the app sends `device_id`; the user comes from the token):
  ```json
  {"device_id":"0f0e1d2c-…","manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700","button_id":"TV_POWER",
   "button_code":{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"E0E040BF"}}
  ```
- 202 (accepted learn; same user + model + button overwrites their row, a different user gets a new row):
  ```json
  {"success":true,"code":"IR_CODE_SUBMITTED","message":"IR code received and awaiting review",
   "data":{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700","button_name":"TV_POWER","operation_id":1,
           "device_id":"0f0e1d2c-…","device_verified":true,"submitted_by_user_id":"…",
           "action":"SUBMITTED","submission_id":"9c1f0e6a2b7d4c3e8f5a6b7c8d9e0f1a","review_status":"PENDING"}}
  ```
- 208 when the master already has a code for this model+button (ignored, no writes; any user/namespace):
  ```json
  {"success":true,"code":"IR_CODE_ALREADY_APPROVED",
   "message":"This IR code has already been learned and approved. No changes were made.","data":null}
  ```

### 8.1 Review — `/submissions` (reviewer only)
- **List** `GET /submissions?status=PENDING` → oldest first:
  ```json
  {"status":"PENDING","count":1,"next_token":null,
   "submissions":[{"submission_id":"9c1f0e6a…","review_status":"PENDING","manufacturer":"Samsung","device_type":"TV",
                   "model_number":"UA43AU7700","button_name":"TV_POWER","operation_id":1,
                   "master_comparison":"DIFFERS_FROM_MASTER","submission_count":3,"device_count":2,"user_id":"…",
                   "submitted_by":"<user-id>","last_submitted_by":"<user-id>",
                   "first_submitted_at":"…","last_submitted_at":"…","queued_at":"…","reviewed_by":null,"reviewed_at":null}]}
  ```
  `master_comparison` is `NO_MASTER`, `SAME_AS_MASTER` or `DIFFERS_FROM_MASTER`, worked out when the list is read.
- **Detail** `GET /submissions/{id}` adds `button_code`, `devices_sample`, `review_note`, `last_rejection` and the current `master` code. Approved submissions are deleted, so their detail returns 404 `SUBMISSION_NOT_FOUND`.
- **Approve** `POST /submissions/{id}/approve` `{"note":"checked on the TV"}` → 200 `IR_SUBMISSION_APPROVED`, `data.master_action` = `INSERTED`, `ALREADY_MASTER` or `REPLACED`.
- **Approve over a different master** without `replace_master` → 409:
  ```json
  {"success":false,"code":"DGIR204","message":"…","data":null,
   "details":{"submission_id":"9c1f0e6a…",
            "submitted_code":{…},"master_code":{…},"master_approved_by":"…","master_approved_at":"…",
            "hint":"Approve again with replace_master=true to replace it, or reject this submission"}}
  ```
- **Reject** `POST /submissions/{id}/reject` `{"reason":"wrong button captured"}` → 200 `IR_SUBMISSION_REJECTED`.
- **Bulk** `POST /submissions/bulk` `{"action":"reject","submission_ids":["9c1f…","4ab2…"],"reason":"Wrong button"}` → 200 `IR_SUBMISSIONS_BULK_REVIEWED`. Each submission is reviewed on its own (no all-or-nothing) and gets its own audit row:
  ```json
  {"action":"approve","requested":3,"succeeded":1,"failed":2,
   "results":[{"submission_id":"9c1f…","ok":true,"code":"IR_SUBMISSION_APPROVED","review_status":"APPROVED","master_action":"INSERTED"},
              {"submission_id":"4ab2…","ok":false,"code":"DGIR204","message":"…","details":{…}},
              {"submission_id":"77e0…","ok":false,"code":"SUBMISSION_ALREADY_REVIEWED","message":"…","details":{…}}]}
  ```
  Bulk approve **never replaces a master**: a code that differs from its master comes back as `DGIR204` (MASTER_CODE_EXISTS) and is approved on its own with `replace_master`. `replace_master` in a bulk body is a 400.
- **Not a reviewer** → 403:
  ```json
  {"success":false,"code":"DGIR102",
   "message":"Your account is not permitted to review IR codes","data":null,
   "details":{"required":"review","identity":"user","required_group":"admin"}}
  ```

### Download — `POST /codes/download` (same response as `GET /codes`)
- Request: `{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700"}`
- 200:
  ```json
  {"success":true,"code":"IR_CODES_RETRIEVED",
   "data":{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700","code_set_version":1,
           "total_codes":2,"returned_codes":2,"after_operation_id":null,
           "codes":[{"button_name":"TV_POWER","operation_id":1,"code_hash":"55f23a83…",
                     "button_code":{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"e0e040bf","repeat_count":0}},
                    {"button_name":"VOLUME_UP","operation_id":4,"code_hash":"cefc3062…",
                     "button_code":{"format":"RAW","protocol":"RAW","frequency_khz":38,"timing_unit":"us","starts_with":"MARK","data":[9000,4500,561,1683,561],"repeat_count":0}}]}}
  ```
- Codes come in `operation_id` order (pending NEW_BUTTON rows have `operation_id: null`, sorted last). If a response is cut short, resume with `after_operation_id`.
- **Selection (by caller = access-token `sub`):** master rows that are `GENERAL` plus `CUSTOM` master rows whose `last_learned_by` is the caller. If the caller has at least one CUSTOM master row for the model, only those are returned. Otherwise the caller's **PENDING** submission rows for the model (skipping buttons already on master) are appended to the GENERAL master rows. Another user's CUSTOM rows and REJECTED rows are never returned. No matching codes → 200 with an empty `codes` list.

### Catalog — GET routes (`data` shown)
- `/manufacturers?device_type=101` → `{"manufacturers":[{"name":"SAMSUNG","id":1}],"device_type":"TV","next_token":null}`
- `/device-types?manufacturer=1` → `{"manufacturer":"Samsung","device_types":[{"id":101,"name":"TV"}],"next_token":null}` (a type without an endpoint code appears with `"id":null`)
- `/device-types` → `{"device_types":[{"id":100,"name":"AC"},{"id":102,"name":"AUDIO"},{"id":104,"name":"FAN"},{"id":103,"name":"PROJECTOR"},{"id":101,"name":"TV"}],"next_token":null}` (firmware endpoint codes; STB and MEDIA have none yet)
- **Every catalog/code read takes integer ids**: `manufacturer` is the `id` from `/manufacturers`, `device_type` is the endpoint code from `/device-types` (100=AC, 101=TV, 102=AUDIO, 103=PROJECTOR, 104=FAN). Names are accepted only on learn and review payloads.
- `/models?manufacturer=1&device_type=101` → `{"manufacturer":"Samsung","device_type":"TV","models":["UA43AU7700"],"next_token":null}`
- `/buttons?device_type=101&limit=2` → `{"dictionary_version":1,"device_type":"TV","buttons":[{"button_name":"POWER_ON","button_id":35},{"button_name":"POWER_OFF","button_id":36}],"next_token":"v1.k1.…"}` (`button_id` is the firmware button code; null for review-added buttons)
- **Paging:** pass `next_token` back unchanged with the same query to get the next page; `null` means the last page.

### Status codes
- **200 / 202:** success. 202 = learn accepted and waiting for review.
- **400 `DGIR001` (INVALID_REQUEST):** a bad or missing field, or a bad `next_token`.
- **400 `DGIR006` (DEVICE_TYPE_NOT_FOUND):** `device_type` is not one of the endpoint codes; the message is "This device type is not found".
- **400 `DGIR007` (MANUFACTURER_NOT_FOUND):** `manufacturer` is not a known id; the message is "This manufacturer is not found".
- **401 `DGIR101` (AUTHENTICATION_FAILED):** missing, expired or wrong-pool access token.
- **403 `DGIR104` (ACCESS_DENIED):** the token lacks `smarthome_server/write` or another required permission.
- **403 `DGIR103` (CONTROLLER_NOT_AUTHORIZED):** legacy controller-path refusal; not used by the app routes.
- **403 `DGIR102` (REVIEWER_NOT_AUTHORIZED):** a signed-in user outside the reviewer group called a `/submissions` route.
- **404 `DGIR201` (IR_RESOURCE_NOT_FOUND):** no approved codes for the model.
- **404 `DGIR202` (SUBMISSION_NOT_FOUND):** no submission with that id.
- **409:**
  - `DGIR208` `IDEMPOTENCY_KEY_CONFLICT`: send a new key.
  - `DGIR203` `SUBMISSION_ALREADY_REVIEWED`: another reviewer decided first; the details say how.
  - `DGIR204` `MASTER_CODE_EXISTS`: a different master code exists; reject, or approve with `replace_master`.
  - `DGIR205` `BUTTON_DECISION_REQUIRED`: approve with `button_id` or `new_button`.
  - `DGIR206` `BUTTON_ALREADY_EXISTS`: choose the existing button.
- **422:**
  - `DGIR003` `INVALID_BUTTON_ID`: unknown, or not valid for the device type.
  - `DGIR002` `INVALID_BUTTON_CODE`: a malformed code.
- **429 `DGIR401` (RATE_LIMIT_EXCEEDED):** wait for `Retry-After`.
- **5xx or timeout:** retry learn with the same `Idempotency-Key`.

## 9. Encryption
- **In transit:** always HTTPS (TLS 1.2+).
- **At rest:** every table uses a customer-managed KMS key.
- **No response encryption:** responses are plain JSON. Application-level JWE was removed (10 Dec 2026) as not needed; TLS protects them in transit.

## 10. Data sources
- No public IR data is bundled or loaded by this repository. Codes enter the master only through an app-submitted learn and a reviewer's approval.

## 11. Open items
- **Code payload contract with firmware:** `button_code` is opaque (no validation) and the whole object including metadata is identity; firmware/vendor payload conventions still need agreeing.
- **AC state model:** state-based button IDs or protocol state generation.
- **Review:** built (section 5). Still open: whether reviewers get notified of new submissions, and a review screen in the app. The conflicts table and its RED alert no longer receive new rows and can be removed later.
- **Catalog names:** lists return normalised UPPERCASE (`SAMSUNG`), not display names.
- **Logging gap:** the catalog Lambda's log group shows no log streams in dev.
- **Sizing:** load and cost not yet measured. The original planning assumptions were ~120M uploads at 100k devices, peak ~460/s; on-demand DynamoDB covers that.

---

# IR learn & download for the app (HTTPS)

How the Flutter app submits a learned IR code and downloads a model's approved
codes. Dev account `986906626244`, region `ap-south-1`.

**Callers:** the Flutter app, with a Cognito **access token**. Controllers no
longer call these routes; the app receives the captured code and posts it.
Every signed-in user may learn; download is open to signed-in users too.

## Endpoints

| What | Value |
|---|---|
| API base URL | `https://mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com/dev` |
| Auth | `Authorization: <Cognito access token>` (scope `smarthome_server/write`) |
| Content type | `application/json` |

The user id is taken from the token (`sub`). Never send a user id in the body —
a client-supplied one is ignored.

## Learn a code: `POST /api/v1/ir/codes/learn`

Required headers: `Content-Type`, `Authorization`, `Idempotency-Key`
(8–128 chars of `A-Z a-z 0-9 . _ : -`; reuse the same key when retrying the
same learn).

```json
{
  "device_id": "0f0e1d2c-…",
  "manufacturer": "Samsung",
  "device_type": "TV",
  "model_number": "UA43AU7700",
  "button_id": "POWER_TOGGLE",
  "namespace": "GENERAL",
  "button_code": {
    "format": "DECODED",
    "protocol": "SAMSUNG32",
    "frequency_hz": 38000,
    "bit_length": 32,
    "data": "E0E040BF",
    "metadata": {"captured_by": "remote-3"}
  }
}
```

- `device_id` is **required** for app calls. It is the platform device id
  (`digilux_device_data.deviceId`), not the IoT thing name.
- `namespace` is optional; `GENERAL` when absent. A custom namespace is any
  other tag (`A-Z 0-9 _ -`, ≤64).
- `button_id` is the learned button name. An unknown name is accepted as a
  `NEW_BUTTON` submission; it does not fail.
- `button_code` is opaque and stored exactly as sent (no hex/format validation);
  the whole object including `metadata` is the code's identity.
- A learned code is **not** published immediately. It becomes a submission (one
  row per user per model+button; the same user's new learn overwrites it); a
  reviewer approves it into the master table. If the master already has a code
  for model+button the learn is ignored with **208 `IR_CODE_ALREADY_APPROVED`**.

Response `202`:

```json
{"success": true, "code": "IR_CODE_SUBMITTED",
 "data": {"submission_id": "…", "review_status": "PENDING",
          "button_name": "POWER_TOGGLE", "operation_id": 1,
          "button_status": "KNOWN", "namespace": "GENERAL",
          "device_id": "0f0e1d2c-…", "device_verified": true,
          "submitted_by_user_id": "…", "action": "SUBMITTED"}}
```

Device ownership is checked against the user's devices and recorded as
`device_verified`; an unverified device does **not** reject the learn.

## Download a model: `POST /api/v1/ir/codes/download`

```json
{"manufacturer": 1, "device_type": 101,
 "model_number": "UA43AU7700", "button_id": "POWER_TOGGLE",
 "after_operation_id": 12}
```

`button_id` and `after_operation_id` are optional. The response `data` holds
`codes` (each with `button_name`, `operation_id`, `button_code`, `code_hash`,
`namespace`) in `operation_id` order, plus `total_codes` and `returned_codes`.
Selection: GENERAL master rows + the caller's CUSTOM master rows (by
`last_learned_by`); if the caller has no custom master row for the model, the
caller's own PENDING submissions are appended to the GENERAL master rows.
Another user's custom rows and REJECTED rows are never returned; nothing
matching → 200 with an empty list.

## Errors

Error responses set `"success": false`, `"data": null`, `"code"` = a `DGIR###`
code and `"message"` = the standard message. `details` carries specifics.

| Code | HTTP | Meaning |
|---|---|---|
| `DGIR001` | 400 | malformed request or missing field (`details.field`) |
| `DGIR002` | 422 | reserved (button_code is no longer validated) |
| `DGIR003` | 422 | invalid button |
| `DGIR006` | 400 | `device_type` not a firmware endpoint code |
| `DGIR007` | 400 | `manufacturer` not a known id |
| `DGIR101` | 401 | missing/expired token |
| `DGIR104` | 403 | token lacks the required scope |
| `DGIR201` | 404 | no approved codes for the model |
| `DGIR203` | 409 | idempotency key reused with a different payload |
| `DGIR401` | 429 | rate limited; wait for `Retry-After` |
| `DGIR503` | 503 | temporary; retry with the same `Idempotency-Key` |

## Example (Python)

```python
import json, uuid, requests

API = "https://mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com/dev"
TOKEN = "<Cognito access token with smarthome_server/write>"

def call(path, body, idempotency_key=None):
    headers = {"Content-Type": "application/json",
               "Authorization": TOKEN}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return requests.post(API + path, data=json.dumps(body), headers=headers, timeout=15)

key = "learn-" + uuid.uuid4().hex       # reuse for retries of THIS learn
r = call("/api/v1/ir/codes/learn", {
    "device_id": "0f0e1d2c-…",
    "manufacturer": "Samsung", "device_type": "TV",
    "model_number": "UA43AU7700", "button_id": "POWER_TOGGLE",
    "button_code": {"format": "DECODED", "protocol": "SAMSUNG32",
                    "frequency_hz": 38000, "bit_length": 32, "data": "E0E040BF"}},
    idempotency_key=key)
print(r.status_code, r.text[:200])
```

The app's existing sign-in already returns an access token; use that token
directly. Tokens last about an hour; refresh with the refresh token.

---

# IR codes: why DynamoDB, not S3

**Decision:** keep learned and approved IR codes in DynamoDB (`digilux-ir-submissions` and `digilux-ir-codes`).

## The question
Could we store codes as S3 files (one file per model, one bucket for submissions and one for master) instead of a database?

## What decides it
End users submit codes and a reviewer must approve each one. So the core of the system is a **review queue of small records**, not file storage.

| Need | DynamoDB | S3 |
|---|---|---|
| **Approve in one step:** mark the submission APPROVED, write the master code, add catalog entries, supersede the old code | One transaction across up to 100 items: all or nothing | Each object changes atomically, but several objects can't change together. A failure halfway leaves them out of step unless we build our own recovery |
| **Review list:** pending items, oldest first, filtered by brand, paged | One query on a secondary index | Lists keys by prefix only, with no index on the contents. Status inside the object means reading every object; status in the key means copy + delete (no rename) to change it |
| **Many users send the same code** | Atomic counter update on one record, no read first | Read, modify, write back the whole object, retry on collision. The most popular codes get the most contention |
| **Rules such as "approve only if PENDING" or "insert only if no master"** | Conditions checked by the database | The only check is whether the whole object changed; the rules live in our code |
| **Write unit** | One record per button | A whole model file (up to ~100 buttons) rewritten on every approval |
| **Retention:** rejected rows deleted 90 days after review | Expiry time set per record | Lifecycle rules count from object creation, so another job would be needed |
| **Latency per request** | Single-digit ms | Tens of ms; read-modify-write doubles it |

Not deciding factors (solvable in either design): normalising names, audit records, retry logic.

**S3 is the right tool for** large files over 400 KB, whole-file distribution to many readers (CDN), and archives. None of these is our core need.

## Cost (Mumbai, ap-south-1 list prices, 9 Dec 2026)

| Price | DynamoDB on-demand | S3 Standard |
|---|---|---|
| Write | $0.71 / million write units | $5.00 / million PUT, COPY, LIST |
| Read | $0.1425 / million read units | $0.40 / million GET |
| Storage | $0.285 / GB-month (+ $0.228 backup) | $0.025 / GB-month |

| Monthly load | Pilot | Growth | Large |
|---|---:|---:|---:|
| Controllers | 1k | 100k | 1M |
| Learns | 20k | 1M | 10M |
| Approvals + rejections | 5k | 50k | 200k |
| App catalog reads | 100k | 5M | 50M |
| Model downloads | 5k | 300k | 3M |
| **DynamoDB / month** | **$0.38** | **$14** | **$139** |
| **S3 / month** | **$0.68** | **$31** | **$310** |

- S3 costs more here only because each catalog read is a LIST ($5/million). Serving the catalog from static files would bring S3 to about $60/month at the largest load, below DynamoDB.
- Storage is ~20× cheaper per GB on S3; DynamoDB storage can be roughly halved if needed (a slimmer index, the Standard-IA table class).
- **Either way it is under ₹30,000 a month at 1M controllers. Cost is neutral; the technical needs above decide.**

*Storage-layer cost only. Lambda, API Gateway and data transfer are the same in both designs and not included. List prices, not a bill.*

---

# IR Blaster — Infrastructure (AWS CDK)

The IR code repository: the Flutter app submits learned IR codes, a reviewer
approves them into the master table, and the app reads approved codes.
Design and API reference: this document.

**Account** `986906626244` (Digilux dev/POC) · **Region** `ap-south-1`

> **No auto-deploy.** Deploys are manual, after `cdk diff` has been reviewed and
> approved. `cdk synth` and `cdk diff` change nothing in AWS.

```bash
cd infra
source .venv/bin/activate              # cdk.json runs `python3 app.py`
npx aws-cdk@2 diff -c env=dev          # compare with what is deployed
npx aws-cdk@2 deploy --all -c env=dev  # only after approval
python tests/run_all.py                # every test suite, no AWS needed
```

## Stacks

| Stack | Contents |
|---|---|
| `digilux-ir-storage` | KMS key `alias/digilux-ir-data` and 7 DynamoDB tables (below) |
| `digilux-ir-lambda` | 6 Lambdas with their own roles and log groups, SNS topic `digilux-ir-alerts`, the conflict stream consumer and its failure queue |
| `digilux-ir-review-ui` | Private S3 bucket (no public access, HTTPS only) holding the review page `review/index.html` |
| `digilux-ir-api` | REST API `/api/v1/ir/...` (stage `dev`), the Cognito authorizer, and the legacy controller role/alias (unused); `GET /review` serves the review page from the bucket |
| `digilux-ir-alarms` | 22 CloudWatch alarms, all notifying `digilux-ir-alerts` |

### Tables

All on-demand, encrypted with the IR KMS key, retained if the stack is deleted.

| Table | Holds | Written by |
|---|---|---|
| `-codes` | **The master table.** Approved codes (`PK catalog_key = MFR#DEVICE#MODEL`, `SK BUTTON#<id>`) and catalog entries (`~CATALOG~#…`) | `review` (approve) only |
| `-submissions` | Learned codes awaiting or after review (`PK submission_id`, GSI `status-index` on `review_status` + `queued_at`), plus one small marker row per submitting device per code | `learn`, `review` |
| `-buttons` | Button dictionary (`PK button_id`) | `dictionary-bootstrap` |
| `-audit` | SECURITY and BUSINESS audit rows (`PK record_type`, `SK time#request`) | every Lambda |
| `-idempotency` | `Idempotency-Key` claims and stored outcomes, 24 h | `learn` |
| `-ratelimit` | Token buckets per identity and route | every API Lambda |
| `-conflicts` | Conflicts from the earlier direct-write learn; its stream feeds the RED alert. Receives no new rows | — |

### Lambdas and what they may touch

| Lambda | Serves | Master (`-codes`) | `-submissions` |
|---|---|---|---|
| `catalog` | manufacturers, device types, models, buttons | read | **no access** |
| `codes` | `GET /codes`, app download | read | **no access** |
| `learn` | app learn | **no access** | read/write |
| `review` | `/submissions` routes | read/write | read/write |
| `conflictnotifier` | conflict stream → SNS | — | — |
| `dictionarybootstrap` | seeds `-buttons` on deploy | — | — |

These rules are enforced by IAM, not only by code, and checked on every test
run by `tests/test_stacks.py`.

## Callers and authorization

| Caller | Proven by | May |
|---|---|---|
| App user | Cognito **access token** from pool `ap-south-1_h1o8s7257`: `smarthome_server/read` for GETs, `smarthome_server/write` for learn/download (ID tokens are rejected) | read the catalog and codes; learn and download |
| Reviewer | the same access token with `smarthome_server/write`, and the existing group `admin` in `cognito:groups` (`reviewerGroup` in config) | everything an app user may, plus list, approve and reject submissions |
| Viewer | the same access token, for a user whose Cognito `sub` is in `reviewViewers` in config | everything an app user may, plus list and open submissions (read-only) |

- IR creates no Cognito groups. A user outside the reviewer group gets
  `403 DGIR102` on the review routes; a viewer gets it only on approve, reject
  and bulk.
- **Learn and download are app routes.** Every signed-in user may learn; the
  app sends a `device_id`. IR checks ownership best-effort against
  `digilux_device_data` (`userId-index`, `userId = sub`) and records
  `device_verified`; an unknown or unverified device never rejects the learn.
- A user id sent in the body is ignored; the identity is the token's `sub`.
- Controllers do not call the API. The legacy controller role/alias and
  `controller_auth.py` remain in the stack for compatibility but no route
  authorizes them.
- Every denial is audited as SECURITY.

## API

| Method | Path | Caller | Lambda |
|---|---|---|---|
| GET | `/api/v1/ir/manufacturers[?device_type=]` | app | catalog |
| GET | `/api/v1/ir/device-types[?manufacturer=][&limit=&next_token=]` | app | catalog |
| GET | `/api/v1/ir/models?manufacturer=&device_type=` | app | catalog |
| GET | `/api/v1/ir/buttons?device_type=` | app | catalog |
| GET | `/api/v1/ir/codes?manufacturer=&device_type=&model_number=[&button_id=]` | app | codes |
| POST | `/api/v1/ir/codes/download` | app | codes |
| POST | `/api/v1/ir/codes/learn` (header `Idempotency-Key`) | app | learn |
| GET | `/api/v1/ir/submissions[?status=&manufacturer=&device_type=&limit=&next_token=]` | reviewer | review |
| GET | `/api/v1/ir/submissions/{submission_id}` | reviewer | review |
| POST | `/api/v1/ir/submissions/{submission_id}/approve` | reviewer | review |
| POST | `/api/v1/ir/submissions/{submission_id}/reject` | reviewer | review |
| POST | `/api/v1/ir/submissions/bulk` | reviewer | review |
| GET | `/review` | anyone (static page) | S3, read by an API role |

Request and response examples, status codes and error codes:
the architecture/API sections above.

## Learn and review

Learn **never** writes the master table (read-only check of it). Every accepted
learn returns `202 IR_CODE_SUBMITTED` and records a submission: one row per
user + model + button. The same user's new learn overwrites that row (payload,
`submission_count`++, `queued_at` refreshed, device tracked in
`device_count`/`devices_sample`); a different user gets a separate row. If the
master already has a code for model+button the learn is ignored: `208
IR_CODE_ALREADY_APPROVED` (success envelope, `data: null`).

| Review action | Result |
|---|---|
| Approve, no master yet | `INSERTED`: master code and catalog entries written in the same transaction that DELETES the submission row |
| Approve, same code already the master | `ALREADY_MASTER`; row deleted |
| Approve, a different master exists | `409 MASTER_CODE_EXISTS`, both codes in the error details |
| Approve with `"replace_master": true` | `REPLACED`; old code kept in the audit row and `replaced_code_hash`; row deleted |
| Reject (`reason` required) | row REJECTED; master untouched |
| Rejected row learned again by the same user | payload overwritten, reopened PENDING, `last_rejection` kept |

There are no APPROVED or SUPERSEDED rows in the transactional table. Retention
is `submissionRetentionDays` in config (`REJECTED`: 90 days TTL on `expires_at`;
PENDING never expires).

### Code namespace

Every code has a `namespace`: `GENERAL` by default, or a custom tag (1–64
characters of `A-Z 0-9 _ -`, stored upper-case) for codes that are specific to
one customer.

| Where | How the tag is set |
|---|---|
| Learn body `"namespace"` (optional) | Recorded on the submission. Absent or empty means `GENERAL`. Overwrites take the latest learn's tag. A different tag under the same `Idempotency-Key` is a new request (409), not a replay. |
| Approve body `"namespace"` (optional; bulk approve too) | Overrides the submission's tag. Without it, the master gets the submission's tag (`INSERTED`, `REPLACED`), or keeps its own (`ALREADY_MASTER`). The applied tag is also stored on the submission and in the approval audit row. |

GET `/codes` and download return `namespace` on every code. Master codes stored
before this feature have no attribute and read as `GENERAL`. Download returns
all GENERAL master codes plus the caller's own CUSTOM master codes
(`last_learned_by` = caller); another user's custom codes are not returned.

Code: `lambda/ir_shared/submissions.py`, `lambda/learn/handler.py`,
`lambda/review/handler.py`.

### Learned button names

Learn accepts **any** button name; the reviewer decides what it is. The name is
normalised (upper-case, spaces, `-`, `.` and `/` become `_`: `"pwr btn"` →
`PWR_BTN`; 1–64 of `A-Z 0-9 _`). The device type must still be one of the seven
(`Unknown device_type` → 400).

| Learned name | Learn returns | Approve |
|---|---|---|
| A dictionary button for this device type | `button_status: KNOWN`, its `operation_id` | as before |
| A name a reviewer corrected before (an alias) | `KNOWN`, the corrected button and its `operation_id` | as before |
| Anything else | `button_status: NEW_BUTTON`, `operation_id: null` | needs a decision, else `409 BUTTON_DECISION_REQUIRED` |

Learn responses also carry `learned_button_name` (what the app sent).

The reviewer's decision, in the approve body:

| Body | Effect |
|---|---|
| `"button_id": "TV_POWER"` | Saved under that existing button. If the learned name isn't a button itself, an alias is stored so the next learn of it maps automatically. A different master at that button is still `409 MASTER_CODE_EXISTS`. Unknown button → 422. |
| `"button_id": "X", "add_device_type": true` | As above, for a button that doesn't yet apply to this device type: the device type is added to it. |
| `"new_button": {"display_name": "Hotstar", "device_types": ["TV", "STB"], "button_id"?: "HOTSTAR"}` | Added to the dictionary with the next `operation_id` from 10000 up (seed buttons stay below 10000), for the device types chosen (must include the code's). `button_id` renames it; default is the learned name. A name already in the dictionary → `409 BUTTON_ALREADY_EXISTS`. |

The button, alias or device-type change is written in the same transaction as
the master code, so it exists exactly when the code does. The submission then
points at the approved button; `learned_button_id` and `button_decision`
(`AS_LEARNED`, `CORRECTED`, `DEVICE_TYPE_ADDED`, `NEW_BUTTON_CREATED`) stay on it
and in the approval audit row. Bulk approve never makes a button decision:
NEW_BUTTON submissions come back `BUTTON_DECISION_REQUIRED`. Reviewer-added
buttons reach `GET /buttons` within the catalog's 5-minute cache.

## Logs, audit and metrics

Every request goes through `ir_shared/middleware.py`, which logs it (route,
status, result code, latency; body key names only, never values), checks
identity and rate limit, maps errors to the standard envelope, audits denials
and emits metrics.

| Event | Log line | Audit row (BUSINESS unless noted) | Metric |
|---|---|---|---|
| Learn accepted | `code submitted for review` | `codes:learn` / `SUBMITTED` | `CodeSubmitted` |
| Learn ignored (master exists) | `learn ignored: master already exists` | `codes:learn` / `ALREADY_APPROVED` | `CodeAlreadyApproved` |
| Approve | `submission approved` | `codes:review` / `APPROVED` (old code too, on a replace) | `SubmissionApproved`, `MasterReplaced` |
| Reject | `submission rejected` | `codes:review` / `REJECTED` | `SubmissionRejected` |
| Approve or reject refused (409/404) | `review refused` | `codes:review` / `REFUSED` with the reason | `ReviewRefused` |
| Caller refused (401/403) or throttled (429) | `request rejected` | SECURITY | `AuthDenied`, `RateLimited` |

- Log lines carry IDs and outcomes, never code content; `button_code` and
  credentials are redacted wherever they appear.
- Metrics (namespace `DigiluxIR`) are published under `{Environment}` and
  `{Environment, Route}`; the alarms watch `{Environment}`.
- `digilux-ir-master-replaced` emails on every master replacement. The other
  alarms cover API 5xx, Lambda errors, throttles and p99 latency, auth denials,
  throttling, rate-limiter and audit-write failures, and the conflict notifier.
- Audit rows expire after `auditRetentionDays` (90).

## Behaviour worth knowing

- **Idempotency.** Learn requires `Idempotency-Key`. A retry with the same key
  replays the stored response for 24 h; the same key with a different body is
  `409 IDEMPOTENCY_KEY_CONFLICT`. The submission and the stored outcome are
  written in one transaction.
- **Rate limiting.** Token bucket per identity and route in `-ratelimit`
  (`burst` capacity, `limit`/s refill), on for every API Lambda, fail-closed
  when the limiter is unavailable. API Gateway also throttles: 20 req/s
  (burst 40), learn 10 req/s (burst 20).
- **Pagination.** `next_token` is HMAC-signed with the `digilux-ir-pagination`
  secret and bound to the route and query; a tampered or mismatched token is
  `400`.
- **Download size.** A model's response is capped at 5 MB; beyond it the API
  returns `PAYLOAD_TOO_LARGE` and asks for single buttons. `after_operation_id`
  resumes a partial download.
- **No response encryption.** Responses are plain JSON over HTTPS (TLS);
  tables are encrypted at rest with the IR KMS key. Application-level JWE was
  removed as not needed.
- **Rollback.** Every Lambda publishes a version behind alias `live`; rolling
  back is repointing the alias.

## Review web page

`review_ui/index.html` is the whole page: sign-in, the pending list with
search, column filters and sorting, bulk approve/reject, and a detail panel.
`review_ui/render.py` fills in the settings (Cognito client, reviewer group,
logo) at synth time and computes a Content-Security-Policy that allows only
the page's own script and style, calls to itself and Cognito, and `data:`
images. The policy is stored as object metadata and returned by the API.

- **URL:** the `ReviewPageUrl` output of `digilux-ir-api` (`https://<api>/dev/review`).
- **Who:** any user in `reviewerGroup` reviews. Users listed in
  `reviewViewers` see the same page marked "View only", with no selection,
  bulk bar or Approve/Reject. Everyone else sees "No access".
- **Bulk:** the page sends up to 50 ids per `/submissions/bulk` call. Approving
  skips codes that differ from their master; those are approved one at a time
  from the detail panel with "Replace the existing master code".
- **Locally:** `./.venv/bin/python tools/local_api.py --demo-submissions 120 --review-viewer tester`,
  then open `http://127.0.0.1:8000/review` (any name signs in; `tester` with
  Groups empty is view-only).

## Button dictionary

`lambda/ir_shared/button_dictionary.py` is the seed; at runtime the API reads
the `-buttons` table. To change it: edit the seed, bump `dictionaryVersion` in
`config/<env>.json`, deploy. The bootstrap adds new buttons, deactivates removed
ones (never deletes) and **aborts if an existing `operation_id` would be bound
to a different button**, because that ID is a firmware contract.

Buttons added in review (`origin: REVIEW`, ids 10000+), aliases (`~ALIAS~#<name>`)
and the id counter (`~NEXT-OPERATION-ID~`) live in the same table. A deploy never
deactivates or renumbers them; a seed entry that gives a review button another
`operation_id` aborts the deploy. To make a review button part of the seed, add it
with the same `operation_id`.

## Configuration (`config/<env>.json`)

| Key | Meaning |
|---|---|
| `reviewerGroup` | Cognito group allowed to review (`admin`) |
| `reviewViewers` | read-only viewers: `[{"email": ..., "sub": ...}]`. Only the Cognito `sub` (UUID) is used, since users can change their email; the email is a label. A malformed sub fails synth. Find a sub with `aws cognito-idp admin-get-user`. |
| `reviewUiCognitoClientId` | Cognito app client the review page signs in with (`digilux`; password sign-in, no secret) |
| `reviewUiLogoFile`, `reviewUiLogoAlt` | Logo shown on the review page (path relative to `infra/`; png/jpg/svg/webp, under 200 KB), embedded into the page at deploy |
| `submissionRetentionDays` | Days kept per status; `null` = keep (`REJECTED: 90`; PENDING never expires) |
| `auditRetentionDays` | Days audit rows are kept (90) |
| `verifyController`, `subscriptionsTable`, `controllerThingTypes` | Legacy controller checks (no route uses them) |
| `lambdaSettings.<fn>` | `memory`, `timeout`, `reservedConcurrency`, `rateLimitEnabled` per Lambda |
| `readRateLimit`, `readBurstLimit` | API Gateway stage throttling |
| `rateLimits.<fn>` | `limit`/`burst` for each API Lambda's token bucket (`learn` also sets the gateway method throttle) |
| `rateLimitAggregate`, `rateLimitFailClosed`, `rateLimitTtlSeconds` | Per-identity limiter |
| `alertEmails` | Alert recipients; synth fails if empty |
| `dictionaryVersion` | Button dictionary version to apply |
| `logRetentionDays`, `logLevel` | Lambda logs |
| `vpc` | Optional VPC attachment; off, because the subnets would need a route to Secrets Manager and IoT Core |

**Secret that must exist before deploy:** `digilux-ir-pagination`
(`{"k1": "<base64url 32-byte key>"}`).

## Deliberate choices

- **A dedicated REST API**, not new routes on the platform API `ds6nxf8ac5`:
  that API is deployed from another stack, and adding routes from CDK would
  drop the live routes CDK doesn't know about.
- **No SQS in the alert path:** the account's SQS consumers have been left
  disabled before, so the notifier reads the DynamoDB stream directly.
- **No load model:** the planning figure of ~460 writes/s is unmeasured; alarms
  use errors and outcomes, not throughput.

## Open before production

- Live IoT things have no `thingTypeName`, so the thing-type check passes
  through when the type is unset. Tighten once provisioning sets a type.
- See also the open-items section above.

## Tests

`tests/run_all.py` runs all 16 suites (774 checks) against moto, plus the
synthesized stacks; details in the Tests section below. Local end-to-end runs:
`tools/local_api.py` with the collections in `postman/`.

---

# Test suites

```bash
cd infra
./.venv/bin/python tests/run_all.py        # all suites, one summary
./.venv/bin/python tests/test_review.py    # one suite
```

**774 checks across 16 suites.** No AWS account is needed:
DynamoDB, SNS, IoT and Secrets Manager are **moto**, and the stacks are
synthesized in-process. Real-service emulation is deliberate: moto rejects
parameters a hand-written stub would accept.

| Suite | Checks | Covers |
|---|---:|---|
| **Review and learn** | | |
| `test_review.py` | 224 | Reviewer group only (403 `REVIEWER_NOT_AUTHORIZED`, group-claim formats, configurable group); read-only viewers by sub; per-user rows (same user overwrite, different user separate), device sample/count, approve INSERTED / ALREADY_MASTER / `MASTER_CODE_EXISTS` / REPLACED with row deletion, reject and reopen, namespaces, learned button names, bulk review, races, logs/metrics/audit, retention |
| `test_controller_auth.py` | 62 | Controller routes end to end: who counts as a controller (other role, account, IAM user, non-certificate, unknown or orphan certificate → 401), `X-Controller-Id`, app token can't learn or bulk-download, learn → submission → reviewer approves/rejects → download, forged body identity ignored, registry refusals, plain JSON download |
| `test_handlers.py` | 90 | Catalog, codes and learn handler branches; learn audit, log and metric; dictionary reads; pagination edges |
| `test_idempotency.py` | 21 | `Idempotency-Key` state machine, FAILED recovery, lease reclaim |
| `test_registry.py` | 13 | Registered controller: IoT thing, certificate and subscription states |
| **Infrastructure** | | |
| `test_stacks.py` | 84 | Synthesized CloudFormation: no response-encryption settings, learn has no master-table access, catalog/codes can't reach submissions, review is the only master writer, controller role can't invoke review routes, authorizers per route, submissions table settings, review Lambda config and logging, alarms; review page: no CloudFront, private HTTPS-only bucket, CSP as object metadata, `/review` the only unauthenticated route, page role reads only the page, bulk route on Cognito; page rendering: CSP hash, logo from config; viewer subs reach the review Lambda, malformed `reviewViewers` fails synth |
| **Shared modules** | | |
| `test_middleware.py` | 54 | Request pipeline: identity, permission, validation, error envelope, redaction, rate-limit gating, replay of stored outcomes |
| `test_shared_branches.py` | 49 | Logging and redaction, metric dimension sets, response sizing, validation edges, DECODED bit widths |
| `test_acceptance.py` | 21 | RAW tolerance, code validation, token bucket, alert storm recovery |
| `test_failure_paths.py` | 30 | Outages of Secrets Manager, IoT and DynamoDB; transaction errors |
| `test_repository_integration.py` | 28 | Direct master writes used by review approvals (insert, update, conflict), catalog entries, reconcile, manufacturers by device type and id allocation |
| `test_backfill_manufacturer_ids.py` | 7 | Deterministic alphabetical allocation, dry run writes nothing, second run is a no-op |
| `test_dictionary.py` | 22 | Button definitions, applicability, migration rules |
| `test_bootstrap.py` | 38 | Dictionary deploy-time resource: response contract, downgrade/rebind refusal, deactivation, delete |
| **Conflict alerts** | | |
| `test_conflict_notifier.py` | 16 | Alert selection, cap, digest, delivery audit |
| `test_notifier_failures.py` | 17 | SNS retry classes, dedup store outage, lease reclaim, digest failure |

`tests/_callers.py` sends a test event marked as a controller through the
middleware with a certificate-verified controller identity, the way production
resolves it from the AWS signature (proved end to end in
`test_controller_auth.py`); other events go through the handler as a signed-in
user.

Coverage:

```bash
./.venv/bin/python -m coverage run --append tests/test_<name>.py
./.venv/bin/python -m coverage report
```

Known flake: `test_acceptance.py` "concurrent spends do not overspend the
bucket" can fail under `coverage run`, which slows the threads it races. It
passes on a rerun.

---

# Postman collections

Two collections, maintained directly as JSON (there is no generator).

| Collection | Target | Who it acts as |
|---|---|---|
| `digilux-ir-dev` | the **deployed** API in the dev account | app user and reviewer (Cognito **access tokens**); learn and download are app routes |
| `digilux-ir-local` | `tools/local_api.py` on your machine | app user, reviewer and a simulated controller, via headers |

The three callers:

- **App user**: the mobile app acting for a person. Cognito-authenticated; reads the
  catalog and codes, and invokes `POST /codes/learn` and `/codes/download` with the
  `smarthome_server/write` scope.
- **Reviewer**: a signed-in user in the Cognito group `admin`. Lists learned codes
  and approves or rejects them; only approved codes reach download and the catalog.
- **Controller (local only)**: the local collection can simulate a device with the
  `X-Local-Certificate` header. In the deployed API, controllers do not call IR.

## Before importing: remove older copies

There is one file per target; each collection carries its own defaults, so no
environment file is needed. In Postman, delete every Digilux IR collection and
environment first (including the old "Digilux IR dev" / "Digilux IR local"
environments), then import only the files below. The files carry no fixed IDs, so re-importing creates a
second copy rather than replacing the first.

## Dev (deployed): `digilux-ir-dev`

The API accepts Cognito **access tokens** only; an ID token gets **401**. Cognito
issues the platform scopes (`smarthome_server/read|write`) only through the OAuth
endpoints, so each role signs in once with a browser:

```bash
cd infra
./.venv/bin/python tools/oauth_login.py app        # an app user, not in admin
./.venv/bin/python tools/oauth_login.py reviewer   # a user in the admin group
```

Each run writes an access token and a refresh token into
`.local/postman/digilux-ir-dev-ready.postman_environment.json`, so re-import that
environment after logging in. The collection then refreshes the access token from
the refresh token by itself, in Postman and in newman (typically for 30 days).

- **App and reviewer requests:** send `{{accessToken}}` / `{{reviewerAccessToken}}`,
  refreshed from `{{refreshToken}}` / `{{reviewerRefreshToken}}`.
- **Learn/download requests:** send `{{accessToken}}` and a `device_id`
  (`{{deviceId}}`); no client certificate is involved.

Every default (URL, client id, role alias and so on) is built into the collection, so
it works without choosing an environment.

### Quickest path: everything filled in for you
```bash
cd infra
./.venv/bin/python tools/dev_test_controller.py postman-env    # writes the environment
./.venv/bin/python tools/oauth_login.py app                    # once per role
./.venv/bin/python tools/oauth_login.py reviewer
```
Then in Postman:
1. Import `postman/digilux-ir-dev.postman_collection.json` and
   `.local/postman/digilux-ir-dev-ready.postman_environment.json`.
2. Select the **Digilux IR dev (ready)** environment.
3. Run the collection, or click any request.

The environment holds the Cognito refresh/access tokens and app logins. The old
controller credentials in it are no longer used by the dev collection.

### Without the helper
- **App and reviewer requests:** the same `tools/oauth_login.py` commands; the tokens
  live in the environment the tool updates.


| Folder | Requests | Notes |
|---|---:|---|
| 1. App: learn | 7 | submit → 202, replay, a different code for the same button → 202 (own submission), key reuse 409, unknown device type 400, opaque code 422, missing key 400 |
| 2. Reviewer: approve or reject | 7 | list pending, detail, approve, approve over a different master → 409 `MASTER_CODE_EXISTS`, reject without reason → 400, reject, unknown → 404 |
| 3. App: download | 3 | model, cursor, unknown model 404 |
| 4. App: catalog | 10 | manufacturers, manufacturers for a device type, device types (by manufacturer), all device types (no filter), all device types pages 1+2, models, buttons, next page, GET codes |
| 5. Security and errors | 8 | no token → 401, app token on learn/download → 403, non-reviewer on `/submissions` → 403 `REVIEWER_NOT_AUTHORIZED`, 4 validation errors |
| 6. Namespaces | 12 | learn tagged `acme` → ACME, untagged → GENERAL; detail shows the tag; approve keeps it, approve with `"namespace": "beta"` re-tags; GET codes and download return ACME / BETA / GENERAL; older codes read GENERAL; invalid tag → 400; same key + other tag → 409. Needs an app write token and a reviewer. Each run learns into a new test model `IR-NS-<time>` under `DigiluxTest` / `TV` |
| 7. Learned buttons | 9 | learn `"pwr btn"` → 202 `NEW_BUTTON` (no `operation_id`); approve without a decision → 409 `BUTTON_DECISION_REQUIRED`; approve with `"button_id": "TV_POWER"` → saved under it; learn `"PWR-BTN"` again → `KNOWN` via the alias; unknown `button_id` → 422; reject (clean-up); learn and approve `ZZ_POSTMAN_TEST` as a `new_button` → `operation_id` ≥ 10000; GET codes shows both. The first run in dev permanently adds the button `ZZ_POSTMAN_TEST` and the alias `PWR_BTN` → `TV_POWER`; later runs take the `KNOWN` path. New test model `IR-BTN-<time>` per run |

Learn no longer writes the master table: a learned code reaches download only after
folder 2 approves it. Folder 2 can be re-run: an approval made by an earlier run
answers 409 `SUBMISSION_ALREADY_REVIEWED`, which the test accepts.

Dev requests use a clearly-test model (`DigiluxTest` / `TV` / `IR-POSTMAN-1`), so runs
never touch real catalog entries. Change `manufacturer` / `modelNumber` to read real
data.

**What the app needs:** a Cognito access token with `smarthome_server/write`, and a `device_id` the user owns (ownership is checked best-effort).
- No encryption key: responses are plain JSON over HTTPS.



## Local: `digilux-ir-local`

```bash
cd infra
./.venv/bin/python tools/local_api.py --verify --rate-limit
```

| Folder | Requests | Notes |
|---|---:|---|
| 1. App: learn | 7 | as in dev |
| 2. Reviewer: approve or reject | 7 | as in dev; `X-Local-Groups: admin` stands for the group claim |
| 3. App: download | 3 | as in dev |
| 4. App: catalog | 7 | as in dev, now with data |
| 5. Security | 6 | another IAM role → 401, non-certificate signer → 401, unsigned → 403, app user learns without device_id → 400; app user may download, non-reviewer on `/submissions` → 403 |
| 6. Errors and limits | 4 | validation errors |

**Run in order.** Learn submits codes, the reviewer approves them, then the reads see them.

`X-Local-Certificate: {{controllerId}}` stands in for the signature. The harness passes
the identity API Gateway would pass after verifying it, and the real Lambda proves the
certificate belongs to a controller.

## Expected results

- **Local under newman:** 34 requests, 64 assertions, 0 failures.
- **Dev under newman:** 56 requests, 108 assertions, 0 failures.

---

# Local API harness

Run the real Lambda handlers behind real HTTP, with moto standing in for
DynamoDB, SNS, Secrets Manager and IoT. No AWS account, no deploy, no Docker.

```bash
./.venv/bin/python tools/local_api.py
./.venv/bin/python tools/local_api.py --verify              # IoT + subscription checks
./.venv/bin/python tools/local_api.py --rate-limit          # token bucket on
./.venv/bin/python tools/local_api.py --verify --rate-limit --port 8000
./.venv/bin/python tools/local_api.py --demo-submissions 120   # data for the review page
```

The review web page is served at `http://127.0.0.1:8000/review`. Locally any
name signs in; the groups box sets `X-Local-Groups` (leave `admin` to review).
`--review-viewer NAME` (repeatable) makes NAME a read-only viewer: sign in as
NAME with the groups box empty.
`--demo-submissions N` learns about N codes through the real handlers, with
repeats, a few approved masters and some codes that differ from them.

The server binds `127.0.0.1` only and seeds itself on start: the full button
dictionary, the pagination secret, and two registered
controllers — `demo-controller` and `other-controller` — each with a thing, an active certificate, a policy and an ACTIVE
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
curl -s "$B/api/v1/ir/codes?manufacturer=1&device_type=101&model_number=UA43AU7700"
```

## What this proves and what it does not

**Proves:** request parsing, validation, authorization (including the reviewer
group), idempotency, the learn → review → download flow, catalog consistency, rate limiting, and the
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

**Always restart after changing flags:** handler modules read configuration
at import time, so the flags only take effect on a fresh process.

## Known local-only differences

- moto's DynamoDB does not enforce `ReturnValuesOnConditionCheckFailure`; the
  limiter degrades to its local counter when a call fails there.
- `MessageDeduplicationId` behaviour is not replicated; SNS parameter validity
  *is* (moto rejects FIFO parameters on a standard topic, which is how that
  defect was originally found).
- The bootstrap migration's final `ResponseURL` PUT is skipped; the migration
  logic itself runs.

---

## Swagger / OpenAPI

- Contract: `infra/openapi/openapi.json` (OpenAPI 3.1), covering every route,
  the auth model (`x-scopes`), request/response schemas, the `DGIR###` errors
  and examples.
- UI: `GET /docs` on the API, served from the same private bucket as `/review`.
  "Authorize" takes a Cognito access token (paste one from the app or
  `tools/oauth_login.py`).
- Drift test: `infra/tests/test_openapi.py` compares the spec's paths, methods,
  auth and scopes with the synthesized API, so the document cannot silently
  diverge from the deployed routes.
