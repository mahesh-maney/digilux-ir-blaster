# Test suites

| Suite | Checks | Focus |
|---|---:|---|
| `test_middleware.py` | 51 | Request pipeline: auth, validation, errors, redaction, rate-limit gating |
| `test_dictionary.py` | 16 | Button definitions, applicability, migration rules |
| `test_conflict_notifier.py` | 16 | Alert selection, cap, digest, delivery audit |
| `test_repository_integration.py` | 17 | DynamoDB semantics (moto): INSERT/UPDATE/CONFLICT, markers, reconcile |
| `test_acceptance.py` | 31 | The six verification items: identity/key binding, rotation, RAW tolerance, validation, token bucket, storm recovery |
| `test_registry.py` | 13 | Genuine-controller verification across IoT + subscription states |
| `test_idempotency.py` | 21 | Durable idempotency state machine incl. FAILED recovery and lease reclaim |
| `test_handlers.py` | 63 | Catalog/codes/learn branches, dictionary reads, pagination edges |
| `test_shared_branches.py` | 49 | Logging levels/redaction, response sizing, validation edges |
| `test_failure_paths.py` | 35 | Dependency outages: Secrets, IoT, DynamoDB, transaction errors |
| `test_notifier_failures.py` | 17 | SNS retry classes, dedup store outage, lease reclaim, digest failure |
| `test_device.py` | 46 | Controller MQTT entry: certificate-to-thing binding (spoofed/IAM/unknown senders dropped, no reply), registry refusals, learn insert/replay/conflict, forged payload identity ignored, chunked download plain **and encrypted** (each chunk decrypted), 413 guard |
| `test_bootstrap.py` | 32 | Dictionary custom resource: provider response contract (return/raise, never `ResponseURL`), downgrade/rebind refusal, deactivation, delete |

**Total: 407 checks across 13 suites.** Line coverage **93%** (`coverage run` across all suites).

Everything runs against **moto** for DynamoDB/SNS/IoT (including the IoT data plane for MQTT replies).

`tests/_callers.py` routes a test event to the entry point production would use: events marked as a controller run through the middleware with a certificate-verified controller identity (as `device/handler.py` does); all others go through the REST handler as a signed-in user. Stub-based tests are
deliberately avoided where a real service rejects invalid parameters — that is
how the standard-topic FIFO failure and the key-material leak were found.

```bash
./.venv/bin/python -m coverage run --append tests/test_<name>.py
./.venv/bin/python -m coverage report
```

Not covered by design: code paths that only exist under a live AWS container
environment. The bootstrap handler no longer talks to CloudFormation directly —
the CDK provider framework does — so its full contract is testable locally.
