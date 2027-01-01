# IR Blaster — client deployment runbook

This folder is a self-contained release bundle. The engineer running it needs
only Python 3 + `boto3` and credentials for the target account (a profile, SSO
session or an assumed deployment role). No Node, no AWS CDK and no CDK
bootstrap stack are needed.

## Feature profiles

A single feature-switch block in the client config selects what the bundle
deploys (omitted switches default to `true`):

| Feature | What it adds | Off means |
|---|---|---|
| `review` | review Lambda, `/api/v1/ir/submissions*`, `/stats`, review page (private bucket `/review`, or public S3 page with `reviewUiPublic`) | no review workflow, no review page |
| `docs` | Swagger UI `/docs` and `/docs/oauth2-redirect.html` | no API docs page |
| `alarms` | alarms stack, SNS alerts topic + email subscriptions | no alarms/SNS |
| `metrics` | custom CloudWatch metrics (EMF) + X-Ray tracing + API stage metrics | no custom metrics/tracing |

**App-only (Honeywell) profile** — `features` all `false`:
- stacks: `{prefix}-storage`, `{prefix}-lambda`, `{prefix}-api` (3)
- API: `/manufacturers`, `/device-types`, `/models`, `/buttons`,
  `/codes`, `/codes/learn`, `/codes/download` (dedicated IR API, plus the
  same routes mirrored onto the platform API when `platformApi` is set)
- Lambdas: catalog, codes, learn (no review Lambda)
- tables: manufacturers, codes, submissions, audit, idempotency, ratelimit
- no review page, no Swagger `/docs`, no alarms/SNS, no custom metrics
- no Cognito app-client callback changes (`reviewUiCognitoClientId` and
  `cognitoDomain` are not required)

The full profile (all four `true`, the default when `features` is omitted)
adds the review-ui and alarms stacks (5 stacks total), the review Lambda/RBAC,
`/review` + `/docs`, callback URLs, alarms/SNS and metrics.

**Public review page (`reviewUiPublic`)** — review enabled, page hosted in an
existing public S3 bucket instead of the private review-ui bucket:
- the review Lambda, `/submissions*`, `/stats` routes and the page still deploy;
- no `{prefix}-review-ui` stack is created unless `docs` is also enabled;
- the release bundle carries the rendered review page (`review/index.html`);
  `deploy.py --apply` uploads it (single object) under
  `{reviewUiPublic.prefix}/index.html` in `reviewUiPublic.bucket` and adds the
  page URL to the app client callback URLs;
- the page calls the dedicated IR API URL (`ApiBaseUrl` + `api/v1/ir`); the
  API allows that S3 origin (CORS on Lambda responses, OPTIONS preflight and
  authorizer 4xx/5xx gateway responses);
- the bucket's policy and attributes are never modified and no other objects
  are touched.

**Split reviewer pool (`cognitoAdminPoolId`)** — optional, when reviewers live
in a Cognito pool separate from app users:
- `cognitoUserPoolId` stays the **app pool** (app tokens, app routes, submitter
  labels); `cognitoAdminPoolId` is the **reviewer/admin pool**;
  `reviewUiCognitoClientId` and `cognitoDomain` belong to the admin pool.
- The admin pool needs the `smarthome_server` resource server (`read`/`write`
  scopes), a public PKCE app client (auth-code flow, scopes `openid email
  smarthome_server/read smarthome_server/write`, callback = review page URL),
  its hosted domain, and a reviewer group (`reviewerGroup`).
- The dedicated IR API gets a second Cognito authorizer for the admin pool:
  `/submissions*` and `/stats` accept admin-pool tokens; app routes accept
  only app-pool tokens. Admin-only catalog reads are exposed at
  `/api/v1/ir/admin/manufacturers` and `/api/v1/ir/admin/buttons` for the
  review page (the shared `/manufacturers` and `/buttons` remain app-pool).
- Review routes are not mirrored onto the platform API in split mode.
- `reviewViewers` are admin-pool subs; labels resolve submitter subs in the
  app pool and reviewer subs in the admin pool.

## Before the call (vendor + client)

1. Client config values collected (non-secret):
   - account, region, prefix, Cognito user pool id, resource server scopes
     (`smarthome_server/read|write`), platform device table names
     (`deviceDataTable`, `deviceInventoryTable` — used by the best-effort
     device-ownership check on learn), pagination secret name;
   - optional `cognitoAdminPoolId` for split reviewer pools (see above);
   - `platformApi` block (domainName, restApiId, rootResourceId,
     v1ResourceId, stageName; `basePath` is optional and only honoured on
     the vendor's own platform domain — client domains expose the platform
     API at the root) to mirror `/api/v1/ir/*` onto the client's existing platform
     REST API/custom domain; omit for the dedicated IR API URL only;
   - `features` block;
   - review/docs enabled: Cognito hosted domain, existing app client id
     (`reviewUiCognitoClientId`, public PKCE client — in the admin pool when
     `cognitoAdminPoolId` is set), reviewer group, optional
     logo/alt/brand (`reviewUiLogoFile`, `reviewUiLogoAlt`, `reviewUiBrand`),
     optional alert emails;
   - `reviewUiPublic` block (`bucket`, `region`, optional `prefix` default
     `ir-review`) when the review page is hosted in an existing public S3
     bucket — `features.review` must be `true`.
     The release side builds the bundle with:
   `python deploy/build_release.py --config client.json --out ir-blast-bundle`
   (see `client_config.honeywell.example.json` / `client_config.example.json`).
2. Client IAM admin:
   - lets the engineer sign in to the target account (profile/SSO/role);
   - if the engineer lacks permissions, runs the engineer's
     `permission-report.html` check first and grants the generated
     `deployer-policy.json` (or prepares a scoped deployment role).
3. Platform checks: Cognito pool exists; resource server has both scopes;
   device tables exist (otherwise `device_verified` is simply false for
   learns); review/docs enabled: app client exists (in the admin pool when
   `cognitoAdminPoolId` is set, which also needs its own pool + scopes) and
   the public review bucket (`reviewUiPublic.bucket`) is reachable and its
   prefix writable.
4. Master codes: the Honeywell build ships with its contracted master codes;
   seeding them into the codes table is handled separately (mechanism to be
   agreed).

## On the call

```bash
# read-only: permission matrix, prerequisite checks, deploy plan
python deploy.py --dry-run --output-dir ir-deploy-report

# writes AWS resources (creates/updates the enabled stacks, assets bucket,
# secret, callback URLs when review/docs are enabled, then smoke checks)
python deploy.py --apply --output-dir ir-deploy-report
```

`--dry-run` writes `ir-deploy-report/permission-report.html` and
`deployer-policy.json` in the same folder and prints the plan. If the verdict
is not `READY`, nothing is written by `--apply`: the engineer records the
missing permissions, the client admin applies the generated policy (reviewed
first), and the check is rerun.

`--apply` does, in order:

1. ensure the private assets bucket `{prefix}-assets-{account}-{region}`
2. upload packaged assets
3. create the pagination signing secret if missing (random 32-byte key)
4. create/update the enabled CloudFormation stacks in order:
   `{prefix}-storage`, `-lambda`, [`-review-ui`], `-api`, [`-alarms`]
   (change sets; failed stack stops the run with recent stack events)
5. when `reviewUiPublic` is set: upload the review page object (with its API
   base filled in from `ApiBaseUrl`) to `s3://{bucket}/{prefix}/index.html`
   in the existing public bucket (only that object is written)
6. add the review page URL and `/docs/oauth2-redirect.html` callback URLs to
   the existing app client (only when review or docs is enabled; skipped
   otherwise)
7. wait for the `user-index` GSI on `{prefix}-submissions` to become ACTIVE
8. smoke checks: unauthenticated API → 401; review page → 200 HTML and
   `/docs` → 200 HTML only when those features are enabled
9. write `ir-deploy-report/deploy-report.json`

If `alarms` is enabled and `alertEmails` is non-empty, SNS sends a
confirmation email that a human must click; leave `alertEmails` empty to
avoid that manual step.

## Outputs / next

- API base: `.../<stage>/` (from the `ApiBaseUrl` output)
- Platform-mirrored API: `https://<domainName>/api/v1/ir` (plus `/<basePath>`
  only on the vendor's own platform domain) when `platformApi` is set
  (`PlatformApiBaseUrl` output)
- Review page (review feature): `.../review`, or the public S3 URL
  `https://<bucket>.s3.<region>.amazonaws.com/<prefix>/index.html` with
  `reviewUiPublic`
- Swagger UI (docs feature): `.../docs`
- Re-run `--apply` with a newer bundle to upgrade; re-running unchanged is a
  no-op per stack (CloudFormation reports no updates).
- Teardown is not automatic: stacks keep dynamo tables on delete; removing
  resources requires a deliberate CloudFormation delete.

## Troubleshooting

- **Permission verdict not READY** — send `permission-report.html` to the
  client admin; the generated policy contains only the missing actions,
  scoped to the prefix.
- **Permission check says "Cannot verify"** — the identity lacks
  `iam:SimulatePrincipalPolicy` (read-only); the generated policy then holds
  the full manifest for admin review.
- **Stack failed** — `deploy-report.json` and the console include the stack
  status and recent CloudFormation events; fix the cause and rerun `--apply`
  (changed/unchanged stacks are handled idempotently).
- **Callback update failed** — the error prints the exact
  `aws cognito-idp update-user-pool-client ...` command for the client admin.
