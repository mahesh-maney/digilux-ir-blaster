# IR Blaster — Infrastructure (AWS CDK)

The IR code repository: controllers submit learned IR codes, a reviewer approves
them into the master table, and controllers and the app read approved codes.
Design and API reference: `../IR_Blaster_Architecture.md`. Firmware guide:
`../docs/controller-https-api.md`.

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
| `digilux-ir-api` | REST API `/api/v1/ir/...` (stage `dev`), the Cognito authorizer, controller role `digilux-ir-controller-role` and IoT role alias `digilux-ir-controller`; `GET /review` serves the review page from the bucket |
| `digilux-ir-alarms` | 22 CloudWatch alarms, all notifying `digilux-ir-alerts` |

### Tables

All on-demand, encrypted with the IR KMS key, retained if the stack is deleted.

| Table | Holds | Written by |
|---|---|---|
| `-codes` | **The master table.** Approved codes (`PK catalog_key = MFR#DEVICE#MODEL`, `SK BUTTON#<id>`) and catalog entries (`~CATALOG~#…`) | `review` (approve) and the seed tool only |
| `-submissions` | Learned codes awaiting or after review (`PK submission_id`, GSI `status-index` on `review_status` + `queued_at`), plus one small marker row per controller per code | `learn`, `review` |
| `-buttons` | Button dictionary (`PK button_id`) | `dictionary-bootstrap` |
| `-audit` | SECURITY and BUSINESS audit rows (`PK record_type`, `SK time#request`) | every Lambda |
| `-idempotency` | `Idempotency-Key` claims and stored outcomes, 24 h | `learn` |
| `-ratelimit` | Token buckets per identity and route | every API Lambda |
| `-conflicts` | Conflicts from the earlier direct-write learn; its stream feeds the RED alert. Receives no new rows | — |

### Lambdas and what they may touch

| Lambda | Serves | Master (`-codes`) | `-submissions` |
|---|---|---|---|
| `catalog` | manufacturers, device types, models, buttons | read | **no access** |
| `codes` | `GET /codes`, controller download | read | **no access** |
| `learn` | controller learn | **no access** | read/write |
| `review` | `/submissions` routes | read/write | read/write |
| `conflictnotifier` | conflict stream → SNS | — | — |
| `dictionarybootstrap` | seeds `-buttons` on deploy | — | — |

These rules are enforced by IAM, not only by code, and checked on every test
run by `tests/test_stacks.py`.

## Callers and authorization

| Caller | Proven by | May |
|---|---|---|
| App user | Cognito **access token** from pool `ap-south-1_h1o8s7257`, with the platform scope `smarthome_server/read` (ID tokens are rejected) | read the catalog and `GET /codes` |
| Reviewer | the same access token with `smarthome_server/write`, and the existing group `admin` in `cognito:groups` (`reviewerGroup` in config) | everything an app user may, plus list, approve and reject submissions |
| Viewer | the same access token, for a user whose Cognito `sub` is in `reviewViewers` in config | everything an app user may, plus list and open submissions (read-only) |
| Controller | AWS signature (SigV4) with 1-hour credentials the IoT credentials provider issues for its device certificate | learn and download |

- IR creates no Cognito groups. A user outside the reviewer group gets
  `403 REVIEWER_NOT_AUTHORIZED` on the review routes; a viewer gets it only on
  approve, reject and bulk.
- A user token can never learn or bulk-download. A controller can never review:
  the controller role may invoke only learn and download.
- The controller ID is the IoT thing its certificate is attached to, never a
  body field. `controller_auth.py` accepts only the IR controller role in this
  account with a session that is a certificate attached to a thing; anything
  else is `401`. A certificate on several things must name one in
  `X-Controller-Id`.
- Learn also requires the thing to be registered, its certificate ACTIVE and
  its subscription in `digilux_controller_subscriptions` ACTIVE and unexpired
  (`registry.py`, consistent reads, never cached).
- Every denial is audited as SECURITY.

## API

| Method | Path | Caller | Lambda |
|---|---|---|---|
| GET | `/api/v1/ir/manufacturers[?device_type=]` | app | catalog |
| GET | `/api/v1/ir/device-types[?manufacturer=][&limit=&next_token=]` | app | catalog |
| GET | `/api/v1/ir/models?manufacturer=&device_type=` | app | catalog |
| GET | `/api/v1/ir/buttons?device_type=` | app | catalog |
| GET | `/api/v1/ir/codes?manufacturer=&device_type=&model_number=[&button_id=]` | app | codes |
| POST | `/api/v1/ir/codes/download` | controller | codes |
| POST | `/api/v1/ir/codes/learn` (header `Idempotency-Key`) | controller | learn |
| GET | `/api/v1/ir/submissions[?status=&manufacturer=&device_type=&limit=&next_token=]` | reviewer | review |
| GET | `/api/v1/ir/submissions/{submission_id}` | reviewer | review |
| POST | `/api/v1/ir/submissions/{submission_id}/approve` | reviewer | review |
| POST | `/api/v1/ir/submissions/{submission_id}/reject` | reviewer | review |
| POST | `/api/v1/ir/submissions/bulk` | reviewer | review |
| GET | `/review` | anyone (static page) | S3, read by an API role |

Request and response examples, status codes and error codes:
`../IR_Blaster_Architecture.md` section 8.

## Learn and review

Learn **never** writes the master table. Every accepted learn returns
`202 IR_CODE_SUBMITTED` and records a submission: one row per model + button +
code (RAW captures that differ only by jitter are the same code). Repeats add to
`submission_count`; `controller_count` counts distinct controllers exactly, and
`controllers_sample` keeps the first 50 IDs.

| Review action | Result |
|---|---|
| Approve, no master yet | `INSERTED`: master code and catalog entries written in the same transaction that marks the row APPROVED |
| Approve, same code already the master | `ALREADY_MASTER` |
| Approve, a different master exists | `409 MASTER_CODE_EXISTS`, both codes in the error details |
| Approve with `"replace_master": true` | `REPLACED`; the old master's submission becomes SUPERSEDED, the old code is kept in the audit row |
| Reject (`reason` required) | row REJECTED; master untouched |
| Already approved or rejected | `409 SUBMISSION_ALREADY_REVIEWED` |

A REJECTED or SUPERSEDED code learned again returns to PENDING at the back of
the queue. Retention per final status is `submissionRetentionDays` in config
(TTL on `expires_at`; `null` keeps the row).

### Code namespace

Every code has a `namespace`: `GENERAL` by default, or a custom tag (1–64
characters of `A-Z 0-9 _ -`, stored upper-case) for codes that are specific to
one customer.

| Where | How the tag is set |
|---|---|
| Learn body `"namespace"` (optional) | Recorded on the submission. Absent or empty means `GENERAL`. It is taken from the learn that creates the row or reopens it after a rejection; repeat learns of a pending or approved code don't change it. A different tag under the same `Idempotency-Key` is a new request (409), not a replay. |
| Approve body `"namespace"` (optional; bulk approve too) | Overrides the submission's tag. Without it, the master gets the submission's tag (`INSERTED`, `REPLACED`), or keeps its own (`ALREADY_MASTER`). The applied tag is also stored on the submission and in the approval audit row. |

GET `/codes` and download return `namespace` on every code. Master codes stored
before this feature have no attribute and read as `GENERAL`. Namespaces don't
restrict who can read a code yet; that rule is still to be decided.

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

Learn responses also carry `learned_button_name` (what the controller sent).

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
| `submissionRetentionDays` | Days kept per final status; `null` = keep (`APPROVED: null`, `REJECTED: 90`, `SUPERSEDED: 90`) |
| `auditRetentionDays` | Days audit rows are kept (90) |
| `verifyController`, `subscriptionsTable`, `controllerThingTypes` | Controller registration checks |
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
- See also `../IR_Blaster_Architecture.md` section 11.

## Tests

`tests/run_all.py` runs all 16 suites (655 checks) against moto, plus the
synthesized stacks; details in `README_tests.md`. Local end-to-end runs:
`tools/local_api.py` with the collections in `postman/`.
