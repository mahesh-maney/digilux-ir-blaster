# Test suites

| Suite | Checks | Focus |
|---|---:|---|
| `test_middleware.py` | 51 | Request pipeline: auth, validation, errors, redaction, rate-limit gating |
| `test_dictionary.py` | 16 | Button definitions, applicability, migration rules |
| `test_conflict_notifier.py` | 16 | Alert selection, cap, digest, delivery audit |
| `test_repository_integration.py` | 23 | DynamoDB semantics (moto): INSERT/UPDATE/CONFLICT, markers, reconcile, manufacturers by device type |
| `test_acceptance.py` | 31 | The six verification items: identity/key binding, rotation, RAW tolerance, validation, token bucket, storm recovery |
| `test_registry.py` | 13 | Genuine-controller verification across IoT + subscription states |
| `test_idempotency.py` | 21 | Durable idempotency state machine incl. FAILED recovery and lease reclaim |
| `test_handlers.py` | 69 | Catalog/codes/learn branches (incl. the manufacturers `device_type` filter), dictionary reads, pagination edges |
| `test_shared_branches.py` | 54 | Logging levels/redaction, response sizing, validation edges, DECODED bit widths (RC5 13-bit, Sony 15-bit, zero padding) |
| `test_failure_paths.py` | 35 | Dependency outages: Secrets, IoT, DynamoDB, transaction errors |
| `test_notifier_failures.py` | 17 | SNS retry classes, dedup store outage, lease reclaim, digest failure |
| `test_controller_auth.py` | 47 | Controller HTTPS routes end to end (moto IoT): only the IR role / this account / a certificate session attached to a thing is a controller (other role, account, IAM user, non-certificate, unknown or orphan certificate → 401), `X-Controller-Id` disambiguation, app token can't learn or bulk-download, learn insert/replay/conflict/attribution, forged body identity ignored, registry refusals, download plain **and encrypted** (decrypted), cursor, no-key controller gets no plaintext |
| `test_bootstrap.py` | 32 | Dictionary custom resource: provider response contract (return/raise, never `ResponseURL`), downgrade/rebind refusal, deactivation, delete |

**Total: 425 checks across 13 suites.** Line coverage **93%** (`coverage run` across all suites).

Everything runs against **moto** for DynamoDB/SNS/IoT/Secrets Manager.

`tests/_callers.py` routes a test event to the entry point production would use: events marked as a controller run through the middleware with a certificate-verified controller identity (production derives it from the AWS signature, covered in `test_controller_auth.py`); all others go through the handler as a signed-in user. Stub-based tests are
deliberately avoided where a real service rejects invalid parameters — that is
how the standard-topic FIFO failure and the key-material leak were found.

```bash
./.venv/bin/python -m coverage run --append tests/test_<name>.py
./.venv/bin/python -m coverage report
```

Not covered by design: code paths that only exist under a live AWS container
environment. The bootstrap handler no longer talks to CloudFormation directly —
the CDK provider framework does — so its full contract is testable locally.

Known flake: `test_acceptance.py` V5 ("concurrent spends do not overspend the bucket") occasionally fails under `coverage run`, which slows the threads it races. It fails the same way on code without the Step 2 changes and passes on a rerun.
