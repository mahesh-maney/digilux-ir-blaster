# IR Blaster — Infrastructure (AWS CDK)

Infrastructure for the Digilux IR code repository and controller-learn API, per
`../IR_Blaster_Architecture.md` and `../IR_API_Development_Spec.md`.

**Region:** `ap-south-1` · **Account:** `986906626244` (digilux dev/POC)

> **No auto-deploy.** This project is always deployed manually, after review.
> `cdk synth` and `cdk diff` are safe local/read-only operations.

## Stacks

| Stack | Contents |
|---|---|
| `digilux-ir-storage` | 3 DynamoDB tables: `-buttons`, `-codes`, `-conflicts` (stream on) |
| `digilux-ir-lambda` | 6 Lambdas, roles, log groups, SNS `-alerts` topic, stream consumer |
| `digilux-ir-api` | REST API `/api/v1/ir/...`, Cognito authorizer, dev stage |
| `digilux-ir-alarms` | API 5xx and per-Lambda error alarms |

## API surface

All routes are `COGNITO_USER_POOLS` authenticated against the platform pool
`ap-south-1_h1o8s7257` — the same pool `ds6nxf8ac5` uses.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/ir/manufacturers` | List manufacturers |
| GET | `/api/v1/ir/device-types?manufacturer=` | Device types for a manufacturer |
| GET | `/api/v1/ir/models?manufacturer=&device_type=` | Models |
| GET | `/api/v1/ir/buttons?device_type=` | Button dictionary for a category |
| POST | `/api/v1/ir/codes/download` | Download all codes for a model |
| GET | `/api/v1/ir/codes?manufacturer=&device_type=&model_number=[&button_id=]` | Retrieve codes / one code |
| POST | `/api/v1/ir/codes/learn` | Learn one code (`Idempotency-Key` required) |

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
2. **No JWE response encryption.** Transport is TLS only. Per-controller key
   provisioning, rotation and nonce discipline belong on the firmware side and
   are unvalidated — flagged in the docs as pending firmware agreement.
3. **No SQS** in the alert path. The platform's SQS consumers have a history of
   being left disabled; the conflict notifier consumes the DynamoDB stream
   directly.
4. **No capacity model / load benchmark.** The 463 writes/s peak in the docs is
   an assumption; alarms use error rates, not throughput.

## Commands

```bash
python3.12 -m venv .venv
./.venv/bin/pip install -r requirements.txt

npx aws-cdk@2 synth --app "./.venv/bin/python app.py" -c env=dev     # local only
npx aws-cdk@2 diff  --app "./.venv/bin/python app.py" -c env=dev     # read-only

# DEPLOY — only after explicit approval
npx aws-cdk@2 deploy --all --app "./.venv/bin/python app.py" -c env=dev
```

## Out of scope for this build

- Seed importer for `../data/processed/master.csv` (the 341,468-code library).
  The repository starts empty and is populated by controllers via `/codes/learn`.
- Admin correction / verification workflow for `OPEN` conflict records.
- AC state-based (non-button) command representation.
- WAF association on the new API (account-level, apply after review).
