# IR Blaster — SA Query Decisions & Implementation

**Date:** 2026-12-26
**Scope:** Honeywell client build (dev environment)
**Purpose:** For SA review and approval of the clarifications, decisions and implemented changes below.

---

## Implementation Summary

| # | Query topic | Decision | Implementation |
|---|---|---|---|
| 1 | Button mapping in Lambda env | Cannot use env; mapping in code bundle | Resolved by Query 11 |
| 2 | Manufacturer/device-type lists in env | Device types in env; manufacturers DDB; models in codes | No change |
| 3 | Manufacturers table: created_at, sk, optimize | Current design stands | No change |
| 4 | Read cost at 2M users | Estimate ~$8.55/mo registry reads | No change |
| 5 | Per-table cost estimate | Estimate ~$2.9–3.1k/mo | No change |
| 6 | `value` attribute | ID counter on `~NEXT-ID~` | No change |
| 7 | Learn idempotency / master key | Keep per-request key; no master key | No API change |
| 8 | Disable controller `/learn`, `/download` | Cognito-only already in place | Already deployed |
| 9 | Delete `digilux-ir-library-releases` | Option B: remove, return 404 | Implemented & deployed |
| 10 | Clean `digilux-ir-submissions` | Schema cleanup + reseed | Implemented & deployed |
| 11 | `digilux-ir-buttons` / mapping static | Option C: bundled static mapping | Implemented & deployed |
| 12 | Audit scope | Only security 401/403, learn, review | Implemented & deployed |
| 13 | Clean `digilux-ir-codes` | Schema cleanup + integer ids + reseed | Implemented & deployed |
| 14 | Revisit/optimize Lambdas | 4 feature Lambdas kept; optimized | Implemented & deployed |

---

## 1. Button mapping in Lambda env instead of DynamoDB

**Query:** Mapping is constant (max ~10% growth); avoid a DynamoDB table and keep mappings in a Lambda `.env` file.

**Clarification / decision:** Lambda env vars are capped at **4 KB per function**; the 232-button mapping is **48 KB** (27 KB minified), so it cannot fit in env. The table also held runtime review data (reviewer-added buttons, aliases). Initially kept in DDB; later, after SA confirmed the mapping is final (Query 11), the mapping was served from the **code-bundled `button_mapping.json`** and the table removed — satisfying the intent without env vars.

**What was implemented:** No env change for this query. The mapping was ultimately implemented under Query 11: bundled `button_mapping.json` served in memory; `digilux-ir-buttons` removed from app, CDK and dev.

**Status:** Resolved by Query 11.

---

## 2. Manufacturer list and device-type list in Lambda env; only models in DynamoDB

**Query:** Put the manufacturer and device-type lists in a Lambda env file; only models should be in DDB.

**Clarification / decision:**
- **Device types:** already in `config/dev.json` (`endpointTypes`) and injected as the `ENDPOINT_TYPES` Lambda env var (6 entries, ~100 bytes) — not in DDB.
- **Manufacturers:** must stay in the DDB registry (`digilux-ir-manufacturers`). The list is catalog-derived (brands with approved codes) and grows automatically on first sight; IDs are permanent integers allocated atomically. 500 manufacturers ≈ 10 KB, which would still exceed the 4 KB env cap. The table is tiny (~$0/month) and gives learn narrow IAM access without write access to the codes table.
- **Models:** already live in the codes table as catalog markers; there is no separate models table.

**What was implemented:** None — existing deployment already had device types in `ENDPOINT_TYPES`, manufacturers in the registry table, and models in catalog markers.

**Status:** No change — current design stands.

---

## 3. `digilux-ir-manufacturers`: `created_at`, secondary key, max 500, optimize Lambdas

**Query:** Relevance of `created_at`; why the secondary key; SA expects max 500 manufacturers; optimize related Lambdas.

**Clarification / decision:**
- `created_at` is write-only operational metadata (when a brand was first registered); never used for logic or API. Safe to keep or drop later.
- Sort key `sk` distinguishes the three row types under one partition: `M#<NAME>` (name→id), `I#<id>` (id→name), `~NEXT-ID~` (counter). It is required for the current key layout.
- 500 manufacturers is still tiny for DynamoDB (no GSI needed; 500 entries exceed the 4 KB env cap).
- Current per-request access is one `GetItem` or one `BatchGetItem`; optional cleanup candidates noted (unused `get_manufacturer()` helper, legacy reverse-row repair scan) — not required for correctness.

**What was implemented:** None — no functional or schema change was applied for this query. The optional helper/repair cleanups were not executed.

**Status:** No functional change — explanation only.

---

## 4. DynamoDB read cost at 500,000 devices × 4 users (2,000,000 users)

**Query:** What is the read cost if each request reads from DDB?

**Clarification / decision:**
- ap-south-1 on-demand price ≈ **$0.1425 per million RRUs**; a strongly consistent lookup = 1 RRU.
- 2M registry reads/day ≈ 60M/month ≈ **$8.55/month**.
- `/manufacturers` uses a BatchGet (up to 50 brands/page) — up to **50 RRU per call**; at 2M calls/day that is ~$427/month. Other per-request registry lookups are ~$0.14 per million calls.
- At scale, an in-Lambda TTL cache or denormalising `manufacturer_id` onto markers removes >95% of this; not needed at current/dev volume.

**What was implemented:** None — costing clarification only; no caching added.

**Status:** No change required now.

---

## 5. Per-table cost estimate at 2M users

**Query:** Price for each table assuming 2M users and representative calls.

**Clarification / decision:** With assumptions of 2 learns + 5 downloads + 5 catalog calls per user/day, DynamoDB request cost is ~**$2,900–$3,100/month**, dominated by rate-limit writes (~40%), submissions (transaction + two ALL-projection GSIs), and audit per download. The buttons/manufacturers dictionaries are negligible. Audit scope was later reduced (Query 12), lowering that line.

**What was implemented:** None — planning estimate only. (Audit removal under Query 12 subsequently reduced the audit write line item.)

**Status:** Planning estimate only — no change.

---

## 6. What is the `value` attribute in `digilux-ir-manufacturers`?

**Query:** What is `value`?

**Clarification / decision:** It is the **ID counter** on the reserved row `pk = ~REGISTRY~`, `sk = ~NEXT-ID~`, incremented atomically with `ADD value 1` when a new manufacturer is first seen. It is not a manufacturer's ID; each brand row stores `manufacturer_id`. Never delete the counter row while brands exist (IDs must never be reused).

**What was implemented:** None — explanation only; counter row logic unchanged.

**Status:** Explanation only — no change.

---

## 7. Learn idempotency with Flutter single-flight flow; master key needed?

**Query:** The app receives a code from the IR blaster, calls learn, and blocks further codes until the learn response; is idempotency needed? Is a master key needed?

**Clarification / decision:**
- **Keep idempotency.** Blocking prevents concurrent learns but not retries of the same learn after timeout/lost response/app restart/double tap. A retry without idempotency would overwrite the submission, increment `submission_count`, and add duplicate activity.
- **No master/global key.** The app generates one unique `Idempotency-Key` per learn attempt (e.g. UUID), reuses that exact key only for retries of the same learn, and uses a new key for every new learn. Same key + same payload replays the original response; same key + different payload returns 409.

**What was implemented:** None on the API — existing per-request idempotency already enforces this (kept as-is, Option A). This is an app-side rule: one fresh key per learn attempt, reused only for retries.

**Status:** Keep as-is — no API change.

---

## 8. Disable controller invoking `/learn` and `/download`; common resource, connections, topics

**Query:** Disable the controller flow to `/learn` and `/download` (Flutter app is responsible), without removing routes; disable common API resource, connections, message subscription/publication pool/topic.

**Clarification / decision:**
- Already implemented: both routes are **Cognito access-token only** (write scope) since 2026-12-17, on both the dedicated IR API and the platform API mirror. Their routes remain present.
- The controller role/alias, controller auth code, and IoT/subscription grants were **removed and deployed** (2026-12-23). There are **no IoT connections, topic subscriptions or publication pools** for learn/download in `ir-blaster`; the only SNS topic is `digilux-ir-alerts` (ops alarms), retained.
- Any platform-side "common resource / controller topic" is outside this repo; SA to name the resource if one still exists elsewhere.

**What was implemented:** Already delivered before this query: Cognito-only auth on learn/download (2026-12-17), and controller auth/role/alias, legacy conflict notifier and IoT grants removed and deployed (2026-12-23). No `/learn` or `/download` route was deleted. No additional change was made for this query.

**Status:** Already satisfied in IR stacks; no further change needed.

---

## 9. Delete `digilux-ir-library-releases`

**Query:** The Honeywell build does not need releases; delete `digilux-ir-library-releases`.

**Clarification / decision (Option B):**
- Removed from the `IR-blaster-Library` stack/env/IAM and deleted from dev (table was empty; verified `ResourceNotFoundException`).
- RELEASE and export paths now return **`404 NOT_AVAILABLE`** (no feature code removed silently); `digilux-ir-library-access` unchanged.
- Local library tests: 229 passed.

**What was implemented:**
- Removed the releases table construct, env var and IAM from the library CDK stack and deployed `digilux-ir-library`.
- Deleted the dev table `digilux-ir-library-releases` and verified it no longer exists.
- Removed release create/list/download/export handlers and replaced RELEASE/export responses with `NOT_AVAILABLE` (404); updated mailer/local store/admin tools/README/tests.
- Kept `digilux-ir-library-access` table and subscription access behavior.

**Status:** Implemented and deployed.

---

## 10. Clean `digilux-ir-submissions` and its attributes

**Query:** Clean the table; `button_id` shown as string; explain/keep/remove various attributes and statuses.

**Clarification / decision (all approved):**
- Wiped and reseeded clean (10 brands × 6 device types × 5 models × 3 users = 900 approved masters + 900 pending).
- **Naming consistency everywhere:** `button_name` = canonical string key; `button_id` = integer SA `irCodeValue`.
- **Removed:** `operation_id` (also removed from API; download cursor is `after_button_id`), `legacy_code`, `ir_code_value`, `learned_button_id`, `button_status`, `device_count`, `devices_sample`, `queued_at`, `device_site_id`.
- **Kept:** `catalog_key`, `sk`, `review_status` (`PENDING`/`REJECTED` only — approval deletes row), `device_id`/`device_verified`/`device_thing_name`, timestamps/user fields.
- `queued_at` replaced by `last_submitted_at` as `status-index-v2` GSI sort key.
- `catalog_key` = master table partition key `<MFR>#<DEVICE_TYPE>#<MODEL>` and user-index sort key; `sk` = `BUTTON#<button_name>` mirror of master key.

**What was implemented:**
- Recreated the submissions table (`IrSubmissionsV2` logical ID) with `status-index-v2` GSI sort key `last_submitted_at`; dropped all removed attributes from records and removed `button_status`/`queued_at` processing.
- Wiped existing dev table data, migrated schema, and reseeded 900 approved masters + 900 pending records; verified attribute types and GSI.
- Updated `submissions.py`, `repository.py`, `stats.py`, `review` and `codes` handlers plus review UI, OpenAPI and Postman collection for the cleaned fields and `after_button_id` cursor.
- Updated tests for the new schema and resubmission/approval behaviour.

**Status:** Implemented, deployed, dev reseeded.

---

## 11. `digilux-ir-buttons` required? Where is `/buttons` served? Move mapping to `.env`, fixed forever

**Query:** Is the table required, which table serves `/buttons`, and can the mapping go to a Lambda `.env` since it is fixed forever?

**Clarification / decision:**
- `/buttons` was served from `digilux-ir-buttons` (scan, cached). Env vars cannot hold it (48 KB vs 4 KB cap).
- SA confirmed the 232-button mapping is final for the Honeywell build → **Option C adopted**:
  - Mapping is served from the **code-bundled `button_mapping.json`** in memory (`dictionary.py`) for `/buttons`, learn lookup and review.
  - Removed `digilux-ir-buttons` table, bootstrap Lambda/custom resource, control/alias rows, and IAM/env references.
  - Removed reviewer `new_button`, `add_device_type` and aliases. Learn rejects unmapped `button_id`/`button_name` (**422 DGIR003**); reviewer corrections may only choose one of the 232 mapped buttons applicable to the device type.

**What was implemented:**
- Rewrote `ir_shared/dictionary.py` to use static `button_dictionary`/`button_mapping.json` (no DDB reads, no cache, no aliases or new-button writes).
- Removed the `digilux-ir-buttons` table and bootstrap/seed custom resource from storage/lambda stacks; removed related env, IAM, config (`dictionaryCacheSeconds`, `dictionarybootstrap`) and `app.py` wiring; deleted the bootstrap and conflict-notifier Lambda source.
- Updated `validators.py`, `learn` handler, `review` handler, `submissions.py`, `stats.py`, `errors.py`, review UI, OpenAPI and Postman: learn accepts mapped buttons only (422 DGIR003), review corrections only to mapped buttons.
- Deleted the dev `digilux-ir-buttons` table and verified absence; `digilux-ir-buttons` no longer appears in deployed stack resources.
- Updated tests (`test_dictionary`, `test_handlers`, `test_review`, `test_stacks`, `test_middleware`, etc.); deleted `test_bootstrap.py`.

**Status:** Implemented, deployed, table deleted.

---

## 12. Audit only learn, security (unauthorized) and review; minimal audit table

**Query:** Audit only for learn, unauthorized security and review; remove other audit use cases.

**Clarification / decision:**
- **Kept:** `SECURITY` 401/403 unauthorized denials; `codes:learn` / `SUBMITTED`; `codes:review` / `APPROVED` and `REJECTED`.
- **Removed:** `codes:download` audit, 429 `RATE_LIMITED` audit, learn `ALREADY_APPROVED` and `REPLAY` audits, review `REFUSED` audit (refusals remain in logs and metrics only).
- Stats depends only on learn-submitted and review approved/rejected rows, so dashboards are unaffected. Legacy migration row cleared from dev; audit table is empty ready for new entries.

**What was implemented:**
- Changed `ir_shared/audit.py` scope/documentation and updated `middleware.py` (401/403 SECURITY only; rate-limit metrics retained), `learn/handler.py` (SUBMITTED only), `review/handler.py` (APPROVED/REJECTED only; refusal logs/metrics kept) and `codes/handler.py` (removed download audit and `audit` import).
- Cleared legacy audit entries in dev and verified the table is empty after redeploy.
- Updated tests (e.g., review no-REFUSED/no-download assertions, middleware audit expectations), OpenAPI/README/documentation and Postman accordingly.

**Status:** Implemented and deployed.

---

## 13. Clean `digilux-ir-codes` table and attributes

**Query:** Why `catalog_key`; remove `approved_submission_id`, `device_verified`, `created_by_device_id`; `button_id` string concern; `device_type`/`manufacturer` should be integers; what is `entry_type`; remove `legacy_code`/`operation_id`; clean table.

**Clarification / decision:**
- `catalog_key` is the DynamoDB partition key `<MFR>#<DEVICE_TYPE>#<MODEL>`; required for model queries, catalog markers, approval transactions and submissions' `user-index`.
- `button_id` is already integer (`N`); the string field is `button_name` (canonical key, required for `sk = BUTTON#<button_name>`). Zero rows had string `button_id`.
- `approved_submission_id`, `device_verified`, `created_by_device_id`, `device_thing_name` removed from master rows (device provenance stays on submissions; `approved_by`/`approved_at` retained).
- `manufacturer` stores integer `manufacturer_id`; `device_type` stores integer endpoint code 100–105 — consistently in master, catalog markers and submissions. `catalog_key`, `brand` and `model_number` remain strings. **API responses continue returning canonical names**, so there is no client contract change.
- `entry_type` removed from catalog markers (was only on markers; redundant because `sk` prefix identifies code rows).
- `legacy_code` and `operation_id` were already removed in Query 10; 0 rows contain them.
- Table wiped and reseeded (1,330 rows: 900 masters + 430 markers). Library repo excluded for the Honeywell build.

**What was implemented:**
- Migrated `repository.py`, `submissions.py`, `validators.py`, `stats.py` and `codes`/`review` handlers to store integer `manufacturer` and `device_type` (endpoint code 100–105) in masters, catalog markers and submissions while returning names in API responses.
- Removed `approved_submission_id`, `device_verified`, `created_by_device_id`, `device_thing_name` from master records and API/detail output; removed `entry_type` from catalog markers.
- Wiped and reseeded dev codes data (1,330 rows: 900 masters + 430 markers) and verified integer types; reviewed library repo out of Honeywell scope.
- Updated `validate_download`/API cursor/detail schemas, OpenAPI, Postman, review UI, docs and tests (`test_repository_integration`, `test_review`, `test_controller_auth`, etc.).

**Status:** Implemented, deployed, dev reseeded.

---

## 14. Revisit and optimize all Lambdas; remove unused Lambdas

**Query:** Revisit every Lambda for the changes; remove any not needed.

**Clarification / decision:**
- **Kept (all routed/needed):** `digilux-ir-catalog`, `digilux-ir-codes`, `digilux-ir-learn`, `digilux-ir-review`. Review-UI/CDK custom-resource Lambdas remain as CDK deployment machinery.
- **Removed:** dictionary bootstrap Lambda/custom resource/provider (plus retired stub source), legacy conflict notifier, earlier controller auth artifacts.
- **Optimized:** learn uses one resolved dictionary/manufacturer lookup instead of duplicate classify/registry calls; learn IAM updated for registry ID allocation; removed dead variables from codes handler after audit removal; simplified review refusal path; removed unused dictionary cache env/config and stale `conflictnotifier`/`dictionarybootstrap` config; static dictionary has no table/cache.
- Library Lambdas are out of scope for Honeywell (separate repo).

**What was implemented:**
- Removed unused Lambdas/custom resources/notifiers and their stack wiring; deployed the resulting Lambda stack.
- Learn: single validation/dictionary resolve path; passes `manufacturer_id` from validators to submission; added `UpdateItem` on manufacturers to learn role; removed dead audit writes.
- Codes/review: removed dead variables and post-audit cleanup code; simplified refusal path; updated review summary/detail name helpers.
- Config cleanup: removed `dictionaryCacheSeconds`, `lambdaSettings.conflictnotifier`, `lambdaSettings.dictionarybootstrap`; removed dictionary `forget_cache`; updated tools (`reset_dev_data`, `backup_dev_data`, `seed_test_data`) and IAM tests.
- End-to-end verification run after deployment: 774 unit/integration tests passed, Newman 65 requests/111 assertions/0 failures, smoke checks `/review` 200, `/docs` 200, unauthenticated API 401, library local tests 229 passed.

**Status:** Implemented and deployed.

---

## Verification

- IR-blaster unit/contract/integration: **774 passed, 0 failed** (16 suites).
- Live dev E2E (Newman): **65 requests / 111 assertions / 0 failed** — all API groups (catalog, learn, codes/download, review, learned-button corrections, errors/security).
- Smoke: `/review` 200, `/docs` 200, unauthenticated API 401.
- IR-blaster-Library local suite: **229 passed, 0 failed** (its deployed API is out of scope for Honeywell and remains on the old schema).
- Backups: `infra/.local/backups/ir-native-backups-20261226-093559.json` and `...-104829.json`.

## Open items for approval / follow-up

- Commit and push the working-tree changes (currently uncommitted on `feat/ir-infra-cdk`).
- Confirm Query 8 platform-side resources (common API resource/connections/topics) are outside `ir-blaster` or provide their names.
- Decide whether to retire the out-of-scope deployed `digilux-ir-library` stack in dev.
- Dev contains Postman test residue from the final E2E run; reset + seed before demos if pristine data is required.

---

**SA approval:** ______________________________  **Date:** ______________
