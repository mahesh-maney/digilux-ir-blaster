# Digilux IR Blaster — Technical Documentation

This is the single technical reference for the IR Blaster service: what it
must do, how it is built, how data is modelled, how each API behaves, how it
is tested and operated, and what remains open. The API contract itself lives in
`infra/openapi/openapi.json` (served as Swagger UI at `/docs`); this document
explains the behaviour behind it without duplicating every schema.

## 1. Requirements & scope

**Goal:** let a customer learn an IR remote button through the Digilux mobile
app, collect learned codes for review, and serve approved codes back to the app
so it can control devices.

In scope:

- **App user (any signed-in Cognito user):**
  - read the catalog (`/manufacturers`, `/device-types`, `/models`, `/buttons`)
  - learn a code (`POST /codes/learn`) with an `Idempotency-Key` and `device_id`
  - read/download codes for a model (`GET /codes`, `POST /codes/download`)
- **Reviewer (Cognito group `admin`):** list/open learned submissions, approve
  or reject them (single and bulk), with a web UI at `/review`.
- **Read-only viewers:** Cognito subs listed in config may see submissions but
  cannot review.
- **Codes are vendor-defined:** `button_code` is an opaque JSON object; the
  decode recipe travels inside it (conventionally `metadata`).
- **Review gates the catalogue:** learn never writes the master table; only an
  approval does. The master has exactly one unique code per model+button.
- **Nothing is rejected for business reasons at learn time:** unknown device,
  unknown button, custom namespace or a repeat learn all produce a submission.
- **No public IR data** is bundled, downloaded or loaded.

Out of scope / retired:

- Controllers calling the IR API (they once used SigV4/IoT credentials; the
  routes are Cognito-only since 2026-12-17).
- Application-level response encryption (JWE removed 2026-12-10; TLS protects
  transit, KMS protects at rest).
- Public IR data pipelines (removed from the repo 2026-12-17; git history has
  them).

## 2. Architecture

**Deployed account (dev):** AWS account `986906626244`, region `ap-south-1`
(Mumbai), stage `dev`:
`https://mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com/dev`.
The API routes are also served on the platform custom domain:
`https://iot.digilux.co.in/smarthome`.

Five CDK stacks (`infra/stacks/`):

| Stack | Contents |
|---|---|
| `digilux-ir-storage` | DynamoDB tables + dedicated KMS key `alias/digilux-ir-data` |
| `digilux-ir-lambda` | Lambda functions, IAM roles, IoT role alias (legacy), SNS alert topic |
| `digilux-ir-api` | REST API `/dev` (12 API routes + `/review` + `/docs`), Cognito authorizer, OAuth callback resources; also mirrors the API routes onto the platform API for `/smarthome` |
| `digilux-ir-alarms` | CloudWatch alarms for errors, throttles, p99 latency, stream iterator age |
| `digilux-ir-review-ui` | Private S3 bucket holding the review page and Swagger UI assets |

**Call flow**

```
Flutter app ──POST /codes/learn──▶ Learn Lambda ──▶ submissions table (PENDING)
                                         │ read-only check ▼
                                     master codes table
Reviewer UI ──POST /submissions/{id}/approve──▶ Review Lambda
                                         │ writes master + catalog markers, deletes submission
                                         ▼
                                    master codes table
App ──GET /codes, POST /codes/download──▶ Codes Lambda ──▶ master + submissions (pending fallback)
App ──GET catalog routes──▶ Catalog Lambda ──▶ master + manufacturers registry + buttons table
```

### 2.1 Tables (`digilux-ir-*`, all KMS-encrypted, PITR where data-bearing)

| Table | Key | Purpose |
|---|---|---|
| `digilux-ir-codes` (master) | `catalog_key`, `sk` | Codes: `catalog_key = MANUFACTURER#DEVICE_TYPE#MODEL` (normalised), `sk = BUTTON#<BUTTON_ID>`; catalog marker items under `~CATALOG~#…` |
| `digilux-ir-submissions` | `submission_id` | Transactional review queue (one row per user per model+button); GSIs `status-index` (`review_status`, `queued_at`) and `user-index` (`user_id`, `catalog_key`) |
| `digilux-ir-buttons` | `button_id` | Button dictionary + aliases + counters (seeded by the bootstrap custom resource) |
| `digilux-ir-manufacturers` | `pk`, `sk` | Manufacturer id registry (`~REGISTRY~` / `M#<NAME>`, `I#<id>`, counter `~NEXT-ID~`) |
| `digilux-ir-audit` | `record_type`, `sk` | Business/security audit trail, 90-day TTL |
| `digilux-ir-idempotency` | `pk`, `sk` | Idempotency-Key claim/outcome records, 24 h TTL |
| `digilux-ir-ratelimit` | `pk`, `sk` | Per-identity token buckets, short TTL, self-cleaning |
| `digilux-ir-conflicts` | `conflict_id` | Legacy conflict rows from the pre-review direct-write learn; notifier still wired |

Imported platform tables (referenced, read-only or not created by these
stacks): `digilux_controller_subscriptions`, `digilux_device_data`,
`digilux_device_inventory`.

### 2.2 Lambdas and IAM boundaries

| Lambda (alias `live`) | Handler | Table access |
|---|---|---|
| `digilux-ir-catalog` | `catalog.handler` | read codes/buttons; manufacturer registry read + allocate id |
| `digilux-ir-codes` | `codes.handler` | read codes + buttons; read submissions (pending fallback); manufacturer registry read + repair |
| `digilux-ir-learn` | `learn.handler` | read/write submissions; **read-only** master codes (already-approved check + transaction guard); buttons read; idempotency; audit; rate limit; device ownership read |
| `digilux-ir-review` | `review.handler` | read/write codes; read/write submissions; manufacturers; buttons read + put/update (not delete); audit; rate limit |
| `digilux-ir-dictionarybootstrap` | custom resource | buttons, audit |
| `digilux-ir-conflictnotifier` | DynamoDB stream on conflicts | conflicts, audit, alerts topic |

Every Lambda has scoped `logs:CreateLogStream`/`PutLogEvents` (custom roles do
not get the basic execution policy automatically), KMS encrypt/decrypt for the
IR key, and publish-version + `live` alias for rollback by alias repoint.

### 2.3 API routes (REST API `mv3dd0bnf7`, stage `dev`; mirrored on platform API `ds6nxf8ac5`, stage `smarthome`)

The 12 `/api/v1/ir/*` routes below exist on both APIs with the same Lambda
integrations, Cognito scopes and permissions. On the platform API they use
`digilux-ir-platform-authorizer` (same pool) and are served at
`https://iot.digilux.co.in/smarthome/api/v1/ir/...`; `/review`, `/docs` and
the review dashboard's `GET /api/v1/ir/stats` exist only on the dedicated
API. All API routes use the Cognito authorizer
(pool `ap-south-1_h1o8s7257`; `digilux-ir-cognito-authorizer` on the
dedicated API) and declare a single OAuth scope per method (API Gateway scope
matching is "any of"):

| Method | Path | Scope | Permission in Lambda |
|---|---|---|---|
| GET | `/api/v1/ir/manufacturers` | `smarthome_server/read` | any signed-in user |
| GET | `/api/v1/ir/device-types` | read | any signed-in user |
| GET | `/api/v1/ir/models` | read | any signed-in user |
| GET | `/api/v1/ir/buttons` | read | any signed-in user |
| GET | `/api/v1/ir/codes` | read | any signed-in user |
| POST | `/api/v1/ir/codes/learn` | `smarthome_server/write` | any signed-in user |
| POST | `/api/v1/ir/codes/download` | write | any signed-in user |
| GET | `/api/v1/ir/submissions` | read | reviewer or viewer |
| GET | `/api/v1/ir/submissions/{submission_id}` | read | reviewer or viewer |
| POST | `/api/v1/ir/submissions/{submission_id}/approve` | write | reviewer (`admin` group) |
| POST | `/api/v1/ir/submissions/{submission_id}/reject` | write | reviewer |
| POST | `/api/v1/ir/submissions/bulk` | write | reviewer |
| GET | `/review` | none (static page; API calls are authorized) | — |
| GET | `/docs`, `/docs/oauth2-redirect.html` | none | — |

## 3. Authentication & identity

- **Cognito access tokens only.** All routes validate the access token minted
  through the OAuth endpoints, which carries `smarthome_server/read|write`
  scopes. ID tokens and `InitiateAuth` tokens are rejected (401). The access
  token claims used are `sub`, `username`, `cognito:groups`, `scope` (no
  `email`).
- **User id** is always the token `sub`; a user id in the request body is
  ignored. `first_submitted_by`, `last_submitted_by`, `user_id` on submissions
  and `created_by_user_id`, `last_learned_by` on master rows are user ids.
  `approved_by` is the reviewer's sub.
- **Reviewer** = user in the existing Cognito group `admin` (config
  `reviewerGroup`). No IR-specific Cognito groups are created.
- **Viewer** = sub listed in `reviewViewers` (matched on `sub`, never email);
  can list/detail submissions, cannot approve/reject/bulk.
- **`device_id`**: required on every app learn; it is the platform
  `digilux_device_data.deviceId`. Ownership is checked best-effort (query
  `digilux_device_data` `userId-index` with `sub`; inventory lookup for
  `thingName`) and stored as `device_verified`/`device_thing_name`; it never
  rejects a learn.
- **Controllers are not an API credential:** learn and download moved to
  Cognito write scope on 2026-12-17; the IoT role alias/role remain deployed
  but no route authorizes them. Do not reintroduce controller SigV4 on these
  routes.

## 4. Data model

### 4.1 Master code item (`digilux-ir-codes`)

- PK `catalog_key = <MANUFACTURER>#<DEVICE_TYPE>#<MODEL>` (normalised upper,
  separators escaped), SK `sk = BUTTON#<BUTTON_ID>`; **one unique code per
  model+button** regardless of user or namespace.
- Attributes: `manufacturer`, `device_type`, `brand`, `model_number`,
  `button_id`, `operation_id`, `button_code` (whole opaque object),
  `code_hash`, `namespace`, `legacy_code`, `submission_count`,
  `created_at`, `updated_at`, `approved_submission_id`, `approved_by`,
  `approved_at`; user/device audit: `created_by_user_id`, `first_learned_by`,
  `last_learned_by`, `created_by_device_id`, `device_verified`,
  `device_thing_name`, `device_site_id`; on replacement:
  `replaced_code_hash`.
- **Catalog markers** written in the same transaction as a model's first
  approved code:
  `~CATALOG~#MANUFACTURERS` / `M#<MFR>`, `~CATALOG~#<MFR>` / `D#<TYPE>`,
  `~CATALOG~#<MFR>#<TYPE>` / `M#<MODEL>`,
  `~CATALOG~#~TYPE~#<TYPE>` / `M#<MFR>` (manufacturers by device type).
  Marker content is derived only from identifiers, so rewrite is idempotent.
- `code_hash` = SHA-256 of the canonical serialisation of the **whole**
  `button_code` object (nested keys sorted, numbers normalised). Metadata is
  part of the identity; there is no `raw_signature` and no jitter tolerance.

### 4.2 Submission item (`digilux-ir-submissions`)

- PK `submission_id = sha256(catalog_key + sk + user_id)[:32]`: **one row per
  user per model+button**.
- Attributes: `catalog_key`, `sk`, `manufacturer`, `device_type`, `brand`,
  `model_number`, `button_id`, `learned_button_id`, `button_status`,
  `operation_id` (absent for `NEW_BUTTON`), `button_code`, `code_hash`,
  `namespace`, `user_id`, `first_submitted_by`, `last_submitted_by`,
  `first_submitted_at`, `last_submitted_at`, `queued_at`, `submission_count`
  (learns by this user for this button), `device_id`, `device_count`,
  `devices_sample` (up to 50 distinct device ids), `device_verified`,
  `device_thing_name`, `device_site_id`, `review_status`, `last_rejection`,
  `reviewed_by`, `reviewed_by_name`, `reviewed_at`, `review_note`,
  `expires_at` (REJECTED TTL only).
- **Statuses: `PENDING` and `REJECTED` only.** There is no `APPROVED` or
  `SUPERSEDED` row: approval deletes the item in the master-write transaction.
- GSIs: `status-index` (`review_status`, `queued_at`) for review lists;
  `user-index` (`user_id`, `catalog_key`) for download's pending fallback.

### 4.3 Button dictionary (`digilux-ir-buttons`)

- **232 buttons** imported from the final SA mapping
  (`infra/lambda/ir_shared/button_mapping.json`): AC=34, TV=50, Amplifier=83,
  Projector=24, Fan=11, DTH=30. Every button is scoped to its device type
  (there are no `COMMON` seed buttons); the mapping's `irCodeValue` is unique
  within each device type (AC and Fan intentionally share values 1–6).
- `button_id` is the cloud's canonical uppercase button key; the API-level
  integer `button_id` (and stored `legacy_code`/`ir_code_value`) is the
  mapping's SA `irCodeValue`. `operation_id` is the permanent uint16 internal
  id: 1–112 preserved for carried-over buttons, 1000+ for new mapping entries,
  10000+ for review-added buttons.
- The mapping file is the single source of truth; the bootstrap loads it into
  the table once per `dictionaryVersion` (currently 3).
- Learn normally resolves the integer `button_id` (SA `irCodeValue`) within
  the declared device type to its canonical key. Legacy string names are
  still accepted for backward compatibility: unknown names become
  `NEW_BUTTON` submissions, and the reviewer corrects to an existing button
  (recording alias `~ALIAS~#<learned>` so the next learn maps automatically)
  or adds a new button with chosen device types.
- Bootstrap is a versioned migration (control row `~DICTIONARY~`,
  `dictionaryVersion` in config, downgrade refused, removed buttons
  deactivated). Never edit a live `operation_id`.

### 4.4 Device types & manufacturer ids

- Canonical device vocabulary follows the final mapping: `AC`, `TV`,
  `AMPLIFIER`, `PROJECTOR`, `FAN`, `DTH`. Firmware endpoint codes (identical
  in every environment, versioned with firmware; config `endpointTypes` →
  Lambda env `ENDPOINT_TYPES`): **AC=100, TV=101, AMPLIFIER=102,
  PROJECTOR=103, FAN=104, DTH=105**.
- `GET /device-types` (no manufacturer) returns exactly those six as
  `{id, name}`; with `?manufacturer=<id>` returns the types that manufacturer
  has, with `id: null` for any type without an endpoint code.
- Manufacturer ids: allocated on first sight in `digilux-ir-manufacturers`,
  stable; `GET /manufacturers` returns `{name, id}`. Reverse rows `I#<id>`
  make id→name a GetItem; older rows are repaired by one registry scan.

## 5. Learn (`POST /api/v1/ir/codes/learn`)

Request: `Idempotency-Key` header (8–128 `A-Za-z0-9._:-`), body with integer
`manufacturer` (id from `/manufacturers`), integer `device_type` (endpoint
code 100–105), `model_number`, integer `button_id` (SA `irCodeValue` for that
device type, from `button_mapping.json`), `device_id`, optional `namespace`
(custom tag, stored upper-case; `GENERAL` when absent), and `button_code`
(**any non-empty JSON object**). Name forms remain accepted for older
clients.

Validation applied:

- `manufacturer` id must resolve to a registered manufacturer (else 400
  `DGIR007`); `device_type` endpoint code must resolve to a supported type
  (else 400 `DGIR006`); `button_id` integer must exist in that device type's
  mapping (else 422 `DGIR003`); `model_number` format; `namespace` 1–64 of
  `A-Z0-9_-`; `device_id` safe identifier.
- `button_code` has **no inner validation** (no hex/format/RAW/DECODED/frequency/
  bit-length/metadata checks); the whole object is stored as sent. `DGIR002`
  is reserved for compatibility and no longer produced.
- Generic guard: request body ≤ 128 KB; JSON content type; malformed JSON 400.

Flow:

1. Read `Idempotency-Key` and short-circuit idempotent replays (stored outcome
   replays with its original status/code/data/message; same key + different
   payload → 409 `DGIR208`). Fingerprint includes the whole `button_code` and
   the namespace tag.
2. Classify the learned button name against the dictionary: `KNOWN` (directly
   or via alias, returns the resolved button and `operation_id`) or
   `NEW_BUTTON` (`operation_id: null`). Never refused.
3. **Already-approved check:** if the master has a row for the resolved
   model+button (any user, any namespace), the learn is ignored with no
   writes: the idempotency outcome is stored and the response is **208** with
   a success envelope:
   ```json
   {"success": true, "code": "IR_CODE_ALREADY_APPROVED",
    "message": "This IR code has already been learned and approved. No changes were made.",
    "data": null}
   ```
4. Record the submission:
   - New tuple → insert PENDING.
   - Same user + model + button → overwrite the row in place: payload
     (`button_code`, `code_hash`, `namespace`, `learned_button_id`,
     `button_status`, `operation_id`/`legacy_code` if present), device fields,
     `last_submitted_at`, `queued_at`; `submission_count` increments;
     `submission_id` and `first_submitted_at/by` stay.
   - Existing row `REJECTED` → overwrite and reset to `PENDING`; previous
     review fields move to `last_rejection`.
   - A different user → a separate row (even for identical code).
   - Device ids are tracked in `device_count`/`devices_sample`.
   - Transaction includes a `ConditionCheck` on the master row
     (`attribute_not_exists(catalog_key)`) so an approval racing the learn
     cancels the learn transaction; the learn then re-checks and returns 208.
   - The idempotency completion is written in the same transaction as the
     submission.
5. Response **202 `IR_CODE_SUBMITTED`**, `review_status: "PENDING"`, with
   `submission_id`, canonical button fields (`button_name`, integer
   `button_id` = SA `irCodeValue`, `operation_id`, `button_status`,
   `learned_button_name`), `namespace`, `device_id`,
   `submitted_by_user_id`, `device_verified`, `action`.

Audit (`codes:learn` / `SUBMITTED`, `ALREADY_APPROVED` or `REPLAY`), metrics
`CodeSubmitted` / `CodeAlreadyApproved`.

## 6. Review (`/api/v1/ir/submissions…`, reviewer group)

- **List** `GET /submissions?status=PENDING|REJECTED&manufacturer=&device_type=&limit=&next_token=`
  (names as filters, oldest first by `queued_at` page; filters apply per page).
  Summary fields include `submission_id`, `review_status`, `manufacturer`,
  `device_type`, `model_number`, `button_name`, `operation_id`,
  `learned_button_name`, `button_status`, `namespace`, `master_comparison`
  (`NO_MASTER` / `SAME_AS_MASTER` / `DIFFERS_FROM_MASTER`), `code_hash`,
  `submitted_by`/`last_submitted_by`/`user_id`, `submission_count`,
  `device_count`, timestamps, review fields.
- **Detail** `GET /submissions/{id}` adds `button_code`, `devices_sample`,
  `review_note`, `last_rejection`, and current `master` (code, hash,
  approval metadata, `approved_submission_id`). Unknown/approved-deleted →
  404 `DGIR202`.
- **Approve** `POST .../approve` body `{note?, replace_master?, namespace?,
  button_id?, add_device_type?, new_button?}`. In one transaction:
  - writes the master (`INSERTED`, or `PUT` with condition), or updates
    approval fields (`ALREADY_MASTER`), or replaces it (`REPLACED`, with
    `replaced_code_hash`; any `MASTER_CODE_EXISTS` refusal requires
    `replace_master: true`), plus catalog markers on insert;
  - applies any button decision: correct to an existing button/alias,
    `add_device_type`, or `new_button {button_id?, display_name,
    device_types}` (new `operation_id` from the counter, 409
    `BUTTON_ALREADY_EXISTS`, 409 `BUTTON_DECISION_REQUIRED`, 422
    `INVALID_BUTTON_ID`);
  - **deletes the submission row** (condition: status PENDING and same
    `code_hash`).
  Response is 200 `IR_SUBMISSION_APPROVED` with the transient item
  (`review_status: "APPROVED"`, `master_action`, `button_decision`,
  `reviewed_by`, etc.); the row is gone afterwards.
- **Reject** `POST .../reject` body `{reason}` (required, ≤500): PENDING →
  REJECTED, `expires_at` from `submissionRetentionDays` (90 days), master
  untouched.
- **Bulk** `POST /submissions/bulk` `{action: approve|reject, submission_ids
  (1–50 unique), reason? / note?, namespace?}`: per-item results
  (`requested/succeeded/failed/results`); bulk approve never replaces a
  master and cannot make button decisions; one reject reason per batch.
- Namespace: approve body `namespace` overrides; otherwise master gets the
  submission's namespace (`INSERTED`/`REPLACED`) or keeps the master's
  (`ALREADY_MASTER`).
- Refused state actions (`MASTER_CODE_EXISTS`, `SUBMISSION_ALREADY_REVIEWED`,
  `SUBMISSION_NOT_FOUND`, `BUTTON_DECISION_REQUIRED`, `BUTTON_ALREADY_EXISTS`)
  are audited as `codes:review` / `REFUSED` with the reason.
- Audit approved/rejected; metrics `SubmissionApproved`, `SubmissionRejected`,
  `MasterReplaced`, `ReviewRefused`.

## 7. Download & GET `/codes`

`POST /api/v1/ir/codes/download` (write scope) and `GET /api/v1/ir/codes`
(read scope) share one retrieval function:

Request fields: integer `manufacturer` id (from `/manufacturers`), integer
`device_type` endpoint code (100–105), `model_number`, optional `button_id`,
and for download optional `after_operation_id` cursor.

Selection for caller user = `sub`:

1. Look up master rows for the model (optionally one button):
   - `GENERAL` rows (namespace `GENERAL` or absent) → include;
   - `CUSTOM` rows (any other namespace) where `last_learned_by == sub` →
     include.
2. If the caller has at least one CUSTOM master row for the model → return
   GENERAL + CUSTOM rows; the transactional table is not touched.
3. Otherwise (no custom master for this caller) → return GENERAL master rows
   **plus** the caller's `PENDING` submission rows for the model (from
   `user-index`), skipping pending rows whose button already exists on master
   under any owner/namespace. `REJECTED` rows and other users' rows are never
   returned.
4. No matching codes → **200 with an empty `codes` list** (`total_codes: 0`),
   not 404. Invalid manufacturer id → 400 `DGIR007`; invalid device-type code
   → 400 `DGIR006`.

Response `data`: `manufacturer`, `device_type`, `model_number`,
`code_set_version: 1`, `total_codes`, `returned_codes`, `after_operation_id`,
`codes` sorted by `operation_id` (`null` last for pending NEW_BUTTON rows).
Each code: `button_name`, integer `button_id` (SA `irCodeValue`, null for
review-added buttons), `operation_id` (may be null), `button_code`,
`code_hash`, `namespace`. `after_operation_id` keeps codes with
`operation_id > cursor`. Responses over 5 MB are refused with 413
`PAYLOAD_TOO_LARGE` (use `button_id` or the cursor).

## 8. Catalog endpoints

All catalog reads take integer ids: `manufacturer` = id from `/manufacturers`,
`device_type` = endpoint code from `/device-types`; names are accepted only on
learn/review payloads. All list routes are paginated (`limit`, HMAC-signed
`next_token`; token bound to route + query).

- `GET /manufacturers?device_type=<code>` → `{manufacturers: [{name, id}],
  device_type, next_token}`; without filter lists all manufacturers with
  codes. Read path allocates/repairs ids for missing sighting.
- `GET /device-types[?manufacturer=<id>]` → `{device_types: [{id, name}],
  next_token}`; without manufacturer returns the six firmware endpoint codes;
  with manufacturer returns the catalog-marker derived types (with `id: null`
  where no endpoint code).
- `GET /models?manufacturer=<id>&device_type=<code>` → model list.
- `GET /buttons?device_type=<code>` → `{dictionary_version, device_type,
  buttons: [{button_name, button_id}], next_token}`; `button_id` is the
  firmware/SA code (legacy `irCodeValue`), null for review-added buttons;
  sorted by `button_id`.
- Reads list normalised UPPERCASE names/paths (`catalog_key`, markers); names
  returned in canonical form.

## 9. Errors & responses

Every response uses the envelope `{success, code, message, data}`; errors add
`success: false`, `data: null` and optional `details`. Error `message` is
always the mapping in `lambda/ir_shared/errors.py`; `code` is the `DGIR###`
wire code. Request id is in `X-Request-Id`.

| Code | HTTP | Meaning |
|---|---|---|
| `DGIR001` | 400 | malformed request / missing field (`details.field`) |
| `DGIR002` | 422 | reserved (button_code no longer validated) |
| `DGIR003` | 422 | invalid button (`INVALID_BUTTON_ID`) |
| `DGIR004` / `DGIR005` | 413 / 415 | payload too large / wrong media type |
| `DGIR006` | 400 | device type not found |
| `DGIR007` | 400 | manufacturer not found |
| `DGIR101` | 401 | authentication failed |
| `DGIR102` | 403 | not permitted to review |
| `DGIR103` / `DGIR104` | 403 | controller not authorized / access denied |
| `DGIR202` | 404 | submission not found |
| `DGIR203` | 409 | submission already reviewed |
| `DGIR204` | 409 | different master code exists |
| `DGIR205` | 409 | button decision required |
| `DGIR206` | 409 | button already exists |
| `DGIR208` | 409 | idempotency key reused with a different payload |
| `DGIR401` | 429 | rate limit exceeded (`Retry-After`) |
| `DGIR501`/`502`/`503` | 500 | internal / configuration error / service unavailable (retryable) |

Success codes include `IR_CODE_SUBMITTED` (202), `IR_CODE_ALREADY_APPROVED`
(208), `IR_CODES_RETRIEVED` (200), `IR_SUBMISSION_APPROVED` /
`IR_SUBMISSION_REJECTED` / `IR_SUBMISSION_RETRIEVED` /
`IR_SUBMISSIONS_BULK_REVIEWED` (200), catalog `IR_*_RETRIEVED` (200).

## 10. Review web UI & Swagger docs

- **`/review`**: static HTML in the private `digilux-ir-review-ui` bucket,
  served same-origin through the API (S3 integration, CSP from object
  metadata; no CloudFront). It signs in with the Cognito OAuth code+PKCE flow
  using the existing `digilux` app client (client id in config) and sends only
  the access token; refreshes via the token endpoint. Login + callback
  `…/dev/review` are registered on the shared client.
- Columns: manufacturer, device type, model number, button name (with New
  button / learned-as), **Duplicates** (other pending rows with the same exact
  code), **Submissions** (pending rows for the same model+button incl. self,
  with `(N diff)` when a variant code exists), submitted by (friendly label
  resolved via Cognito `AdminGetUser`; raw sub in tooltip and searchable),
  submitted on, compared with master; history columns Reviewed by/on; text
  search per column, sorting, drawer with code/master detail. The drawer shows all
  related submissions (exact duplicates by `code_hash` and same model+button
  codes) as side-by-side cards, defaulting the approve candidate to the latest
  submission; the reviewer picks the candidate by radio, ticks others to
  reject, and sees code lines/metadata that differ from the candidate
  highlighted. Duplicates are never rejected blindly: per-card selection
  + "Reject selected (n)" with a shared reason. Approve flow includes button
  decision (keep/correct/add new), optional approval-time corrections of
  manufacturer, device type, model number and namespace/tag (audited; master
  written at the corrected target), replace-master checkbox on
  `DIFFERS_FROM_MASTER`, note; bulk approve skips differing-from-master and
  `NEW_BUTTON` rows; bulk reject uses one reason. Viewers are read-only.
- **`/docs`**: Swagger UI with the OpenAPI 3.1 spec embedded at synth time,
  "Sign in with Digilux" PKCE button (`/docs/oauth2-redirect.html`), token in
  sessionStorage. Changing `infra/openapi/openapi.json` requires deploying
  `digilux-ir-review-ui`.

## 11. Configuration & operations

`infra/config/dev.json` is the single source of config; synth fails on
unsupported/incomplete values (e.g. empty alert emails, bad viewer subs).

Key settings:

| Key | Meaning |
|---|---|
| `account`, `region`, `namePrefix` | AWS target and resource prefix |
| `cognitoUserPoolId`, `cognitoDomain`, `readScope`, `writeScope` | auth |
| `apiStageName`, `lambdaRuntime`, `logRetentionDays` | API/Lambda base |
| `rateLimits` | per-route token bucket `limit`/`burst`; `lambdaSettings.<fn>.rateLimitEnabled` enables per function (learn/catalog/codes/review true) |
| `endpointTypes` | canonical device type → firmware endpoint code (100–105) |
| `reviewerGroup`, `reviewViewers` | reviewer group (`admin`), read-only viewer subs |
| `reviewUiCognitoClientId`, `reviewUiLogoFile/Alt` | review page + docs OAuth |
| `submissionRetentionDays` | `{"REJECTED": 90}` (PENDING never expires; approved rows deleted) |
| `auditRetentionDays` | audit table TTL (90) |
| `idempotencyTtlSeconds`, `idempotencyLeaseSeconds` | idempotency records |
| `paginationSecret`, `paginationKeyId` | HMAC key for paging tokens (Secrets Manager) |
| `dictionaryVersion`, `dictionaryCacheSeconds` | button dictionary |
| `alertEmails`, `alertCapPerMinute` | conflict alerting (legacy conflict notifier); `alertEmails` may be empty (no email subscription, no confirmation click needed) |
| `publishVersions`, `lambdaAliasName` | version + `live` alias |
| `lambdaSettings` | memory/timeout/reserved concurrency per function |

Deployment (manual, consent required before any AWS write):

```bash
cd infra
PATH="$PWD/.venv/bin:$PATH" npx aws-cdk@2 diff -c env=dev --app "./.venv/bin/python app.py"
PATH="$PWD/.venv/bin:$PATH" npx aws-cdk@2 deploy --all -c env=dev --app "./.venv/bin/python app.py"
```

Deploy order notes: `digilux-ir-alarms` imports lambdas from `digilux-ir-lambda`
and the API; normal `--all` handles dependencies. Changes to the OpenAPI spec
or review page deploy with `digilux-ir-review-ui`. Dev tables are retained on
stack delete; deleting a stack is not needed for schema changes (DynamoDB is
schemaless; new GSIs deploy in place).

Pre-deployment permission check (`infra/deploy/`):

- `deploy/permissions.json` is the manifest of every AWS action this identity
  needs for the prebuilt-CloudFormation-bundle path, grouped by service/stage,
  with resource patterns, why it is needed and the CloudFormation resource
  types it covers. A test keeps the manifest in sync with the synthesized
  stacks.
- `deploy/check_permissions.py --config <config.json> [--output-dir <dir>]`
  is a read-only check for the current AWS identity: `sts:GetCallerIdentity`,
  prerequisite reads (Cognito pool/client/OAuth scopes, platform device
  tables, pagination secret, existing IR stacks) and every required action via
  `iam:SimulatePrincipalPolicy`. It writes `permission-report.html` plus
  `deployer-policy.json` into the same output folder: the least-privilege
  policy of missing actions, or the full manifest policy when simulation is
  not permitted (the report then says "Cannot verify" — no policy-audit
  guessing). Remediation commands for the client admin are printed and shown in the HTML; the script never grants or writes anything to AWS.
  Limitations: SCPs, resource policies, conditions and service-linked roles
  are not simulated; not-yet-created resources use representative ARNs.

Client deployment bundle (`infra/deploy/`):

- `deploy/build_release.py --config <client.json> --out <dir>` — run on the
  Digilux side. Merges the client config over dev defaults, synthesizes the
  five stacks in-process (no CDK CLI/bootstrap needed at the client), strips
  `BootstrapVersion` parameters/rules, rewrites CDK asset references to
  `{prefix}-assets-{account}-{region}`, packages Lambda/UI assets, and copies
  `deploy.py`, `check_permissions.py`, `permissions.json`, the runbook and the
  merged non-secret `client_config.json` into the bundle with a checksummed
  `bundle.json`.
- `deploy/deploy.py --dry-run|--apply [--output-dir <dir>]` — run by the
  client engineer (Python + boto3 only). `--dry-run` runs the permission
  check and prints the plan (no AWS writes). `--apply` requires a READY
  permission verdict, then: ensures/locks the assets bucket, uploads assets,
  creates the pagination secret if missing, deploys the stacks through change
  sets in order (storage → lambda → review-ui → api → alarms, stopping at the
  first failed stack with recent events), adds `/review` and
  `/docs/oauth2-redirect.html` callback URLs to the app client, waits for
  `user-index` ACTIVE, runs smoke checks (401 unsigned API, 200 `/review` and
  `/docs`), and writes `deploy-report.json`. Re-running is idempotent
  (unchanged stacks are no-ops); there is no automatic teardown (tables are
  retained on stack delete).
- `deploy/RUNBOOK.md` — pre-call checklist and on-call steps; copied into the
  bundle as `README.md`.
- `app.py` accepts `IR_CONFIG_PATH` / `IR_SYNTH_OUTDIR` for the bundle build.

Tools:

- `infra/tools/oauth_login.py app|reviewer` — one-time PKCE sign-in writing
  access + refresh tokens into the gitignored
  `.local/postman/digilux-ir-dev-ready.postman_environment.json` (the
  collection refreshes from the refresh token).
- `infra/tools/backup_dev_data.py` — dry-run by default; `--yes` creates
  native DynamoDB on-demand backups for all eight IR tables and writes their
  ARNs to `infra/.local/backups/`; `--delete --yes` removes them later.
- `infra/tools/reset_dev_data.py` — dry-run by default; `--yes` wipes every
  IR-Blaster table (buttons, manufacturers, codes, submissions, conflicts,
  audit, idempotency, rate limit). It never touches platform tables. Run it
  before a deploy to reimport the final mapping cleanly.
- `infra/tools/backfill_manufacturer_ids.py` — repairs registry id rows.
- `infra/tools/local_api.py` — local moto-backed HTTP harness (no Postman
  collection remains).

Logs, audit, metrics: every request through `ir_shared/middleware.py` logs
structured JSON (route, status, ids/outcome, no code content; payload key
names only), checks size/content-type, identity, permissions, rate limiting,
maps errors, audits denials/rate limits and emits EMF metrics under
`DigiluxIR` with dimensions `{Environment}` and `{Environment, Route}`.
Business audit rows: `codes:learn` (`SUBMITTED`/`ALREADY_APPROVED`/`REPLAY`),
`codes:review` (`APPROVED`/`REJECTED`/`REFUSED`), `codes:download` (`SUCCESS`).
Alarms watch errors, throttles, p99 latency, iterator age, master replacements.

## 12. Testing

```bash
cd infra
./.venv/bin/python tests/run_all.py          # 21 suites, 913 checks
./.venv/bin/python tests/test_review.py      # one suite
```

Suites: `test_acceptance` (rate limiter, notifier, identity), `test_backfill_manufacturer_ids`,
`test_bootstrap`, `test_conflict_notifier`, `test_controller_auth` (app routes
end-to-end + download selection rules), `test_dictionary`, `test_failure_paths`,
`test_handlers` (handler/shared-module branches), `test_idempotency`,
`test_middleware` (auth, validation, replay, error envelope), `test_notifier_failures`,
`test_openapi` (OpenAPI vs synthesized API drift), `test_permissions` (manifest vs synthesized stacks, simulation decisions, policy/HTML output), `test_deploy` (bundle build/rewrites/assets, deploy dry-run/apply/idempotency/failure with fakes), `test_registry`, `test_repository_integration`
(moto DynamoDB transactions), `test_review` (review flows, per-user overwrite,
races, button decisions, bulk, namespaces), `test_shared_branches`,
`test_stacks` (synth/IAM/GSI/route guarantees). Most tests use moto (real
DynamoDB/SNS semantics); stacks are synthesized in-process.

Dev Postman collection `infra/postman/digilux-ir-dev.postman_collection.json`
(7 folders, maintained directly as JSON) against the deployed dev API:

| Folder | Covers |
|---|---|
| 1. App: learn | 202 learn, idempotent replay, same-user overwrite, another user separate row, 409 key reuse, unknown device_type, non-object code 400, missing key 400 (fresh model per run) |
| 2. Reviewer: approve or reject | pending list, detail, approve, 409 `MASTER_CODE_EXISTS`, reject validation, reject, unknown submission 404 |
| 3. App: download | manufacturer id resolution, download, cursor, unknown model → 200 empty |
| 4. App: catalog | manufacturers, device-types (both forms), models, buttons, pages, GET codes |
| 5. Security and errors | 401/400/403 cases, validation limits |
| 6. Namespaces | tagged/untagged learns, approve keep/override, GET codes/download namespaces, invalid tag, key reuse |
| 7. Learned buttons | NEW_BUTTON, decision required, correct/alias, alias learn, 422, new button `ZZ_POSTMAN_TEST` (operation_id ≥ 10000), final GET codes |

Expected: **58 base requests / 118 assertions / 0 failures** (68 requests with
the seeded 900 pending rows because of review-list pagination); run order
folders 1→7. The collection learns with the final integer contract
(manufacturer id, endpoint code, integer `button_id`) and expects all six
firmware endpoint types. Pass `--env-var manufacturer=Samsung` if the imported
environment still has the old placeholder manufacturer.
Login gotcha: `oauth_login.py app` must sign in `ir-postman-test@digilux.co.in`
(sub `81430daa…`), not the reviewer (`61138d8a…`).

An additional live check (41 requests / 46 assertions, all green) exercised
opaque vendor payloads, overwrite/reopen, cross-user duplicates, bulk
approve/reject, 208 already-approved across user/namespace, row deletion on
approval, and all download selection rules.

## 13. Key decisions (why)

- **DynamoDB single-table-style** over S3: atomic approve transaction (master
  + markers + delete submission), secondary indexes for review lists and
  user pending lookups, per-record conditions/counters, TTL; cost-neutral vs
  S3 at pilot scale; catalog reads are Queries, no Scans.
- **No CloudFront** for review UI: same-origin static page through the API
  avoids CORS/BFF duplication; assets are private S3 served via integration.
- **Cognito access tokens + existing scopes/group:** matches the platform's
  authorization model; no IR-specific groups; `admin` is the reviewer group.
- **Learn never writes master:** a reviewer gates the catalogue; only the
  review Lambda can write master rows.
- **Opaque `button_code` with metadata in identity:** vendors differ in
  encoded/decoded payload shape; enforcing hex/format failed real inputs
  (e.g. trailing `h`). Identity is the whole object.
- **Per-user submission key with overwrite:** a customer pressing again
  replaces their previous attempt; another user's attempt is a separate row
  for the reviewer; dedup is a review decision.
- **Master-first 208:** once a button has an approved code, any later learn
  returns 208 and is ignored; transaction `ConditionCheck` makes this race-safe.
- **Rows deleted on approval, statuses PENDING/REJECTED:** no stale approved
  queue rows; master + audit are the history.
- **Download selection:** GENERAL master for everyone; CUSTOM master only to
  its owner (`last_learned_by`); own pending codes as a fallback when no
  custom master exists for the caller.
- **Controls:** JWE removed (TLS only); controllers retired from the API;
  branch work pushed to `feat/ir-infra-cdk`; deploy only with explicit consent.

## 14. Known limitations & open items

- **Vendor payload contract:** `button_code` is opaque and the decode recipe
  lives in `metadata`; the exact metadata conventions, protocol naming
  vocabulary and size limits need agreeing with the SA/firmware.
- **AC state model:** learned AC buttons replay the captured full state; a
  state-based design is pending.
- **Reviewer notifications:** no push/email on new submissions; the review
  page is pull-only (alerts exist only for the legacy conflict notifier).
- **Legacy pieces still deployed:** controller role/alias and IoT policy
  draft, conflict notifier + conflicts table (no new rows from current
  flows), `conflicts` alerts (SNS email subscription state to verify before
  relying on it).
- **Catalog Lambda logging:** log group historically showed no streams; not
  investigated.
- **Approval race response:** if the submission changes/re-learns mid-approval
  the reviewer gets 503 `SERVICE_UNAVAILABLE` and retries.
- **Dev test residue:** test models (`IR-POSTMAN-*`, `IR-NS-*`, `IR-BTN-*`,
  `API-CHK-*`) accumulate in dev; use `reset_dev_data.py` for a clean slate.

## 15. Repository map

| Path | Contents |
|---|---|
| `infra/app.py` | CDK app wiring the five stacks |
| `infra/config/dev.json` | environment config |
| `infra/stacks/storage_stack.py` | tables, GSIs, KMS key |
| `infra/stacks/lambda_stack.py` | functions, roles, env, grants, aliases |
| `infra/stacks/api_stack.py` | REST API routes, authorizer, IAM role, `/review` and `/docs` integrations |
| `infra/stacks/review_ui_stack.py` | private S3 bucket/assets for review page + docs |
| `infra/stacks/alarms_stack.py` | CloudWatch alarms |
| `infra/lambda/ir_shared/` | shared middleware, errors, validators, repository, submissions, dictionary, ir_code, idempotency, rate limit, audit, metrics, pagination, response, device ownership, device types, config |
| `infra/lambda/{catalog,codes,learn,review,bootstrap_dictionary,conflict_notifier}/handler.py` | route/event handlers |
| `infra/openapi/openapi.json` | OpenAPI 3.1 contract |
| `infra/review_ui/index.html` | review web page (OAuth PKCE, columns, drawer, bulk) |
| `infra/lambda/ir_shared/button_mapping.json` | final 232-button SA mapping (single source of truth) |
| `infra/tests/` | 21 suites + `run_all.py` |
| `infra/postman/digilux-ir-dev.postman_collection.json` | dev E2E collection |
| `infra/tools/` | login, dev reset, backfill, local harness |
| `infra/deploy/` | `build_release.py`, `deploy.py`, `check_permissions.py`, `permissions.json`, `RUNBOOK.md`, `client_config.example.json` (client zero-touch bundle + preflight) |
