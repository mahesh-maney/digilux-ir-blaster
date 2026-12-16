# Postman collections

Two collections. `tools/build_postman.py` is **out of date** (it predates folders 5–7 and the access-token login); until it is ported, edit the JSON directly and do not re-run the generator.

| Collection | Target | Who it acts as |
|---|---|---|
| `digilux-ir-dev` | the **deployed** API in the dev account | app user and reviewer (Cognito **access tokens**), controller (AWS signature) |
| `digilux-ir-local` | `tools/local_api.py` on your machine | the same three callers, simulated by headers |

The three callers:

- **App user**: the mobile app acting for a person. Cognito-authenticated, **read only**.
- **Reviewer**: a signed-in user in the Cognito group `admin`. Lists learned codes
  and approves or rejects them; only approved codes reach download and the catalog.
- **Controller**: the device. It trades its X.509 certificate for short-lived AWS
  credentials at the AWS IoT credentials provider (role alias `digilux-ir-controller`)
  and signs `POST /codes/learn` and `POST /codes/download` with them.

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
- **Controller requests:** fetch AWS credentials for the controller certificate,
  and fetch new ones before they expire.

Every default (URL, client id, role alias and so on) is built into the collection, so
it works without choosing an environment.

### Quickest path: everything filled in for you
```bash
cd infra
./.venv/bin/python tools/dev_test_controller.py create --yes   # once: test controller in dev
./.venv/bin/python tools/dev_test_controller.py postman-env    # writes the environment
./.venv/bin/python tools/oauth_login.py app                    # once per role
./.venv/bin/python tools/oauth_login.py reviewer
```
Then in Postman:
1. Import `postman/digilux-ir-dev.postman_collection.json` and
   `.local/postman/digilux-ir-dev-ready.postman_environment.json`.
2. Select the **Digilux IR dev (ready)** environment.
3. Run the collection, or click any request.

The environment holds both Cognito refresh tokens and the test controller's AWS
credentials (valid for 1 hour), plus the app login details. After the controller
credentials expire, either re-run `postman-env` and re-import, or add the
controller certificate in Postman so the collection fetches them itself.

### Without the helper
- **App and reviewer requests:** the same `tools/oauth_login.py` commands; the tokens
  live in the environment the tool updates.
- **Controller requests:** in Postman **Settings → Certificates**, add the controller's
  `device.crt` / `device.key` for host
  `c27s7gu7mesr0.credentials.iot.ap-south-1.amazonaws.com`. Then set `controllerId` to
  its thing name. The collection fetches credentials itself.

| Folder | Requests | Notes |
|---|---:|---|
| 1. Controller: learn | 7 | submit → 202, replay, a different code for the same button → 202 (own submission), key reuse 409, unknown device type 400, opaque code 422, missing key 400 |
| 2. Reviewer: approve or reject | 7 | list pending, detail, approve, approve over a different master → 409 `MASTER_CODE_EXISTS`, reject without reason → 400, reject, unknown → 404 |
| 3. Controller: download | 3 | model, cursor, unknown model 404 |
| 4. App: catalog | 10 | manufacturers, manufacturers for a device type, device types (by manufacturer), all device types (no filter), all device types pages 1+2, models, buttons, next page, GET codes |
| 5. Security and errors | 8 | no token → 401, app token on learn/download → 403, non-reviewer on `/submissions` → 403 `REVIEWER_NOT_AUTHORIZED`, 4 validation errors |
| 6. Namespaces | 12 | learn tagged `acme` → ACME, untagged → GENERAL; detail shows the tag; approve keeps it, approve with `"namespace": "beta"` re-tags; GET codes and download return ACME / BETA / GENERAL; older codes read GENERAL; invalid tag → 400; same key + other tag → 409. Needs controller and reviewer set up. Each run learns into a new test model `IR-NS-<time>` under `DigiluxTest` / `TV` |
| 7. Learned buttons | 9 | learn `"pwr btn"` → 202 `NEW_BUTTON` (no `operation_id`); approve without a decision → 409 `BUTTON_DECISION_REQUIRED`; approve with `"button_id": "TV_POWER"` → saved under it; learn `"PWR-BTN"` again → `KNOWN` via the alias; unknown `button_id` → 422; reject (clean-up); learn and approve `ZZ_POSTMAN_TEST` as a `new_button` → `operation_id` ≥ 10000; GET codes shows both. The first run in dev permanently adds the button `ZZ_POSTMAN_TEST` and the alias `PWR_BTN` → `TV_POWER`; later runs take the `KNOWN` path. New test model `IR-BTN-<time>` per run |

Learn no longer writes the master table: a learned code reaches download only after
folder 2 approves it. Folder 2 can be re-run: an approval made by an earlier run
answers 409 `SUBMISSION_ALREADY_REVIEWED`, which the test accepts.

Dev requests use a clearly-test model (`DigiluxTest` / `TV` / `IR-POSTMAN-1`), so runs
never touch real catalog entries. Change `manufacturer` / `modelNumber` to read real
data.

**What a controller needs** (the test controller has all of it):
- **Registration:** a registered thing of type `digilux-network-controller` or
  `digilux-honeywell-network-controller`, with an ACTIVE certificate and an ACTIVE
  subscription.
- **IoT policy:** allows `iot:AssumeRoleWithCertificate` on `rolealias/digilux-ir-controller`.
- No encryption key: responses are plain JSON over HTTPS.

Remove the test controller with `tools/dev_test_controller.py delete --yes`. Codes it
learned stay in the repository.

## Local: `digilux-ir-local`

```bash
cd infra
./.venv/bin/python tools/local_api.py --verify --rate-limit
```

| Folder | Requests | Notes |
|---|---:|---|
| 1. Controller: learn | 7 | as in dev |
| 2. Reviewer: approve or reject | 7 | as in dev; `X-Local-Groups: admin` stands for the group claim |
| 3. Controller: download | 3 | as in dev |
| 4. App: catalog | 7 | as in dev, now with data |
| 5. Security | 6 | another IAM role → 401, non-certificate signer → 401, unsigned → 403, app user on learn / download → 403, non-reviewer on `/submissions` → 403 |
| 6. Errors and limits | 4 | validation errors |

**Run in order.** Learn submits codes, the reviewer approves them, then the reads see them.

`X-Local-Certificate: {{controllerId}}` stands in for the signature. The harness passes
the identity API Gateway would pass after verifying it, and the real Lambda proves the
certificate belongs to a controller.

## Expected results

- **Local under newman:** 34 requests, 64 assertions, 0 failures.
- **Dev under newman:** 56 requests, 108 assertions, 0 failures (access tokens since 2026-12-15; add `--ssl-client-cert` / `--ssl-client-key` for the controller folders).

## Regenerating

Do not run `tools/build_postman.py` yet: it is stale and would drop folders 5–7 and
the access-token login. Port those changes into the generator first.
