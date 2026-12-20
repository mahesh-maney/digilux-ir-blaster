# IR Blaster — client deployment runbook

This folder is a self-contained release bundle. The engineer running it needs
only Python 3 + `boto3` and credentials for the target account (a profile, SSO
session or an assumed deployment role). No Node, no AWS CDK and no CDK
bootstrap stack are needed.

## Before the call (Digilux + client)

1. Client config values collected (non-secret): account, region, prefix,
   Cognito user pool id, Cognito domain, existing app client id, resource
   server scopes (`smarthome_server/read|write`), platform device table
   names, pagination secret name, optional alert emails.
   The Digilux side builds the bundle with:
   `python deploy/build_release.py --config client.json --out ir-blast-bundle`.
2. Client IAM admin:
   - lets the engineer sign in to the target account (profile/SSO/role);
   - if the engineer lacks permissions, runs the engineer's
     `permission-report.html` check first and grants the generated
     `deployer-policy.json` (or prepares a scoped deployment role).
3. Platform checks: Cognito pool + app client exist; resource server has
   both scopes; device tables exist (otherwise `device_verified` is simply
   false for learns).

## On the call

```bash
# read-only: permission matrix, prerequisite checks, deploy plan
python deploy.py --dry-run --output-dir ir-deploy-report

# writes AWS resources (creates/updates five stacks, assets bucket, secret,
# app-client callback URLs, then smoke checks)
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
4. create/update the five CloudFormation stacks in order:
   `{prefix}-storage`, `-lambda`, `-review-ui`, `-api`, `-alarms`
   (change sets; failed stack stops the run with recent stack events)
5. add `/review` and `/docs/oauth2-redirect.html` callback URLs to the
   existing app client
6. wait for the `user-index` GSI on `{prefix}-submissions` to become ACTIVE
7. smoke checks: unauthenticated API → 401, `/review` → 200 HTML,
   `/docs` → 200 HTML
8. write `ir-deploy-report/deploy-report.json`

If `alertEmails` is non-empty, SNS sends a confirmation email that a human
must click; leave it empty to avoid that manual step.

## Outputs / next

- Review page: `https://<api-id>.execute-api.<region>.amazonaws.com/<stage>/review`
- Swagger UI: `.../docs`
- API base: `.../<stage>/`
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
