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
| `review` | review Lambda, `/api/v1/ir/submissions*`, `/stats`, `/review` page | no review workflow, no review page |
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

## Before the call (Digilux + client)

1. Client config values collected (non-secret):
   - account, region, prefix, Cognito user pool id, resource server scopes
     (`smarthome_server/read|write`), platform device table names
     (`deviceDataTable`, `deviceInventoryTable` — used by the best-effort
     device-ownership check on learn), pagination secret name;
   - `platformApi` block (domainName, basePath, restApiId, rootResourceId,
     v1ResourceId, stageName) to mirror `/api/v1/ir/*` onto the client's
     existing platform REST API/custom domain; omit for the dedicated IR API
     URL only;
   - `features` block (all `false` for the app-only profile);
   - full profile only: Cognito hosted domain, existing app client id
     (`reviewUiCognitoClientId`, public PKCE client), reviewer group, reviewer
     logo/alt (`reviewUiLogoFile`, `reviewUiLogoAlt`), optional alert emails.
     The Digilux side builds the bundle with:
   `python deploy/build_release.py --config client.json --out ir-blast-bundle`
   (see `client_config.honeywell.example.json` / `client_config.example.json`).
2. Client IAM admin:
   - lets the engineer sign in to the target account (profile/SSO/role);
   - if the engineer lacks permissions, runs the engineer's
     `permission-report.html` check first and grants the generated
     `deployer-policy.json` (or prepares a scoped deployment role).
3. Platform checks: Cognito pool exists; resource server has both scopes;
   device tables exist (otherwise `device_verified` is simply false for
   learns); full profile only: app client exists.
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
5. add `/review` and `/docs/oauth2-redirect.html` callback URLs to the
   existing app client (only when review or docs is enabled; skipped otherwise)
6. wait for the `user-index` GSI on `{prefix}-submissions` to become ACTIVE
7. smoke checks: unauthenticated API → 401; `/review` → 200 HTML and
   `/docs` → 200 HTML only when those features are enabled
8. write `ir-deploy-report/deploy-report.json`

If `alarms` is enabled and `alertEmails` is non-empty, SNS sends a
confirmation email that a human must click; leave `alertEmails` empty to
avoid that manual step.

## Outputs / next

- API base: `.../<stage>/` (from the `ApiBaseUrl` output)
- Platform-mirrored API: `https://<domainName>/<basePath>/api/v1/ir` when
  `platformApi` is set (`PlatformApiBaseUrl` output)
- Review page (review feature): `.../review`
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
