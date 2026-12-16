# IR Blaster — Cloud Architecture

**Status (8 Dec 2026):** built, deployed to dev (account `986906626244`, `ap-south-1`) and passing end to end in Postman.
**Review of learned codes (sections 5 and 8.1): built and tested locally, not yet deployed to dev.**
- Infrastructure code: `infra/` (AWS CDK).
- Controller integration guide: `docs/controller-https-api.md`.
- Postman collections: `infra/postman/`.

## 1. What it does
- A controller learns an IR code from a physical remote and uploads it, one button at a time.
- The upload does **not** go into the library directly. It waits in a review queue until a reviewer approves it.
- The cloud keeps **one shared library** (the master table): one approved code per manufacturer + device type + model + button.
- Any other controller downloads a model's codes once, stores them in flash and replays them offline.
- The mobile app only **reads** (catalog, button list, codes). Controllers **submit** codes; only a reviewer (Cognito group `admin`) puts a code into the master table.

```mermaid
flowchart LR
 R[Physical remote] -->|IR| C[Controller]
 C -->|device cert, mTLS| P[IoT credentials provider]
 P -->|1-hour AWS credentials| C
 C -->|SigV4: learn, download| G[API Gateway]
 A[Mobile app] -->|Cognito token: GET routes| G
 V[Reviewer, group admin] -->|Cognito token: submissions| G
 G -->|learn| Q[(submissions)]
 G -->|approve| M[(master: codes)]
 G -->|download, catalog| M
```

## 2. What is deployed
- **Stacks:** `digilux-ir-storage`, `digilux-ir-lambda`, `digilux-ir-review-ui`, `digilux-ir-api`, `digilux-ir-alarms`.
- **Review web page:** `https://<ir-api>/dev/review`. It is one HTML file in a private S3 bucket (`digilux-ir-review-ui`), served over HTTPS by the IR API itself. There is no CloudFront and the bucket is not public. The page and the API share one origin, so no CORS is opened. Sign-in is Cognito (app client `digilux`); only the `admin` group can use it.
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
- **App user:** a Cognito **access token** from the existing pool (`ap-south-1_h1o8s7257`) carrying the platform scope `smarthome_server/read`. ID tokens are rejected (401). Read-only: the five GET routes.
- **Reviewer:** the same access token with the `smarthome_server/write` scope, and a user in the existing Cognito group **`admin`** ("Application administrators"; the group name is `reviewerGroup` in `infra/config/<env>.json`). Only reviewers may list, approve or reject submissions. Anyone else gets **403 `DGIR102` (REVIEWER_NOT_AUTHORIZED)**.
- **Viewer:** the same access token, for a user whose Cognito `sub` is listed in `reviewViewers` in `infra/config/<env>.json`. Viewers may list and open submissions but not approve, reject or bulk-review (403 `DGIR102`, REVIEWER_NOT_AUTHORIZED). No Cognito group is involved; adding a viewer is a config change and a deploy.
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
- **Why this matters:** every customer downloads the approved code, so one bad code affects everyone.
  - A stolen app login can't write.
  - A lost or cloned device can be switched off by deactivating its certificate.
  - Every submission names the exact controllers, and every approval names the reviewer.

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
- **Master code item** (`digilux-ir-codes`):
  - PK `catalog_key` = `MANUFACTURER#DEVICE_TYPE#MODEL`, normalised to uppercase.
  - SK `BUTTON#<BUTTON_ID>`.
  - Holds `button_code`, `code_hash`, `operation_id`, first and last controller, `submission_count`, timestamps, and the approval: `approved_submission_id`, `approved_by`, `approved_at`.
- **Catalog entries** are written in the same transaction as a model's first approved code:
  - `~CATALOG~#MANUFACTURERS` / `M#<MANUFACTURER>`
  - `~CATALOG~#<MANUFACTURER>` / `D#<DEVICE_TYPE>`
  - `~CATALOG~#<MANUFACTURER>#<DEVICE_TYPE>` / `M#<MODEL>`
  - `~CATALOG~#~TYPE~#<DEVICE_TYPE>` / `M#<MANUFACTURER>` (manufacturers by device type)
- **Manufacturer ids** (`digilux-ir-manufacturers`): PK `~REGISTRY~`, SK `M#<MANUFACTURER>` holds a stable numeric `manufacturer_id`; SK `~NEXT-ID~` is the allocation counter. Ids are allocated when a code is approved (or seeded) and healed on read; `GET /manufacturers` returns `{name, id}` objects. The canonical name stays the key segment in the codes table — no stored code depends on the registry.
- **Submission item** (`digilux-ir-submissions`, PK `submission_id`): the code and its master-table key, `review_status`, `queued_at`, `submission_count`, `controller_count`, `controllers_sample`, first and last controller, and after review `reviewed_by`, `reviewed_at`, `review_note`, `master_action`. Index `status-index` (`review_status`, `queued_at`) lists a status oldest first.
- No scans. Every read is a Query or GetItem; lists page with an HMAC-signed `next_token`.

## 5. Learn and review: one approved code
- **Learn never writes the master table**, under any condition. The learn Lambda's IAM role has no access to it at all; only the review Lambda can write it.
- **Learn** records the code in `digilux-ir-submissions` and returns **202 `IR_CODE_SUBMITTED`** with a `submission_id` and `review_status`.
  - One row per model + button + code: the same code from several controllers is one row with `submission_count` (every learn), `controller_count` (distinct controllers, exact) and `controllers_sample` (the first 50 controller IDs, so the row stays small).
  - A different code for the same button is a separate row, so the reviewer sees the alternatives side by side.
  - RAW captures that differ only by timing jitter count as the same code.
- **Submission states:** `PENDING` → `APPROVED` or `REJECTED`. An approved row becomes `SUPERSEDED` when a later approval replaces its master code.
- **Approve** (reviewer): marks the row APPROVED and writes the master in one transaction.
  - No master yet → the code is inserted and the model appears in the catalog.
  - Same code already the master → nothing changes but the approval details.
  - **A different master exists** → refused with **409 `DGIR204` (MASTER_CODE_EXISTS)**, showing both codes. The reviewer either rejects the submission or approves again with `"replace_master": true`. The replaced code is kept in the audit table and on its own (now SUPERSEDED) submission row.
- **Reject** (reviewer, reason required): marks the row REJECTED. The master is untouched.
- **Learning the same code again:**
  - PENDING or APPROVED → only the count and last controller change.
  - REJECTED or SUPERSEDED → back to PENDING for review; the earlier rejection stays visible.
- **Every step is logged and audited:** learn, approve, reject, refused attempts (e.g. approving over a different master) and denied callers each write an app log line (IDs and outcome, no code content), an audit row naming the controller or reviewer, and a CloudWatch metric. A master replacement also emails the alert list. Audit rows are kept 90 days (`auditRetentionDays`).
- **Rows are kept** after review as the history of who sent and who approved each code. Retention per status is set in `infra/config/<env>.json` (`submissionRetentionDays`): APPROVED kept forever, REJECTED and SUPERSEDED 90 days, PENDING never expires.
- **Until approval** a learned code is not in download, `GET /codes` or the catalog, for any controller including the one that learned it. That controller still has the code locally.
- **Retries:** the same `Idempotency-Key` replays the original response, for 24 hours. The same key with a different body → 409 `IDEMPOTENCY_KEY_CONFLICT`.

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
  - `code_hash`: SHA-256 of the canonical code. Decides whether a submission is the same code as another or as the master, and lets a controller skip unchanged codes.
- **Canonical form:** DECODED hex is lowercased and padded to `bit_length`. RAW is stored as protocol `RAW` with `frequency_khz`, plus a `raw_signature` (timings rounded to 100 µs) so captures that differ only by jitter count as the same code. DECODED codes have no `raw_signature`.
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
| GET | `/manufacturers` | app | optional `device_type`, `limit`, `next_token` |
| GET | `/device-types` | app | `manufacturer` (optional; omitted returns every supported type, paginated with `limit`/`next_token`) |
| GET | `/models` | app | `manufacturer`, `device_type` |
| GET | `/buttons` | app | `device_type` |
| GET | `/codes` | app | `manufacturer`, `device_type`, `model_number`, optional `button_id` |
| POST | `/codes/download` | controller | body: same as `/codes`, optional `after_operation_id` |
| POST | `/codes/learn` | controller | body below + header `Idempotency-Key` |
| GET | `/submissions` | reviewer | optional `status` (default `PENDING`), `manufacturer`, `device_type`, `limit` (max 100), `next_token` |
| GET | `/submissions/{submission_id}` | reviewer | — |
| POST | `/submissions/{submission_id}/approve` | reviewer | body: optional `note`, optional `replace_master` (true/false) |
| POST | `/submissions/{submission_id}/reject` | reviewer | body: `reason` (required, up to 500 characters) |
| POST | `/submissions/bulk` | reviewer | body: `action` (`approve`/`reject`), `submission_ids` (1–50), `reason` (reject, required) or `note` (approve, optional) |
| GET | `/review` | anyone | the review web page (static; every call it makes is authorized) |

### Learn — `POST /codes/learn`
- Request:
  ```json
  {"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700","button_id":"TV_POWER",
   "button_code":{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"E0E040BF"}}
  ```
- 202 (every accepted learn; `review_status` is `APPROVED` if this exact code is already approved):
  ```json
  {"success":true,"code":"IR_CODE_SUBMITTED","message":"IR code received and awaiting review",
   "data":{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700","button_name":"TV_POWER","operation_id":1,
           "action":"SUBMITTED","submission_id":"9c1f0e6a2b7d4c3e8f5a6b7c8d9e0f1a","review_status":"PENDING"}}
  ```

### 8.1 Review — `/submissions` (reviewer only)
- **List** `GET /submissions?status=PENDING` → oldest first:
  ```json
  {"status":"PENDING","count":1,"next_token":null,
   "submissions":[{"submission_id":"9c1f0e6a…","review_status":"PENDING","manufacturer":"Samsung","device_type":"TV",
                   "model_number":"UA43AU7700","button_name":"TV_POWER","operation_id":1,
                   "master_comparison":"DIFFERS_FROM_MASTER","submission_count":3,"controller_count":2,
                   "submitted_by":"ctrl-a","last_submitted_by":"ctrl-b",
                   "first_submitted_at":"…","last_submitted_at":"…","queued_at":"…","reviewed_by":null,"reviewed_at":null}]}
  ```
  `master_comparison` is `NO_MASTER`, `SAME_AS_MASTER` or `DIFFERS_FROM_MASTER`, worked out when the list is read.
- **Detail** `GET /submissions/{id}` adds `button_code`, `controllers_sample`, `review_note`, `master_action` (after approval: `INSERTED`, `ALREADY_MASTER` or `REPLACED`), `last_rejection` and the current `master` code.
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
- Codes come in `operation_id` order. If a response is cut short, resume with `after_operation_id`.
- Only approved codes are returned. No approved codes for the model → 404 `IR_RESOURCE_NOT_FOUND`; the controller can then start learning.

### Catalog — GET routes (`data` shown)
- `/manufacturers?device_type=TV` → `{"manufacturers":[{"name":"SAMSUNG","id":1}],"device_type":"TV","next_token":null}`
- `/device-types?manufacturer=Samsung` → `{"manufacturer":"Samsung","device_types":["TV"],"next_token":null}`
- `/models?manufacturer=Samsung&device_type=TV` → `{"manufacturer":"Samsung","device_type":"TV","models":["UA43AU7700"],"next_token":null}`
- `/buttons?device_type=TV&limit=2` → `{"dictionary_version":1,"device_type":"TV","buttons":[{"button_name":"POWER_ON","operation_id":1,"display_name":"Power On"},{"button_name":"POWER_OFF","operation_id":2,"display_name":"Power Off"}],"next_token":"v1.k1.…"}`
- **Paging:** pass `next_token` back unchanged with the same query to get the next page; `null` means the last page.

### Status codes
- **200 / 202:** success. 202 = learn accepted and waiting for review.
- **400 `DGIR001` (INVALID_REQUEST):** a bad or missing field, an unsupported `device_type`, or a bad `next_token`.
- **401 `DGIR101` (AUTHENTICATION_FAILED):** the signature isn't from a registered controller certificate.
- **403 `DGIR103` (CONTROLLER_NOT_AUTHORIZED):**
  - The device is unregistered, its certificate is inactive, or its subscription has lapsed.
  - Also returned when an app user calls learn.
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

## 10. Seeding from public IR databases
- `scripts/07_convert_to_api_format.py` converts IRDB and Flipper-IRDB into learn-ready RAW records: **23,672 codes for 1,918 models**.
- Results and gaps: `docs/ir-data-conversion-report.md`.
- **Dev sample loaded (7 Dec 2026):** 4,026 codes for 240 models (top 15 manufacturers) were written straight into the dev master table by `infra/tools/seed_public_codes.py`, attributed to `SEED-PUBLIC-IRDB`. The seed tool is a trusted admin path and does not go through review. A reviewer can replace any seeded code with `replace_master`. `seed_public_codes.py remove --yes` takes the sample out again.
- **Before a full load:** a review of the mapping tables, and the IRDB licence steps (notify the project, add its attribution).

## 11. Open items
- **Duplicate submissions on DECODED codes:** `repeat_count` and `frequency_hz` are in `code_hash`, so a longer press of the same button becomes a separate submission that differs from the master. Proposed fix: compare only `protocol`, `bit_length` and `data`.
- **Code format with firmware:** whether RAW should be required, and a fixed protocol list. Needs the SA's decision.
- **AC state model:** state-based button IDs or protocol state generation.
- **Review:** built (section 5). Still open: whether reviewers get notified of new submissions, and a review screen in the app. The conflicts table and its RED alert no longer receive new rows and can be removed later.
- **Catalog names:** lists return normalised UPPERCASE (`SAMSUNG`), not display names.
- **Logging gap:** the catalog Lambda's log group shows no log streams in dev.
- **Sizing:** load and cost not yet measured. The original planning assumptions were ~120M uploads at 100k controllers, peak ~460/s; on-demand DynamoDB covers that.
