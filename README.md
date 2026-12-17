# Digilux IR Blaster

Serverless IR code repository for the Digilux platform. Controllers learn IR
codes over HTTPS; reviewers approve them; approved codes are served to
controllers and the mobile app.

There is no bundled or pre-collected IR data: every code in the master was
learned by a controller and approved by a reviewer.

## What is here

| Path | What |
|---|---|
| `infra/` | Python AWS CDK app (storage, Lambdas, REST API, alarms, review UI), handlers, tests, Postman and tools |
| `IR_Blaster_Architecture.md` | Deployed architecture: API, authentication, data model, error codes |
| `IR_API_Development_Spec.md` | API specification |
| `docs/` | Controller HTTPS guide, IoT policy draft, storage decision, DynamoDB schema |

Start with `infra/README.md` for how the service is built and operated.

## Tests

```bash
cd infra
./.venv/bin/python tests/run_all.py
```

## Deploying

Deployment is manual and never automatic. Review the diff, get approval, then
deploy:

```bash
cd infra
npx -y aws-cdk@2 diff -c env=dev --app ".venv/bin/python app.py"
```
