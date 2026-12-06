# IR Blaster — Infrastructure (AWS CDK)

Infrastructure for the Digilux IR code repository and controller-learn API, per
`../IR_Blaster_Architecture.md` and `../IR_API_Development_Spec.md`.

**Region:** `ap-south-1` · **Account:** `986906626244` (digilux dev/POC)

> **No auto-deploy.** This project is always deployed manually, after review.
> `cdk synth` and `cdk diff` are safe local/read-only operations.

## Stacks

| Stack | Contents |
|---|---|
| `digilux-ir-storage` | 5 DynamoDB tables: `-buttons`, `-codes`, `-conflicts` (stream on), `-audit`, `-ratelimit` |
| `digilux-ir-lambda` | Lambdas, roles, log groups, SNS `-alerts` topic, stream consumer |
| `digilux-ir-api` | REST API `/api/v1/ir/...`: app routes (Cognito) and controller routes (AWS signature), dev stage; **controller role `digilux-ir-controller-role`** + IoT **role alias `digilux-ir-controller`** |
| `digilux-ir-alarms` | 9 alarms: API 5xx, Lambda errors, auth denials, throttling, limiter/audit failures, conflicts |

## Shared middleware (COM-01…COM-12)

Every handler goes through `ir_shared/middleware.handle(...)`. Handlers only
receive a `Request` and return `(data, code, message, status)`, or raise
`AppError`. Everything else is uniform:

| ID | Concern | Module | Status |
|---|---|---|---|
| COM-01 | JWE response encryption | `crypto.py` | **Built, switchable, default OFF** |
| COM-02 | Application authorization | `validators.py` (`identity`, `require`) | Built |
| COM-03 | Per-identity rate limiting | `ratelimit.py` (DynamoDB fixed window) | Built |
| COM-04 | Central exception mapping | `middleware.py`, `errors.py` | Built |
| COM-05 | Request validation | `validators.py` | Built |
| COM-06 | Structured JSON logging | `applog.py` | Built |
| COM-07 | Configurable log levels | `applog.py` + `LOG_LEVEL` | Built |
| COM-08 | Audit trail | `audit.py` → `-audit` table | Built |
| COM-09 | Error-code dictionary | `errors.py` | Built |
| COM-10 | Retry guidance | `errors.py` (`retry_after`) + `429` | Built |
| COM-11 | Redaction | `applog.redact` | Built |
| COM-12 | Custom metrics | `metrics.py` (EMF) + alarms | Built |

### Round 3 remediation (P0/P1)

| # | Fix |
|---|---|
| 1/2/3/24/25 | JWE is now a true **five-segment** compact token (empty `encrypted_key` segment for `alg=dir`, separate `tag`). Keys are bound to the authenticated controller identity (`kid = CTRL-<id>`), a foreign or absent identity is refused, the key cache has a TTL so rotation is visible, and `cryptography` is bundled into the asset. Encryption defaults to `enforce` and **synth fails** if the key secret or packaging is missing. |
| 4 | Error responses are encrypted through the same render path and the status code is never re-derived — a 403 stays a 403. An encryption fault degrades to a plaintext body plus `X-Encryption: failed`, never a 500. |
| 5 | Idempotency claims carry a **lease** (`IDEMPOTENCY_LEASE_SECONDS`, default 15s). A crashed invocation no longer blocks its key forever; an expired lease is reclaimed atomically. |
| 7 | A stored conflict replays as **409**, not as a success with a conflict body. |
| 9/10 | Dedup id is the conflict id; partial batch failures report the **DynamoDB sequence number**. |
| 12 | Storm budget is consumed from the shared rate-limit table, so concurrent invocations share one per-minute cap. |
| 13 | Request headers and body are logged as parsed structures, so nested `button_code` is redacted. Unparseable bodies are not logged at all. |
| 14 | The transaction is skipped when all three markers already exist — one conditional `PutItem` instead of a 4-unit transaction on the common path. |
| 18 | `capacity = burst`, and the increment carries a `count < burst` condition so the check is atomic. `limit` is reported as the sustained allowance. |
| 19/20/21 | Download is controller-only and audited; oversized payloads fail with `PAYLOAD_TOO_LARGE` and guidance instead of being gateway-truncated. |
| 22 | Floats are converted to `Decimal` at the repository boundary. |
| 23 | Every publish attempt is its own audit row — history is append-only. |
| 26 | Dictionary migration validates the ID mapping before writing anything; index-safety documented in the handler. |

### Round 3 follow-up (commit pending)

| # | Fix |
|---|---|
| 1/19 | Key id is `CTRL-<controllerId>[-V<n>]` derived only from the verified identity; versioned entries resolve to the highest version, so rotation adds an entry instead of overwriting one. `invalidate_key_cache()` drops cached material. |
| 2 | **No plaintext fallback.** In `enforce` mode an encryption failure returns a 503 with a non-sensitive body, never the original payload. |
| 3 | Lease reclamation is conditional on `status = IN_PROGRESS AND lease_expires_at <= now AND fingerprint = :f`, so two different payloads cannot both reclaim a key. |
| 5 | **Real crash found:** the migration iterated a dict as if it were a list, so it worked on first deploy and failed on **every redeploy**, blocking all stack updates. |
| 6 | **Real P0 found:** `MessageDeduplicationId`/`MessageGroupId` are FIFO-only and a standard topic rejects them — *every* alert publish was failing. Removed; deduplication is now an `ALERT` marker row keyed by conflict id. |
| 7 | Request payloads are no longer logged; body **key names**, byte count and header names only. |
| 8/14/18 | Shared storm budget, aggregate per-identity limit (`RATE_LIMIT_AGGREGATE`), and an `ATTEMPT` audit row per publish try. |
| 10 | Marker completeness is cached per process, so three consistent reads per learn become a lookup. |
| 11 | RAW codes carry a coarse `raw_signature`; equivalence compares it, so capture jitter no longer creates false conflicts. |
| 12 | A declared `bit_length` that disagrees with the payload is rejected. |
| 15 | Only `POST /codes/download` is controller-only; `GET /codes` remains open to authorized readers. |
| 16 | Response size includes envelope and encryption expansion (~1.4×) before the limit check. |
| 17 | A `Decimal`-aware JSON encoder is used for every response body. |

### Round 4 remediation (final outstanding list)

| # | Fix |
|---|---|
| 1 | `crypto.assert_provisioned()` runs at request admission, so a controller without a key is rejected before any state change. |
| 2 | Idempotency completion is composed **per outcome** inside the repository. INSERT, UPDATE and CONFLICT each write it in their own transaction — verified against moto: three calls, three stored outcomes (201/200/409). |
| 3 | Response size uses the same Decimal-safe encoder as the response path; a `Decimal` payload no longer raises or mis-measures. |
| 4 | Alert dedup claims the marker **before** publishing (atomic conditional put). Delivery is documented at-least-once, biased to losing one alert over duplicating pages. |
| 5 | Runtime validation reads the dictionary **table only**. The Python module is imported nowhere except the bootstrap seeder. |
| 6 | Suppressed alerts publish one bounded digest listing the affected conflict ids; the rate cap still never drops a conflict record. |
| 8 | IR validation rejects zero/negative frequency, non-integer RAW samples, empty arrays, >2s samples, and honours hz vs khz. |
| 9 | Rate limiting is on for catalog, codes and learn, configurable per function, with an aggregate cap. |
| 10 | **Token bucket** replaces the fixed window: `capacity = burst`, `refill = limit/s`. Verified: burst of 3 honoured, one token refilled after 1s. Fail-closed defaults to true. |
| 11 | Encrypted size is computed exactly (JWE header + iv + ciphertext+tag, base64url, four dots), not estimated at 1.4×. |
| 12 | `invalidate_key_cache(controller_id)` supports targeted eviction; propagation bound is `ENCRYPTION_KEY_CACHE_SECONDS` (default 300s, documented). |
| 13 | Migration writes the control row last, so an interrupted run re-applies idempotently rather than appearing complete. |

### Round 5 — mandatory fixes and acceptance

| # | Fix |
|---|---|
| 1 | **Conflict is atomic.** The conflict row and its idempotency completion are written in one `TransactWriteItems` (repeat sightings bump `occurrences` in the same transaction). **FAILED claims are recovered concurrency-safely**: a reclaim is conditional on `status = FAILED AND fingerprint = :f`, so two retries cannot both proceed. |
| 2 | **Interrupted alerts are retryable.** An alert claim is a *lease*, not a tombstone: `CLAIMED` (expires after `ALERT_CLAIM_LEASE_SECONDS`) → `DELIVERED` (permanent). A crash or SNS throttle mid-publish no longer loses the alert; it is retried once the lease lapses. Verified: delivered alerts never resend; expired claims do. |
| 3 | **Version-staged migration.** Changes are staged under `staged_version` (dedicated table when `STAGING_TABLE` is set), validated, then promoted; the control row is the promotion switch, written last. A run that dies mid-staging leaves the previous version live. Without a staging table the migration validates in memory and promotes directly — that mode is *not* partially-applied safe and is reported as `staging: in-memory`. |

### Acceptance suite (`tests/test_acceptance.py`, 31 checks, moto-backed)

Covers the six verification items: key ownership and binding, rotation/revocation/cache expiry, RAW tolerance (including a beyond-tolerance negative case), RAW/DECODED validation, token-bucket burst/refill/concurrency/fail-closed, and distributed storm protection with digest recovery.

**It found three real defects:** `encrypt()` shadowed its response parameter with the *secret payload*, so it encrypted key material into the response body; a non-integer RAW sample raised `TypeError` (a 500) instead of a validation error; and a lone negative sample was silently stripped.

### COM-01 note

Encryption is implemented (RFC 7516, `alg=dir`, `enc=A256GCM`, fresh 96-bit
nonce per response, key from Secrets Manager by `kid`). It is **not enabled**
because the wire envelope, key provisioning and nonce handling are pending
firmware agreement in the design docs. Set `RESPONSE_ENCRYPTION=enforce` (plus
`ENCRYPTION_KEY_SECRET`) only once firmware has implemented JWE decryption.

### Authorization model — two kinds of caller

| Caller | Transport | Proven by | Permissions |
|---|---|---|---|
| **App user** (a person, mobile app) | HTTPS | Cognito ID token (platform pool) | read |
| **Controller** (device) | HTTPS | AWS signature with credentials the IoT credentials provider issued for its X.509 certificate | read + learn + bulk download |

IR uses **no Cognito groups**: any signed-in user may read, and a user token can
never learn or bulk-download, whatever groups it carries. Controllers never use
Cognito. Each route has exactly one authorizer, so the two never meet on one
request. `validators.identity` resolves whichever API Gateway verified: Cognito
claims become a user; a signature goes to `controller_auth.authenticate`, which
accepts only the IR controller role in this account, with a session that is a
certificate id attached to a thing (that thing is the controller id). Denials
are audited as `SECURITY`.

Response encryption (JWE) is per controller. App-user responses are plain JSON
over TLS (`X-Encryption: unavailable`).

## API surface

**App routes** — `COGNITO_USER_POOLS` against the platform pool
`ap-south-1_h1o8s7257` (the same pool `ds6nxf8ac5` uses). Read only.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/ir/manufacturers` | List manufacturers |
| GET | `/api/v1/ir/device-types?manufacturer=` | Device types for a manufacturer |
| GET | `/api/v1/ir/models?manufacturer=&device_type=` | Models |
| GET | `/api/v1/ir/buttons?device_type=` | Button dictionary for a category |
| GET | `/api/v1/ir/codes?manufacturer=&device_type=&model_number=[&button_id=]` | Retrieve codes / one code |

**Controller routes** — `AWS_IAM`. Only `digilux-ir-controller-role` may invoke
them, and that role may invoke nothing else.

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/ir/codes/learn` | Learn one code (`Idempotency-Key` header required) |
| POST | `/api/v1/ir/codes/download` | Download a model's codes; optional `after_operation_id` |

How a controller calls them (firmware guide: `../docs/controller-https-api.md`):

1. `GET https://<iot:CredentialProvider endpoint>/role-aliases/digilux-ir-controller/credentials`
   over mutual TLS with its device certificate, header `x-amzn-iot-thingname`.
   AWS IoT returns credentials for `digilux-ir-controller-role` (1 hour).
2. Sign the request with them (SigV4, service `execute-api`, region `ap-south-1`).

API Gateway verifies the signature and passes the signer to Lambda
(`requestContext.identity.userArn` =
`arn:aws:sts::<account>:assumed-role/digilux-ir-controller-role/<session>`).
`controller_auth.py` requires the session to be a certificate id (64 hex) and
looks up the thing(s) it is attached to; that thing is the controller id. A
certificate on several things must name one with `X-Controller-Id`. Anything
else is `401 AUTHENTICATION_FAILED`, audited.

> **To confirm on the first real call:** AWS documents the certificate id as an
> IAM policy variable (`credentials-iot:AwsCertificateId`) but not the session
> name format. If the session is not the certificate id, every controller call
> is refused (fail closed) — never let through.

The device IoT policy must allow `iot:AssumeRoleWithCertificate` on the role
alias. Today's `provisioning_template_policy` (`Action "*"`) already does; the
draft scoped policy in `../docs/controller-iot-policy/` includes it.

Responses to a controller are encrypted to its key (`CTRL-<thing>` in
`digilux-ir-encryption`) when `responseEncryption` is on. If encryption fails the
body is replaced by `SERVICE_UNAVAILABLE` but the HTTP status is kept (R3-04),
so clients must check the body's `success` field.

### Learn outcomes

| Situation | HTTP | Application code |
|---|---|---|
| First code for this model+button | 201 | `IR_CODE_INSERTED` |
| Same code again | 200 | `IR_CODE_UPDATED` (metadata + counter only) |
| Different code for same model+button | 409 | `IR_CODE_CONFLICT` — master preserved, audit row + SNS RED ALERT |

## Data model

Single table, no GSI, no Scans:

```
codes table
  PK catalog_key                     SK sk
  "<MFR>#<DEVICE>#<MODEL>"    BUTTON#<BUTTON_ID>     authoritative code item
  "~CATALOG~#MANUFACTURERS"   M#<MFR>                catalog markers,
  "~CATALOG~#<MFR>"           D#<DEVICE>             written only on a
  "~CATALOG~#<MFR>#<DEVICE>"  M#<MODEL>               successful INSERT
```

The dictionary (`buttons` table) is seedable only from
`lambda/ir_shared/button_dictionary.py` via a one-shot custom resource; existing
rows are never overwritten.

## Deliberate deviations from the design docs

1. **Dedicated REST API**, not new routes on `ds6nxf8ac5`. Adding routes to an
   externally-deployed API forces a new Deployment and would drop the live
   routes CDK doesn't know about.
2. **JWE is switchable and off by default** (see COM-01 note) — the module
   exists, but enabling it before firmware ships a decryptor would break every
   client.
3. **No SQS** in the alert path. The platform's SQS consumers have a history of
   being left disabled; the conflict notifier consumes the DynamoDB stream
   directly.
4. **No capacity model / load benchmark.** The 463 writes/s peak in the docs is
   an assumption; alarms use error rates and outcome counts, not throughput.
5. **Fixed-window rate limiter, fail-open by default.** One DynamoDB write per
   identity per window; limiter outage degrades to no limiting rather than
   outage of the API. Set `RATE_LIMIT_FAIL_CLOSED=1` to invert.

## Learn integrity (LRN-01…LRN-17)

`learn/handler.py` implements the required learning order. Handlers below the
middleware are thin; the integrity rules live in shared modules:

| ID | Concern | Where | Notes |
|---|---|---|---|
| LRN-01 | Genuine controller | `registry.py` | Thing exists + ACTIVE cert + policy attached |
| LRN-02 | Active/revoked | `registry.py` | `subscription status=ACTIVE` and not expired, consistent read, never cached |
| LRN-03 | Learn permission | `validators.controller_identity` | Only a certificate-proven controller may learn |
| LRN-04 | Missing identity | `controller_auth.authenticate` | Unproven signer is refused (401) and audited |
| LRN-05/06/07 | Durable idempotency | `idempotency.py` | Claim → mutate → complete; replay returns original outcome; key reuse with a different fingerprint = 409 |
| LRN-08 | Duplicate conflicts | `repository.py` | Conflict id is a deterministic hash of key+code |
| LRN-09 | Catalog consistency | `repository.py` | Code item is authoritative; markers are derived, repaired lazily, failures emit a metric |
| LRN-10 | Code schema | `ir_code.py` | Explicit DECODED / RAW schemas; opaque strings rejected |
| LRN-11 | RAW normalisation | `ir_code.py` | Frequencies → kHz, durations tolerance-quantised (4%, 10–100 µs) |
| LRN-12 | Button applicability | `validators.validate_button_for_device` | Category must match device type or be COMMON |
| LRN-13 | Identifier normalisation | `repository.normalize` | NFKC, control/zero-width stripped, separator-safe |
| LRN-14 | Learning audit | `audit.py` + handler | One BUSINESS record per outcome, including replays |
| LRN-15 | Conflict read | `repository.py` | `ConsistentRead=True` |
| LRN-16 | Payload size | `validators` + `ir_code` | 128 KB request cap, 64 KB code, 4096 RAW samples |
| LRN-17 | Idempotency key | `validators.validate_idempotency_key` | 8–128 chars of `A-Za-z0-9._:-` |

### Identity

The controller id is the IoT thing the signing certificate is attached to. It
is never read from the request body; `X-Controller-Id` can only choose among the
things that certificate is already attached to.

### Caveats that need a decision before production

- **Thing types are unset on the live registry.** `CONTROLLER_THING_TYPES`
  defaults to `digilux-network-controller`; if provisioning leaves
  `thingTypeName` empty, the check passes through rather than rejecting. Tighten
  once provisioning sets a type.
- **IoT thing attributes are empty** in the account today, so LRN-01 relies on
  certificates and the subscription table, not attributes.
- **Idempotency records carry a payload fingerprint**, so the same key with a
  semantically different body is a 409 by design.

## Catalog integrity (CAT-01…CAT-10)

| ID | Concern | Where | Notes |
|---|---|---|---|
| CAT-01 | Marker/code consistency | `repository._write_code_and_catalog` | Code item **and** all three markers written in one `TransactWriteItems` — a model can never exist undiscoverable |
| CAT-02 | Tamper-resistant tokens | `pagination.py` | HMAC-SHA256 with a Secrets Manager key (`PAGINATION_SECRET`), `v1.<kid>.<payload>.<sig>` |
| CAT-03 | Query binding | `pagination._binding` | Token pins route + hash of significant query params |
| CAT-04 | Invalid tokens | `pagination.decode` | 400, never silently ignored |
| CAT-05 | Page limits | `validators.validate_query_int` | 1–200 enforced, non-integers rejected |
| CAT-06 | Device vocabulary | `repository.canonical_device_type` | `TELEVISION→TV`, `AV_RECEIVER→AUDIO`, etc. — one key space |
| CAT-07 | Dictionary source | `dictionary.py` | Reads the **table** at runtime; Python module is seed-only |
| CAT-08 | Dictionary version | config `dictionaryVersion` | Real per-environment value returned to clients |
| CAT-09 | Unsupported categories | `dictionary._SUPPORTED` | Rejected with 400, not common-buttons fallback |
| CAT-10 | Token structure | `pagination.decode` | Payload shape, key/value types and cursor bounds validated before use |

### CAT-01 trade-off

Making the write transactional costs 4 write units per insert instead of ~3,
and marker items use one write each because they carry the same payload. It was
worth it: the previous design could leave a code inserted but the model missing
from every discovery endpoint, with only a metric to show for it.

### Secrets this stack now expects

| Secret | Purpose |
|---|---|
| `digilux-ir-pagination` | `{"k1": "<base64url 32-byte key>"}` for pagination HMAC |
| `digilux-ir-encryption` (optional) | JWE key map, only if `RESPONSE_ENCRYPTION` is enabled |

The pagination secret **must exist before deploy** or every catalog request
returns 503.

## Dictionary lifecycle (DIC-01…DIC-08)

| ID | Concern | Where | Notes |
|---|---|---|---|
| DIC-01 | Single runtime source | `dictionary.py` | API reads the **table**; `button_dictionary.py` is the seed definition only |
| DIC-02 | ID uniqueness | `validate_definition()` | Runs at import **and** at seed time; duplicate/out-of-range IDs fail the deploy |
| DIC-03 | Numeric keypad | dictionary | `NUM_0`–`NUM_9` at operation IDs 30–39 |
| DIC-04 | One vocabulary | `device_types.py` | The only alias map in the codebase; `validators` and `repository` delegate to it |
| DIC-05 | Versioned migration | bootstrap handler + `dictionaryVersion` | Applied version recorded in a control item; **downgrades refused** |
| DIC-06 | Applicability | `applicable_device_types` | Explicit per row at seed time; COMMON expands to all categories |
| DIC-07 | Immutable binding | bootstrap `by_id` check | An `operation_id` already bound to a different button **aborts the migration** |
| DIC-08 | Deactivation | bootstrap | Buttons absent from the definition become `is_active=false`; never deleted, reactivation is the mirror operation |

### How to change the dictionary

1. Edit `ir_shared/button_dictionary.py` (add a button, or remove one).
2. Bump `dictionaryVersion` in `config/<env>.json`.
3. Deploy. The migration inserts new buttons, reactivates returned ones,
   deactivates removed ones, and refuses to rebind any permanent ID.

Never edit a live `operation_id` for an existing `button_id`. The migration
aborts if you try, by design — that ID is a firmware contract.

### Control item

The buttons table carries one reserved row, `button_id = "~DICTIONARY~"`,
holding `applied_version` and `applied_at`. It is skipped by every read path.

## Conflict alerting (CNF-01…CNF-08)

| ID | Concern | Where | Notes |
|---|---|---|---|
| CNF-01 | Deduplication | notifier + `MessageDeduplicationId` | Dedup key is the **conflict_id**, which the repository makes deterministic |
| CNF-02 | Event selection | notifier | Only `INSERT` alerts; `MODIFY` is the OPEN→RESOLVED workflow and must not re-page |
| CNF-03 | Partial batch failure | notifier + `report_batch_item_failures` | Failures return `batchItemFailures` with the event id, so only those records retry |
| CNF-04 | Durable failure destination | `-alert-failures` SQS (14-day retention) | Exhausted batches are preserved, never discarded |
| CNF-05 | Recipient configured | `alertEmails` in config | **Synth fails** if the list is empty — a silent alert channel cannot be deployed |
| CNF-06 | Notifier alarms | `AlertPublishFailure`, `AlertStorm`, `AlertSuppressed` | All 13 alarms have an SNS action to the alerts topic, so alarms are actionable |
| CNF-07 | Delivery audit | `-audit` table, `action=conflict:alert` | Records PUBLISHED / FAILED / SUPPRESSED_STORM with attempt count and message id |
| CNF-08 | Storm protection | notifier, `alertCapPerMinute` | Caps **SNS publishes**, not conflict records — every record keeps its audit row |

### Why storm control does not group alerts

Grouping conflicts into one digest would lose per-conflict detail, which the
checklist explicitly forbids. Instead the publish rate is capped and overflow is
counted (`AlertSuppressed`) and audited. Every conflict record still exists in
the conflicts table and in the audit trail; only the *notification* is throttled.

## Repository guarantees (REP-01…REP-11)

| ID | Concern | Resolution |
|---|---|---|
| REP-01 | Marker writes fail on existing markers | Markers are **unconditional** in the transaction. A conditional marker inside a transaction cancels the whole transaction on the second model of a brand — which previously rejected a brand-new code as a conflict. |
| REP-02 | Insert and catalog separate | One `TransactWriteItems`. A cancelled transaction is resolved with a consistent read, and retried once before failing, rather than assumed to mean "already exists". |
| REP-03 | Durable idempotency | `ir_shared/idempotency.py` + `-idempotency` table (claim → mutate → complete) |
| REP-04 | Random conflict IDs | `conflict_id = sha256(catalog_key, sk, incoming, **existing** hash)`. The existing-side hash is included so a recurrence after a resolution is a *new* conflict, not an overwrite. |
| REP-05 | Eventually consistent conflict reads | `ConsistentRead=True` on conflict evidence |
| REP-06 | RAW jitter false conflicts | Quantised in `ir_code.py` before hashing |
| REP-07 | Structured codes flattened to strings | The **structured dict** is stored and returned; the hash is still computed from a canonical serialisation, so hash stability is unaffected |
| REP-08 | Prefix query for an exact button | `get_code()` uses `GetItem`; prefix queries would return `POWER_ON` for `POWER` |
| REP-09 | Normalisation collisions | `"A_B"` → `A%5FB`, `"A B"` → `A_B` — underscore is escaped *before* whitespace becomes a separator |
| REP-10 | No repair path | `reconcile_catalog()` walks code items and re-derives markers; idempotent, meant for a scheduled task |
| REP-11 | Insert/update classification | `classify_transaction()` is a pure function, and the transaction reports writes directly. Verified against moto's DynamoDB semantics in `tests/test_repository_integration.py`. |

### Conflicts table has no sort key

`conflict_id` is the sole key. A `detected_at` sort key defeats deduplication:
the same conflict retried a moment later has a different timestamp and creates a
second row. Retries now increment `occurrences` instead.

## Infrastructure configuration (INF-01…INF-12)

| ID | Concern | Resolution |
|---|---|---|
| INF-01 | Custom roles lacked logging | **P0 bug.** CDK gives no basic-execution policy to custom roles, so every handler's logs were silently dropped. All five roles now grant `logs:CreateLogStream` / `PutLogEvents` scoped to `/aws/lambda/{prefix}-*`. |
| INF-02 | Over-broad DynamoDB grants | Read roles get no access to conflicts or idempotency tables; the write role gets no unnecessary reads. |
| INF-03/04 | No VPC | `vpc.vpcId` / `vpc.subnetIds` / `vpc.securityGroupId` in config attach every function. **Off by default** — a VPC without egress silently breaks Secrets Manager and IoT lookups. |
| INF-05 | Log retention hardcoded | `logRetentionDays` (7/14/30/90/365); unknown values fail synth. |
| INF-06 | Runtime ignored | `lambdaRuntime` (python3.12 / python3.13); unknown values fail synth. |
| INF-07 | Memory/timeout hardcoded | `lambdaSettings.<function>.memory` / `.timeout` per function. |
| INF-08 | No reserved concurrency | `lambdaSettings.<function>.reservedConcurrency`. Learn is capped at 20, bootstrap at 1. |
| INF-09 | No KMS integration | Dedicated `alias/{prefix}-data` key with rotation; all six tables use it; every role gets encrypt/decrypt. |
| INF-10 | Idempotency TTL hardcoded | `idempotencyTtlSeconds` drives both the Lambda env and the table TTL. |
| INF-11 | No rollback strategy | Every function publishes an immutable version behind alias `live`. Rollback = repoint the alias. |
| INF-12 | Monitoring incomplete | Errors, throttles, p99 duration and stream iterator age, all routed to the alert topic. 20 alarms total. |

### Rate limiting is per function

`RATE_LIMIT_ENABLED` is set **per function**, not globally: `true` for every
API Lambda (`learn`, `catalog`, `codes`, requirement #9), off for the stream
notifier and the dictionary bootstrap. This costs one limiter write per read
request — an accepted trade-off. There is no top-level `rateLimitEnabled`;
`lambdaSettings` is the only source. Opt a function out explicitly:

```json
"catalog": { "rateLimitEnabled": false }
```

The middleware checks the switch before calling the limiter, so a disabled
limiter performs no DynamoDB operation at all.

### VPC: off by default, on purpose

`vpc` is empty in `config/dev.json`. Turning it on requires private subnets with
a route to Secrets Manager and IoT Core; DynamoDB and S3 reach the platform's
gateway endpoints without NAT. Attaching without egress fails at runtime, not at
synth, which is why it is explicit configuration rather than a default.

## Tests

**327 checks across 11 suites, 93% line coverage.** Full detail in `README_tests.md`.

```bash
for t in tests/test_*.py; do ./.venv/bin/python "$t"; done
./.venv/bin/python -m coverage run --append tests/test_acceptance.py
./.venv/bin/python -m coverage report
```

All DynamoDB, SNS and IoT behaviour is exercised through **moto**, not stubs —
that is how the standard-topic FIFO rejections and the key-material leak were
found. Stub-based tests silently accepted both.
