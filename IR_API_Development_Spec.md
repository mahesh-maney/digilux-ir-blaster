# IR Blaster API — Development specification and implementation prompt
**Audience:** Nitin, backend, firmware, DevOps, QA | **Version:** 1.0 draft | **Contract:** OpenAPI 3.0.3

## Objective and discovery gate
Implement private IR repository APIs on existing AWS Lambda, DynamoDB and API Gateway infrastructure. Before coding, inspect authorized AWS accounts/regions, existing REST APIs, authorizers, IoT registry/certificates, VPC/subnets/endpoints, IAM, KMS, secrets, CloudWatch, SNS/SQS, tables, runtimes and IaC/CI/CD. Submit inventory, reuse/gap analysis, connectivity and security design for approval. No duplicate infrastructure or production changes without approval. AWS account has not been inspected by the author.

```mermaid
flowchart LR
 C[Registered controller] --> P[Approved private connectivity or IoT bridge]
 S[Authorized service] --> P
 P --> G[Private REST API Gateway via VPC endpoint]
 G --> L[Lambda validation and encryption]
 L --> D[DynamoDB repository and catalog]
 L --> B[Button dictionary]
 L --> A[Conflict audit table]
 A --> T[Streams / notification Lambda]
 T --> N[SNS RED ALERT]
 L --> W[CloudWatch logs and metrics]
```
Private REST API resource policy restricts approved execute-api VPC endpoints and identities. Lambda uses approved VPC subnets/security groups and private service endpoints where supported. Internet controllers cannot directly reach a private API: verify VPN/private connectivity or authenticated IoT bridge; no public API workaround without approval. Managed services need not physically reside in VPC.

## Endpoints
Base `/api/v1/ir`. JSON examples are plaintext before response encryption. Canonical field `manufacturer` means company name. API-05 interprets the requested model listing as manufacturer + device type. API-07 is proposed.

| Method | Path | Input | Permission | Success code |
|---|---|---|---|---|
| POST | /codes/download | manufacturer, device_type, model_number | controller:read | IR_CODES_RETRIEVED |
| POST | /codes/learn | manufacturer, device_type, model_number, button_id, button_code | controller:learn only | IR_CODE_INSERTED / IR_CODE_UPDATED |
| GET | /manufacturers | limit, next_token | ir:read | IR_MANUFACTURERS_RETRIEVED |
| GET | /device-types | manufacturer, limit, next_token | ir:read | IR_DEVICE_TYPES_RETRIEVED |
| GET | /models | manufacturer, device_type, limit, next_token | ir:read | IR_MODELS_RETRIEVED |
| GET | /codes | manufacturer, device_type, model_number | ir:read | IR_CODES_RETRIEVED |
| GET | /buttons | device_type, limit, next_token | ir:read | IR_BUTTONS_RETRIEVED |

Download request:
```json
{"manufacturer":"Sony","device_type":"Television","model_number":"BraviaXT1200"}
```
Download and GET codes response data (HTTP 200):
```json
{"manufacturer":"Sony","device_type":"Television","model_number":"BraviaXT1200","total_codes":4,"codes":[{"button_id":"POWER_ON","operation_id":1,"button_code":"A90F0012"},{"button_id":"POWER_OFF","operation_id":2,"button_code":"C70F0034"},{"button_id":"VOLUME_UP","operation_id":4,"button_code":"E50F0056"},{"button_id":"VOLUME_DOWN","operation_id":5,"button_code":"F40F0067"}]}
```
Learn request (required Idempotency-Key header, unique learning event):
```json
{"manufacturer":"Sony","device_type":"Television","model_number":"BraviaXT1200","button_id":"POWER_ON","button_code":"A90F0012"}
```
Learn response data (201 insert / 200 update):
```json
{"manufacturer":"Sony","device_type":"Television","model_number":"BraviaXT1200","button_id":"POWER_ON","operation_id":1,"action":"INSERTED"}
```
For update use UPDATED. Derive operation_id from dictionary and controller identity from verified credentials. Sample codes are illustrative; wire code format remains pending firmware agreement.

Catalog response data examples:
```json
{"manufacturers":["LG","Sony"],"next_token":null}
```
```json
{"manufacturer":"Sony","device_types":["Television","Soundbar"],"next_token":null}
```
```json
{"manufacturer":"Sony","device_type":"Television","models":["BraviaXT1200"],"next_token":null}
```
```json
{"dictionary_version":1,"device_type":"Television","buttons":[{"button_id":"POWER_ON","operation_id":1,"display_name":"Power On"}],"next_token":null}
```
Catalog pagination: default 50, max 200 (proposed), opaque scope-bound tokens, deterministic order. Empty existing catalog returns 200 empty list; unknown parent or model returns 404. Download all codes using Query with internal pagination; no silent truncation. Validate response size against gateway/Lambda limits and agree on chunking if necessary. Both retrieval endpoints share service logic.

## Persistence and concurrency
One authoritative code per manufacturer/device type/model/button. Canonical normalized PK `SONY#TELEVISION#BRAVIAXT1200`, SK `BUTTON#POWER_ON`; escape delimiters and define canonical identifiers. Store button_id, operation_id, button_code, code_hash, timestamps, first/last controller and submission_count. Dictionary enforces immutable one-to-one mapping. Use DynamoDB on-demand initially, Query not Scan, catalog key items or approved indexes. Maintain catalog consistency on accepted inserts via transaction or reliable reconciliation. No catalog creation on rejected writes.

Atomic conditional update: `attribute_not_exists(PK) OR code_hash = :incoming_hash`; preserve code on match, update metadata/count only. Different code: reject 409, preserve master, durable conflict audit and RED ALERT via Streams/SNS with retries, deduplication and failure alarm. First successful write wins, not proof of correctness. Idempotency scoped to authenticated principal + route + key, payload fingerprint, atomic mutation/result recording; same key same payload returns original outcome, different payload 409. Retention proposed 24 hours. No duplicate counters or alerts on retry. Resolve normalization, RAW tolerance and AC state handling before production; tolerance comparison requires race-safe version check rather than simple hash equality. No arbitrary controller overwrite.

## Response contract
```json
{"success":true,"code":"IR_CODES_RETRIEVED","message":"IR codes retrieved successfully","data":{},"error":null,"meta":{"request_id":"req-001","timestamp":"2026-12-06T07:30:00Z","api_version":"1.0"}}
```
Errors: success=false, data=null, error object with retryable and optional safe details; conflict adds severity RED and conflict_id. Never expose stack traces or AWS internals.

| HTTP | Application code |
|---|---|
| 200 | Endpoint success code / IR_CODE_UPDATED |
| 201 | IR_CODE_INSERTED |
| 400 | INVALID_REQUEST |
| 401 | AUTHENTICATION_FAILED |
| 403 | ACCESS_DENIED / CONTROLLER_NOT_AUTHORIZED |
| 404 | IR_RESOURCE_NOT_FOUND |
| 409 | IR_CODE_CONFLICT / IDEMPOTENCY_KEY_CONFLICT |
| 413 | PAYLOAD_TOO_LARGE |
| 415 | UNSUPPORTED_MEDIA_TYPE |
| 422 | INVALID_BUTTON_ID / INVALID_BUTTON_CODE |
| 429 | RATE_LIMIT_EXCEEDED |
| 500 | INTERNAL_SERVER_ERROR |
| 503 | SERVICE_UNAVAILABLE |
| 504 | GATEWAY_TIMEOUT |

## Security
Authenticate and authorize every request. Reuse existing IoT identity where possible; verify cryptographic proof, registered active controller, revocation and route permission. Never trust body controller_id. Only genuine controllers with learn permission can upload. Authorized services can read catalog/codes; default deny. TLS, least privilege, replay protection, rotation, no fleet-wide secret. Apply strict schema, size and content-type validation; normalize names without merging distinct models. Reject unknown fields where contract permits.

All application responses including business errors encrypted with approved identity-specific JWE/AES-256-GCM over TLS. Wire envelope `{ "version":"1", "format":"JWE_COMPACT", "payload":"<encrypted-jwe-token>" }`. Unique nonce per key, protected headers, key rotation, secure provisioning, no plaintext fallback. Agree key establishment and JWE algorithm with firmware. Gateway-generated errors or unauthenticated requests may lack trusted recipient key: minimal non-sensitive TLS error or empty body; explicitly approve exception. HTTP status and headers remain visible. KMS at rest, secrets in approved secret store, no keys in env files/logs.

## Rate limits and configuration
Proposed initial per authenticated identity limits: learn 10 requests/sec burst 20; download 2/sec burst 5; each read route 5/sec burst 10; aggregate 20/sec burst 40. Gateway stage protection 1000/sec burst 2000 (validate quotas and workload). Distributed atomic token bucket or existing equivalent; API Gateway throttling alone is best effort and not per-device. Return 429 and Retry-After; exponential backoff with jitter. Rate limit invalid traffic at gateway/network boundary. Fail closed or approved safe fallback if limiter unavailable. Load-test 80:20 and 95:5, 463 uploads/sec illustrative peak.
```dotenv
IR_LEARN_RPS=10
IR_LEARN_BURST=20
IR_DOWNLOAD_RPS=2
IR_DOWNLOAD_BURST=5
IR_READ_RPS=5
IR_READ_BURST=10
IR_IDENTITY_RPS=20
IR_IDENTITY_BURST=40
IR_GATEWAY_RPS=1000
IR_GATEWAY_BURST=2000
IR_PAGE_DEFAULT=50
IR_PAGE_MAX=200
IR_IDEMPOTENCY_TTL_SECONDS=86400
LOG_LEVEL=INFO
```
Use validated deployment configuration/IaC and Lambda environment variables; gateway settings applied through IaC, not runtime env alone. Separate dev/stage/prod. No secrets in .env. Defaults are proposals, not measured limits.

## Logs, audit, monitoring
Structured JSON logs with timestamp, level, request_id, route, principal (safe identifier), status, app code, latency, environment, trace_id. DEBUG validation diagnostics (disabled prod by default); INFO accepted requests/outcomes; WARN invalid input/auth/throttling/conflicts; ERROR dependency failures; FATAL unrecoverable runtime/config failures. No credentials, keys, raw codes or full payloads in routine logs. Separate access-controlled audit records for auth decisions, inserts/updates/rejections, conflict IDs, administrative changes, key/config changes; actor, target, outcome, time, correlation ID. Conflict evidence encrypted and restricted. CloudWatch metrics/alarms for 4xx/5xx/429, latency, Lambda errors, DynamoDB throttles, conflicts, stream lag and notification failures. Retention and audit immutability per policy; CloudTrail for infrastructure changes.

## Deliverables and acceptance
- AWS discovery report and approved architecture; IaC and rollback plan.
- Production code with shared auth, rate limiter, validation, encryption, response and audit middleware; repository/catalog services; conflict alerting.
- OpenAPI 3.0.3 YAML: every operation, schema, required fields, limits, security scheme, headers, encrypted wire response and plaintext examples, all applicable statuses, pagination, idempotency, error exceptions. Validate/lint in CI.
- Postman collection v2.1 for all seven routes, dev/stage environment template (no secrets), approved auth and JWE decryption test helper, positive/negative tests. Run from private network or approved bridge. Do not use production credentials.
- Unit, integration, concurrency, security and load tests; verify simultaneous same/different codes, duplicate retry, unauthorized/revoked controller, rate limits, catalog consistency, encryption/tamper/key rotation, no public access, no scans, alert delivery/retry and no secret leakage. Test maximum payload and pagination. Provide test evidence and runbook.

## Copy-ready implementation prompt for Nitin and team
Implement the IR Blaster APIs exactly as specified above, using existing AWS infrastructure and conventions. First inspect AWS and submit a reuse/gap report; obtain approval before provisioning or changing production. Build the six required endpoints and proposed button dictionary endpoint subject to approval. Enforce genuine-controller-only learning, atomic conditional upsert, immutable master codes on conflict, durable RED ALERT, idempotency, private connectivity, per-identity configurable rate limits, encrypted response envelopes, structured logs and separate audit logs. Reuse shared services; avoid scans and duplicate infrastructure. Deliver validated OpenAPI 3.0.3, Postman collection/environment, IaC, automated tests, deployment/rollback runbook and security/load-test evidence. Raise blockers rather than assume credentials, key format, IR normalization, AC state semantics, catalog design or connectivity. Do not mark implementation complete until acceptance tests pass.

## Pending approvals
Existing AWS inventory, controller connectivity/authentication, encryption key provisioning and gateway error exception, button code wire format/normalization, AC state commands, catalog keys, operation ID assignments, rate defaults, retention and API-07. This is a development specification, not deployed APIs or generated OpenAPI/Postman artifacts; those are required team deliverables.
