# Digilux IR Blaster

Serverless IR code repository and learn/review API for the Digilux platform.
The mobile app submits learned IR codes over HTTPS; reviewers approve them
into a master catalogue; every signed-in user downloads the approved codes
(plus their own pending learns). No public or pre-collected IR data is bundled
or loaded.

## How it works

```
Flutter app ──learn (opaque code)──▶ submissions table (PENDING)
                                           │
                            reviewer approves / rejects (web UI)
                                           │ approve
                                           ▼
                                    master codes table ──▶ GET /codes, POST /download
                                           │
                                      catalog markers ──▶ /manufacturers, /models, /device-types, /buttons
```

- The user id always comes from the Cognito access token (`sub`); the app
  sends `device_id` as a separate ownership claim.
- Submissions are keyed per user per model+button: the same user's new learn
  overwrites their row (`REJECTED` reopens to `PENDING`); another user gets a
  separate row.
- If the master already has a code for model+button, any later learn is
  ignored and returns `208 IR_CODE_ALREADY_APPROVED`.
- Approval writes the unique master row and deletes the submission row.
- Download returns GENERAL master codes plus the caller's CUSTOM master codes
  (`last_learned_by = sub`); if the caller has no custom master row for the
  model, the caller's own PENDING rows are appended to the GENERAL codes.

## Repository layout

| Path | What |
|---|---|
| `infra/` | Python AWS CDK project: stacks, Lambda handlers, tests, Postman collection, tools, OpenAPI spec |
| `infra/lambda/` | Handlers: `catalog`, `codes`, `learn`, `review`, shared `ir_shared` |
| `infra/stacks/` | CDK stacks: `storage`, `lambda`, `api`, `alarms`, `review_ui` |
| `infra/openapi/openapi.json` | OpenAPI 3.1 contract (embedded into the `/docs` Swagger UI at synth time) |
| `infra/tests/` | Contract, stack, handler and moto integration suites (`run_all.py`) |
| `infra/postman/` | Dev Postman collection (`digilux-ir-dev`) |
| `infra/tools/` | `oauth_login.py`, `seed_test_data.py`, `reset_dev_data.py`, `backup_dev_data.py` |
| `infra/deploy/` | Client deployment: `build_release.py`, `deploy.py`, `check_permissions.py`, `permissions.json`, runbook, example config |
| `IR_Blaster_Documentation.md` | Technical reference: requirements, implementation, data model, API, tests, operations |

## API

Base URL (dev), on the platform custom domain:
`https://iot.digilux.co.in/smarthome`
(append `/api/v1/ir/...`; the dedicated IR API also remains at
`https://mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com/dev`, which is the
only host for `/review` and `/docs`).

| Area | Routes |
|---|---|
| App catalog | `GET /api/v1/ir/manufacturers`, `/device-types`, `/models`, `/buttons` |
| Codes | `GET /api/v1/ir/codes`, `POST /api/v1/ir/codes/learn`, `POST /api/v1/ir/codes/download` |
| Review (reviewer group `admin`) | `GET /api/v1/ir/submissions`, `GET /api/v1/ir/submissions/{id}`, `POST .../approve`, `POST .../reject`, `POST /api/v1/ir/submissions/bulk`, `GET /api/v1/ir/stats` (dashboard overview + pending drill-down; dedicated IR API only) |
| Static | `GET /review` (review web page), `GET /docs` (Swagger UI with PKCE sign-in) |

All API responses use one envelope: `{success, code, message, data}` (plus
`details` on errors). The full contract is `infra/openapi/openapi.json` and
the live Swagger UI at `/docs`.

## Authentication

- **App / reviewer:** Cognito **access token** from pool `ap-south-1_h1o8s7257`
  with platform scopes `smarthome_server/read` (GETs) and
  `smarthome_server/write` (learn, download, review writes). ID tokens are
  rejected.
- **Reviewer:** must be in the existing Cognito group `admin` (config
  `reviewerGroup`); read-only viewers are listed by sub in `reviewViewers`.
- **All routes are Cognito-only** (no controller/IoT credentials).

## Tests

```bash
cd infra
./.venv/bin/python tests/run_all.py
```

All 17 suites run in separate processes (830 checks, covering the final
232-button mapping): validation, handlers, middleware, idempotency, moto
integration for DynamoDB transactions and review, submitter-label resolution,
CDK/IAM guarantees, platform-API route mirror, OpenAPI drift, deployment
permission manifest, bundle/deployer tests, failure paths and the app-only
client profile (review/docs/alarms/metrics disabled).

Dev end-to-end (Postman collection against the deployed dev API):

```bash
cd infra
./.venv/bin/python tools/oauth_login.py app        # sign in as an app user, not admin
./.venv/bin/python tools/oauth_login.py reviewer   # sign in as a user in group admin
npx -y newman run postman/digilux-ir-dev.postman_collection.json \
  -e .local/postman/digilux-ir-dev-ready.postman_environment.json \
  --env-var baseUrl=https://iot.digilux.co.in/smarthome
```

Expected: 58 base requests (68 with the seeded 900 pending rows due to
review-list pagination) / 118 assertions / 0 failures. The collection learns
with the final integer contract (`manufacturer` id, `device_type` endpoint
code, integer `button_id` from `button_mapping.json`). Pass
`--env-var manufacturer=Samsung` if the imported environment still has the old
placeholder manufacturer.

Test catalog data (10 manufacturers x 6 device types x 5 models, 3 users):

```bash
./.venv/bin/python tools/seed_test_data.py          # plan only
./.venv/bin/python tools/seed_test_data.py --yes    # idempotent write
```

## Deploying (dev)

Deployment is manual and never automatic. Review the diff, get approval, then
deploy:

```bash
cd infra
PATH="$PWD/.venv/bin:$PATH" npx aws-cdk@2 diff -c env=dev --app "./.venv/bin/python app.py"
PATH="$PWD/.venv/bin:$PATH" npx aws-cdk@2 deploy --all -c env=dev --app "./.venv/bin/python app.py"
```

Before deploying to a new (client) account, run the read-only permission
doctor for the engineer's identity:

```bash
cd infra
./.venv/bin/python deploy/check_permissions.py --config config/dev.json --output-dir .local/permission-report
```

It writes `permission-report.html` and `deployer-policy.json` (missing
permissions as a least-privilege policy, or the full manifest policy when
`iam:SimulatePrincipalPolicy` is not permitted). It never writes to AWS.

### Client deployment bundle (zero-touch)

```bash
# on the Digilux side, per client config:
cd infra
./.venv/bin/python deploy/build_release.py --config client.json --out dist/ir-blast-bundle
```

The bundle contains rewritten CloudFormation templates (no CDK bootstrap),
packaged assets, the permission manifest and deploy script. On the client call
the engineer runs only:

```bash
python deploy.py --dry-run --output-dir ir-deploy-report   # permission gate + plan
python deploy.py --apply --output-dir ir-deploy-report     # deploy + post-checks
```

See `infra/deploy/RUNBOOK.md` (also copied into the bundle as `README.md`).

**Feature profiles.** A `features` block in the config switches `review`,
`docs`, `alarms` and `metrics` per deployment (omitted = enabled, so
`config/dev.json` keeps the full Digilux profile with 5 stacks). The
app-only client profile (Honeywell) sets all four to `false`: 3 stacks
(`storage`, `lambda`, `api`), catalog/codes/learn Lambdas and routes only, no
review workflow/page, no `/docs`, no alarms/SNS, no custom metrics/tracing.
See `infra/deploy/client_config.honeywell.example.json` and
`deploy/client_config.example.json`.

Configuration lives in `infra/config/dev.json`. The final button mapping is
`infra/lambda/ir_shared/button_mapping.json` (232 entries across AC, TV,
Amplifier, Projector, Fan and DTH). `tools/reset_dev_data.py` (dry-run by
default, `--yes` deletes) wipes every IR-Blaster table — buttons,
manufacturers, codes, submissions, audit, idempotency and rate-limit — so a deploy can reimport the mapping; it never touches platform
tables.

## Documentation

- **[`IR_Blaster_Documentation.md`](IR_Blaster_Documentation.md)** — the
  technical reference (requirements, architecture, data model, flows, API,
  configuration, tests, operations, decisions and open items).
- `infra/openapi/openapi.json` — API contract; live Swagger UI at `/docs`.
- `infra/review_ui/` — the reviewer web page.
