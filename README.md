# Digilux IR Blaster

Serverless IR code repository for the Digilux platform. The mobile app submits
learned IR codes over HTTPS; reviewers approve them; approved codes are served
to the app. There is no bundled or pre-collected IR data.

## Documentation

Everything — architecture, authentication, API reference, data model, review
page, configuration, deployment, tests, Postman and history — is in one file:

**[`IR_Blaster_Documentation.md`](IR_Blaster_Documentation.md)**

API contract: `infra/openapi/openapi.json`; Swagger UI at `/docs` on the API
(e.g. `…/dev/docs`).

## Layout

| Path | What |
|---|---|
| `infra/` | Python AWS CDK app (storage, Lambdas, REST API, alarms, review UI), handlers, tests, Postman and tools |
| `IR_Blaster_Documentation.md` | The complete reference |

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
