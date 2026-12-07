# IR Blaster — Cloud Architecture & Database Decision

**Audience:** Product, firmware, cloud and engineering teams | **Status:** DynamoDB selected; authoritative-code rules agreed; revised identifiers and implementation details proposed.

## 1. What are we building?
An IR blaster learns infrared signals from physical appliance remotes and replays them to control TVs, ACs, set-top boxes and other appliances. Controllers are the only source of learned codes. A shared cloud library lets future controllers download existing codes instead of learning every button again. Downloaded codes are stored locally in flash, so normal button presses work offline and do not query the cloud.

```mermaid
flowchart LR
 A[Physical remote] -->|Learn IR| B[Controller]
 B -->|Upload one button| C[Cloud repository]
 C -->|Download all buttons| B
 B --> D[Local flash]
 D -->|Replay IR| E[Appliance]
 F[Mobile app] -->|Configure| B
```

## 2. Workload and sizing
Learning produces one upload per button; downloading typically produces one request per appliance. Therefore writes can dominate initially; reuse may increase reads as the library matures. These are API request ratios, not measured database operation ratios.

| Scenario | Writes | Reads |
|---|---:|---:|
| Initial learning | 90% | 10% |
| Design baseline | 80% | 20% |
| Stress test | 95% | 5% |
| Growing library | 50% | 50% |
| Mature library (illustrative) | 20% | 80% |

A ratio alone does not determine database choice: 80 writes/sec and 80,000 writes/sec are very different workloads.

Assume 3 appliances/controller, 40 buttons/appliance, all learned over 30 days, peak 10× average. Uploads = controllers × appliances × buttons; average/sec = uploads ÷ (days × 86,400).

| Controllers | Uploads | Avg/sec | Peak/sec |
|---:|---:|---:|---:|
| 10,000 | 1.2 million | 0.46 | 4.6 |
| 100,000 | 12 million | 4.63 | 46.3 |
| 1 million | 120 million | 46.3 | 463 |
| 5 million | 600 million | 231 | 2,315 |
| 10 million | 1.2 billion | 463 | 4,630 |

The later calculator scenario used **30 appliances/controller**: 100,000 controllers × 30 × 40 = 120 million uploads, 46.3/sec average, 463/sec peak, and 122.88 GB of raw payload at 1,024 bytes/upload if all submissions are retained. These are assumptions, not forecasts. Retries, catalog updates, indexes and verification can add database operations.

A master library of 10,000 models × 50 buttons = 500,000 codes; at 500 bytes each, payload storage is 250 MB. The earlier 2–3× overhead estimate was a rough relational database planning assumption, not a DynamoDB billing estimate.

## 3. Database comparison and decision
| Criterion | PostgreSQL | MongoDB | DynamoDB | Cassandra |
|---|---|---|---|---|
| Concurrent writes | High | High | High, distributed | High, distributed |
| Horizontal scaling | More complex | Sharding | Managed | Native |
| Flexible code payload | JSONB/BYTEA | Documents | Maps/binary | Supported |
| Catalog queries | Flexible SQL | Flexible | Key-based | Key-based |
| Duplicate prevention | Unique constraints | Unique indexes | Conditional writes | More complex |
| Operations | Instance/connection management | Cluster management | Serverless | Higher complexity |
| Portability | High | High | AWS-specific | High |

Initially PostgreSQL + JSONB was preferred for relational integrity, flexible queries and simple deduplication; a queue could absorb write bursts. MongoDB was a reasonable alternative (avoid one frequently updated document per model). Cassandra was unnecessary for this master-data workload. DynamoDB was initially ranked lower because of key design, hot partitions and AWS dependency.

**Final decision: Amazon DynamoDB.** The entire existing IoT suite already uses AWS, DynamoDB and serverless Lambda. The original six API access patterns need no complex joins, and introducing PostgreSQL adds a second database stack without a demonstrated benefit. DynamoDB offers managed scaling, native Lambda integration, conditional writes, encryption and pay-per-request capacity. Earlier subjective scoring slightly favored DynamoDB; it was not a benchmark and is superseded by this infrastructure fact.

## 4. Architecture and DynamoDB configuration
```mermaid
flowchart TD
 C[Controllers] --> G[API Gateway: auth and throttling]
 G --> W[Upload Lambda]
 G --> R[Read Lambda]
 W -->|Initial synchronous path| D[(DynamoDB)]
 W -. Optional burst buffering .-> Q[SQS]
 Q --> P[Consumer Lambda: validate and deduplicate]
 P --> D
 D --> R
 R -->|Encrypted response| C
 K[KMS / IAM / CloudWatch] --- D
```
Start with direct Lambda writes; introduce SQS and a consumer Lambda if bursts or asynchronous processing justify it. A queued acknowledgment means accepted, not published. Use on-demand capacity, point-in-time recovery, encryption at rest, least-privilege IAM, CloudWatch alarms and no unnecessary secondary indexes. Redis is optional later, not required initially. RabbitMQ/Kafka were earlier generic queue alternatives; SQS fits AWS best.

### Revised repository design (proposed keys)
We compared one item per model, one item per button, and reusable code sets shared across models. A model item is simple to download but updating a 100 KB item costs about 100 WRUs versus about 1 WRU for a 1 KB button item (excluding overhead). Shared code sets save storage but add mapping complexity. **Selected logical design: one authoritative item per manufacturer, device type, model and operation.** Shared code sets are deferred.

| PK | SK | Purpose |
|---|---|---|
| MANUFACTURERS | SONY | List manufacturers |
| MANUFACTURER#SONY | TYPE#TELEVISION | List device types |
| SONY#TELEVISION | MODEL#BRAVIAXT1200 | List models |
| SONY#TELEVISION#BRAVIAXT1200 | BUTTON#POWER_ON | Button code |
| SONY#TELEVISION#BRAVIAXT1200 | BUTTON#VOLUME_UP | Button code |

Catalog rows are a proposed starting design, not finalized. Normalize identifiers, escape separators, preserve display names, and create catalog entries idempotently with the first accepted code. Query all pages (1 MB per page) for model downloads; GetItem for a single button. No scans needed for these access patterns. Earlier PostgreSQL design used manufacturer, device type, model and code tables with unique constraints.

```json
{"PK":"SONY#TELEVISION#BRAVIAXT1200","SK":"BUTTON#POWER_ON","manufacturer":"Sony","device_type":"Television","model_number":"BraviaXT1200","button_id":"POWER_ON","operation_id":1,"button_code":"A90F0012","code_hash":"<canonical-sha256>","submission_count":15,"first_learned_by":"CTRL0001","last_learned_by":"CTRL0015","created_at":"2026-12-06T06:00:00Z","updated_at":"2026-12-06T06:15:00Z"}
```
Keys, names, IDs, hashes and codes are illustrative. `button_code` may be a String, Map or Binary depending on firmware format; final encoding is pending. Counts represent accepted submissions, not necessarily distinct controllers.

```mermaid
flowchart TD
 C[Controller] --> L[Upload Lambda]
 L --> M[(IR_BUTTON_MASTER)]
 L --> R[(IR_CODE_REPOSITORY)]
 L -->|Conflict| X[(IR_CODE_CONFLICTS)]
 X --> S[DynamoDB Streams]
 S --> N[Notification Lambda and SNS]
 N --> E[Engineering RED ALERT]
```
Three tables are proposed: engineering-managed button dictionary, controller-contributed repository (including proposed catalog rows), and conflict audit table. Optional temporary submission/idempotency storage is separate.

### DynamoDB risks and mitigations
- **Hot partitions:** a popular model concentrates writes; a physical partition supports up to 1,000 WCU/sec. Adaptive capacity helps but does not eliminate hot keys. Monitor throttling; shard submission keys if necessary, deduplicate and avoid repeated updates to a single counter. Sharding master keys would require fan-out reads.
- **Cost:** standard writes round item size up to 1 KB (500 B/1 KB = 1 WRU; 2/5/10 KB = 2/5/10 WRUs). Include keys and metadata; indexes, transactions and failed conditional operations can add cost. On-demand is not unlimited instantaneous scaling.
- **Size:** 400 KB maximum per item; one button per item is appropriate. Validate maximum RAW payload; use binary encoding if needed.
- **Access patterns:** new ad hoc queries may need indexes or analytics exports. Current APIs need no scans with the proposed keys.

## 5. Atomic upsert, conflicts and RED ALERT
10,000 controllers learning the same 40 buttons generate 400,000 submissions but potentially only 40 master codes (99.99% duplicates). The earlier options included overwrite, reject duplicates, retain alternatives, retain every submission, or maintain a master plus history. The agreed rule supersedes these alternatives: never store a second authoritative code for the same operation.

| Incoming submission (Sony / Television / BraviaXT1200) | Result |
|---|---|
| POWER_ON / A90F0012, no existing item | INSERT (201) |
| POWER_ON / A90F0012, same existing code | UPDATE metadata (200) |
| POWER_ON / B80F0023, existing A90F0012 | REJECT + RED ALERT (409) |
| POWER_OFF / C70F0034, new operation | INSERT (201) |
| Same code for another model, type or manufacturer | INSERT if that key is new |
| Unknown button ID or inconsistent mapping | Reject as invalid |

```mermaid
flowchart TD
 A[Authenticate and validate upload] --> B[Resolve button ID and normalize code]
 B --> C{Atomic conditional update}
 C -->|New key| D[Insert master code]
 C -->|Matching code| E[Update metadata only]
 C -->|Different code| F[Reject and preserve master]
 F --> G[Persist conflict audit]
 G --> H[RED ALERT via Streams and SNS]
 D --> I[Encrypted response]
 E --> I
 G --> I
```
Use DynamoDB UpdateItem with condition `attribute_not_exists(PK) OR code_hash = :incoming_hash`. Set immutable code, hash and first-learned fields with `if_not_exists`; update last controller, timestamp and atomic submission counter. Do not use a separate read followed by an unconditional write. Concurrent different uploads: first successful write wins; later conflicting writes fail. Use request IDs and durable idempotency (transaction if needed) so retries do not inflate counts. The hash condition assumes deterministic canonicalization; tolerance-based matching instead requires reading the current code and a conditional compare-and-swap against its stored hash/version.

On conflict, preserve the master and persist an audit record before returning 409. Proposed audit fields: conflict_id, manufacturer, device_type, model_number, button_id, operation_id, existing_code, incoming_code, existing_controller_id, incoming_controller_id, severity=RED, status=OPEN, detected_at, request_id. Use Streams + notification Lambda + SNS with retries, deduplication and failure monitoring. Conflict codes are never downloaded as master codes. Administrative correction, first-code verification/publication policy and retention remain open; the first accepted code is not necessarily correct. Earlier pending-verification and alternative-code proposals are not the default upsert contract. Increment code-set version only for content changes; use version checks for multi-page downloads.

## 6. IR code representation
IR signals are bursts of a carrier (often 38 kHz). Store decoded protocol data when recognized and complete RAW mark/space durations otherwise. The following waveform is schematic, not a measured capture.

```text
IR envelope:  ┌─────────┐     ┌─┐  ┌─┐     ┌─┐
           ───┘         └─────┘ └──┘ └─────┘ └──
              MARK       SPACE     data pulses → time
              9000 µs    4500 µs   (illustrative)
```

Decoded example:
```json
{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"E0E040BF","repeat_count":0}
```
RAW example (abbreviated; actual capture must be complete):
```json
{"format":"RAW","protocol":"UNKNOWN","frequency_hz":38000,"timing_unit":"us","starts_with":"MARK","data":[9000,4500,560,560,560,1690],"repeat_count":0}
```
A demodulating IR receiver generally cannot measure carrier frequency directly; use a known protocol/configured value or suitable measurement hardware. Define bit order, repeat frames, toggle bits and timing gaps with firmware. All sample codes are illustrative, not validated for the named appliance.

### 6.1 Button ID dictionary (revised proposal)
No predefined firmware dictionary exists. Define a shared contract for firmware, cloud and mobile application. `button_id` is a readable globally unique dictionary key (e.g. POWER_ON); `operation_id` is its unique numeric counterpart (proposed uint16, 1–65535, zero invalid); `display_name` is localizable UI text; `button_code` is the actual appliance-specific IR signal. The numeric ID identifies an operation, not executable logic. Both IDs have a permanent one-to-one mapping; never reuse IDs or create manufacturer-specific aliases for the same operation. Use uppercase letters, digits and underscores. Repository uniqueness is the model key plus button ID, not button ID alone.

| Proposed range | Operations (draft assignments in listed order) |
|---|---|
| 1–99 Common | 1–24: POWER_ON, POWER_OFF, POWER_TOGGLE, VOLUME_UP, VOLUME_DOWN, MUTE_TOGGLE, OK, BACK, HOME, MENU, NAV_UP, NAV_DOWN, NAV_LEFT, NAV_RIGHT, EXIT, INPUT_SOURCE, PLAY, PAUSE, STOP, NEXT, PREVIOUS, FAST_FORWARD, REWIND, SLEEP; 30–39: NUM_0–NUM_9 |
| 100–199 TV | 100–118: CHANNEL_UP, CHANNEL_DOWN, CHANNEL_RECALL, GUIDE, INFO, HDMI_1, HDMI_2, HDMI_3, HDMI_4, PICTURE_MODE, ASPECT_RATIO, SUBTITLE, NETFLIX, YOUTUBE, PRIME_VIDEO, RED, GREEN, YELLOW, BLUE |
| 200–299 AC | 200–216: TEMP_UP, TEMP_DOWN, MODE_COOL, MODE_HEAT, MODE_DRY, MODE_FAN, MODE_AUTO, FAN_SPEED_LOW, FAN_SPEED_MEDIUM, FAN_SPEED_HIGH, FAN_SPEED_AUTO, SWING_ON, SWING_OFF, SWING_TOGGLE, TURBO, ECO, DISPLAY_TOGGLE |
| 300–399 Set-top box | 300–304: RECORD, LIVE_TV, FAVOURITES, EPG, AUDIO_LANGUAGE |
| 400–499 Audio | 400–407: BASS_UP, BASS_DOWN, TREBLE_UP, TREBLE_DOWN, BLUETOOTH, OPTICAL, AUX, SURROUND_TOGGLE |
| 500–599 Fan | 500–508: SPEED_UP, SPEED_DOWN, SPEED_1, SPEED_2, SPEED_3, SPEED_4, SPEED_5, OSCILLATION_TOGGLE, BREEZE_MODE |
| 600–699 Projector | 600–605: KEYSTONE_UP, KEYSTONE_DOWN, ZOOM_IN, ZOOM_OUT, FREEZE, BLANK |
| 700–799 Media player | 700–703: EJECT, DISC_MENU, REPEAT, SHUFFLE |
| 800–999 / 1000–9999 / 10000–65535 | Reserved categories / future standard operations / expansion |

Common operations are reused across device categories. Review overlapping semantics (e.g. GUIDE/EPG) before freezing assignments; not every device supports every operation. Proposed dictionary table `IR_BUTTON_MASTER` uses string button_id as key, numeric operation_id, display_name, category, applicable_device_types, description, is_active, introduced_version, created_at. Engineering controls assignments; enforce numeric uniqueness with a transactional reservation item or equivalent controlled registry, not merely a GSI. Controllers cannot create IDs. Cloud derives operation_id from the dictionary.

```mermaid
flowchart LR
 B[POWER_ON] --> O[operation_id: 1]
 B --> D[display_name: Power On]
 B --> S[Sony model: A90F0012]
 B --> T[Samsung model: B80F0023]
```

### 6.2 Code comparison
Exact byte comparison is deterministic but RAW captures of the same command may differ (9000 vs 8995 microseconds, 4500 vs 4510, 560 vs 555). Hashing original captures can cause false RED ALERTS. Prefer canonical decoded protocol commands, or protocol-aware normalization/tolerance for RAW captures. Preserve meaningful repeat, toggle and state information. Exact format (hex, RAW, Base64 binary, decoded or proprietary) and equivalence rules must be agreed with firmware before deployment.

**AC special case:** many AC remotes send the entire state, not an incremental button command. A learned TEMP_UP may actually set 24°C. Support state-based IDs and eventually protocol-specific state generation.
```json
{"button_id":"STATE_COOL_24_AUTO","state":{"power":true,"temperature_c":24,"mode":"COOL","fan_speed":"AUTO","swing":"OFF"},"button_code":{"format":"DECODED","protocol":"AC_VENDOR_SPECIFIC","frequency_hz":38000,"bit_length":128,"data":"00112233445566778899AABBCCDDEEFF"}}
```

### 6.3 What each stored field is for
Every field in a stored code exists so that a different controller, in another customer's home, can rebuild the exact infrared signal the original remote sent. The appliance never sees the JSON; it only sees flashes of light. A download returns each code like this:

```json
"button_code": {"bit_length":32,"data":"e0e040bf","format":"DECODED","frequency_hz":38000,"protocol":"SAMSUNG32","repeat_count":0},
"code_hash": "55f23a83f794f16bc6695e4a02994a24d6140f79190333eb0a38379f5f59cd57"
```

| Field | Used by | Purpose | Without it |
|---|---|---|---|
| `format` | controller + IR | says how to read `data`: a protocol message (DECODED) or raw mark/space timings (RAW). Optional on learn: IR infers DECODED for a hex string, RAW for a list | the controller cannot tell whether `data` is hex to encode or timings to replay |
| `protocol` | controller | the encoding recipe: header, how a 1 and a 0 are timed, trailing gap. The controller's encoder for that protocol turns `data` into light. Optional on learn; stored as `UNKNOWN` if absent | `data` is numbers with no recipe; the code cannot be transmitted |
| `data` | controller | the message itself; `e0e040bf` is Samsung address `E0` sent twice, command `40` (power), and `BF` (`40` inverted, an error check) | there is no code |
| `bit_length` | controller + IR | how many bits to send. Any width from 1 to 2048; for widths that are not whole hex digits the value sits in the low bits (Philips RC5 13-bit: `1a0c`). IR stores exactly ceil(bit_length / 4) hex digits, so `0a90` and `a90` at 12 bits are one code | the controller sends extra leading zero bits and the appliance ignores the signal |
| `frequency_hz` | controller | the carrier rate the LED must flicker at; the appliance's receiver listens only at its own rate. 20,000–60,000 Hz; 38,000 if omitted | the controller guesses 38 kHz, wrong for Philips (36 kHz) and some AC brands |
| `repeat_count` | controller | repeat frames to send after the first; some appliances react only to a held button (volume on some TVs, many set-top boxes). 0–100; 0 if omitted | one frame only, so hold-to-repeat buttons may not respond |
| `code_hash` | IR + controller | SHA-256 of the canonical code (all fields above, key-sorted). IR compares it on every learn to decide same code (200) or conflict (409). A controller can compare it with its stored copy to skip re-downloading or re-writing an unchanged code | conflict detection needs a full comparison, and controllers re-download everything |

To transmit a DECODED code a controller needs `protocol`, `data`, `bit_length`, `frequency_hz` and `repeat_count`; `format` selects the path; `code_hash` is for change detection only.

**Open issue: false conflicts on DECODED codes.** `code_hash` covers every field, including `repeat_count` and `frequency_hz`. If controller A learns POWER with a short press (`repeat_count: 0`) and controller B learns the same button with a longer press (`repeat_count: 2`), the hashes differ: B gets a 409 and a RED alert for what is the same button. A reported carrier of 37,900 Hz against a stored 38,000 Hz does the same. RAW codes are not affected, because they are also compared by a coarse signature that ignores repeats and small timing differences. Proposed fix: compare DECODED codes on the fields that identify the button (`protocol`, `bit_length`, `data`) and treat `repeat_count` and `frequency_hz` as updatable attributes, keeping stored hashes compatible. Agree with firmware how these two fields are filled before changing it.

## 7. API contract (proposed)
Base path `/v1/ir`. Examples below are decrypted logical JSON; actual application responses are encrypted. Authenticate all endpoints.

| Method | Endpoint | Input |
|---|---|---|
| POST | /codes/download | manufacturer, device_type, model_number |
| POST | /codes/learn | same + one code + request_id |
| GET | /manufacturers | none |
| GET | /device-types | manufacturer |
| GET | /models | manufacturer, device_type |
| GET | /codes | manufacturer, device_type, model_number; optional button_id |
| GET | /buttons | device_type (proposed seventh API) |

### 7.1 Download all codes (POST)
Request:
```json
{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700"}
```
200 response (example subset of a hypothetical library):
```json
{"status":"SUCCESS","data":{"manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700","code_set_version":1,"total_codes":2,"codes":[{"button_id":"POWER_TOGGLE","operation_id":3,"button_code":{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"E0E040BF","repeat_count":0}},{"button_id":"VOLUME_UP","operation_id":4,"button_code":{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"E0E0E01F","repeat_count":0}}]}}
```
404 response: `{"status":"FAILED","error_code":"IR_CODES_NOT_FOUND","message":"No IR codes available for this model","data":null}`. Controller can initiate learning.

### 7.2 Upload one learned code (POST)
```json
{"request_id":"550e8400-e29b-41d4-a716-446655440000","manufacturer":"Samsung","device_type":"TV","model_number":"UA43AU7700","code":{"button_id":"MUTE_TOGGLE","button_code":{"format":"DECODED","protocol":"SAMSUNG32","frequency_hz":38000,"bit_length":32,"data":"E0E0F00F","repeat_count":0}}}
```
Derive controller ID from authenticated identity, not request data. Request ID enables safe retries.
Logical responses before encryption:
```json
{"status":"SUCCESS","action":"INSERTED","button_id":"MUTE_TOGGLE","operation_id":6}
```
```json
{"status":"SUCCESS","action":"UPDATED","button_id":"MUTE_TOGGLE","operation_id":6}
```
```json
{"status":"FAILED","action":"REJECTED","error_code":"IR_CODE_CONFLICT","severity":"RED","conflict_id":"CONFLICT-000001"}
```
201 = inserted; 200 = matching code, metadata updated; 409 = conflicting code, RED ALERT. 202 is reserved for optional durable queue acceptance, not a conflicting alternative. The nested `code` upload envelope above is the original proposal; a flat button_id/button_code payload was also discussed. Choose one contract with firmware before freezing.

### 7.3 Catalog and retrieval (GET)
| Request | Example decrypted response |
|---|---|
| `/manufacturers` | `{"status":"SUCCESS","data":{"total":5,"manufacturers":["Samsung","LG","Sony","Daikin","Voltas"]}}` |
| `/device-types?manufacturer=Samsung` | `{"status":"SUCCESS","data":{"manufacturer":"Samsung","total":3,"device_types":["TV","AC","SOUND_BAR"]}}` |
| `/models?manufacturer=Samsung&device_type=TV` | `{"status":"SUCCESS","data":{"manufacturer":"Samsung","device_type":"TV","total":3,"models":["UA43AU7700","UA55AU7700","UA65AU7700"]}}` |
| `/codes?manufacturer=Samsung&device_type=TV&model_number=UA43AU7700` | Same response as POST download; optional `button_id` filters one code. |

Proposed `/buttons?device_type=TELEVISION` returns `{"status":"SUCCESS","dictionary_version":1,"device_type":"TELEVISION","buttons":[{"button_id":"POWER_ON","operation_id":1,"display_name":"Power On"}]}` (abbreviated). The app can build a learning interface from applicable dictionary entries and show only model-supported buttons in normal use.

Reuse the same backend retrieval function for POST and GET. Catalog examples are illustrative. Add pagination for large lists. HTTP statuses: 200 success, 201 created, 202 accepted, 400 malformed, 401 unauthenticated, 403 forbidden, 404 missing, 409 code conflict or request ID reused with different data, 422 invalid code, 429 throttled, 500 server error.

## 8. Encryption and security
Use HTTPS (TLS 1.2/1.3) plus application-level AES-256-GCM response encryption using JWE (RFC 7516). Authenticate controllers with existing device credentials or mTLS. Use a unique key per controller, secure provisioning, KMS-backed cloud key management, key rotation, replay protection and secure boot/flash encryption where supported. Mobile/admin clients need their own authenticated key strategy. Encrypt upload bodies too if application-level request confidentiality is needed.

```mermaid
sequenceDiagram
 participant C as Controller
 participant A as Cloud API
 C->>A: Authenticated HTTPS request
 A->>A: Retrieve or process code
 A->>A: Encrypt JSON using AES-256-GCM
 A-->>C: JWE encrypted response
 C->>C: Verify tag, decrypt, store locally
```
JWE flattened JSON envelope (placeholders, not real ciphertext):
```json
{"protected":"<base64url-header>","encrypted_key":"","iv":"<base64url-96-bit-nonce>","ciphertext":"<base64url-ciphertext>","tag":"<base64url-128-bit-tag>"}
```
Decoded protected header: `{"alg":"dir","enc":"A256GCM","kid":"CTRL000123-KEY-V1","request_id":"550e8400-e29b-41d4-a716-446655440000"}`.
Never reuse a nonce with the same key; verify tag before processing. Bind responses to requests and reject replay using request IDs/timestamps and appropriate tracking. Use separate directional keys if encrypting both directions. Base64 is not encryption. Encrypt all application success/error bodies when recipient key is known; authentication failures and gateway/network errors without a trusted key may only be TLS-protected and must reveal no sensitive information. HTTP status and URL metadata are not hidden by JWE. Database encryption at rest is separate from response encryption.

## 9. Implementation roadmap and handoff to Nitin
1. Core: DynamoDB keys/catalog, six original APIs plus proposed dictionary API, device authentication, encrypted responses, RAW/DECODED support and local flash.
2. Reliability: idempotency, verification, versioning, retries, key rotation, monitoring; optional SQS with consumer Lambda and dead-letter queue.
3. Advanced: AC state generation, admin review and possible shared-code optimization without violating one-code uniqueness; controllers remain the sole code source.
4. Scale: benchmark baseline and stress ratios, hot-model bursts, payload sizes, costs and latency; shard or cache only if evidence warrants it.

**Message for Nitin:** Please review the revised DynamoDB repository, dictionary and conflict tables, seven proposed API contracts and encryption flow. Our existing AWS serverless stack is the reason for selecting DynamoDB. Align with firmware on encoding, button IDs, maximum payload, flash capacity and key provisioning before freezing the interface. Confirm identifier mapping, conflict alerts, duplicate retention, verification policy and expected peak load. No email has been sent.

## 10. Open decisions and references
Agreed: DynamoDB, one authoritative code per model/operation, button ID and button code, shared dictionary, insert/match-update/conflict-reject with RED ALERT. Proposed: readable string button ID, numeric operation ID, three tables, exact ID assignments and seventh API. Pending: catalog keys, AC state identifiers, code encoding and normalization, DECODED comparison fields (section 6.3: `repeat_count` and `frequency_hz` currently cause false conflicts), admin correction, verification, alert recipients and retention. AC state example above is provisional and requires dictionary mapping before use.

The 80:20 and 95:5 ratios, appliance counts, traffic peaks, payload sizes and retention are assumptions. Controller chipset/IR library, exact firmware format, verification criteria, actual throughput and AWS cost are not yet validated. The document is a consolidated summary rather than a verbatim transcript; diagrams are embedded Mermaid/text illustrations (Mermaid-compatible viewers render them visually). No external photos are required to explain the design.

- [DynamoDB partition key design](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-partition-key-design.html)
- [DynamoDB constraints](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Constraints.html)
- [DynamoDB on-demand capacity](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/on-demand-capacity-mode.html)
- [JSON Web Encryption — RFC 7516](https://www.rfc-editor.org/rfc/rfc7516)
