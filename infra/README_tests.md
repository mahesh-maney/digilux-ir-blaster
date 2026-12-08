# Test suites

```bash
cd infra
./.venv/bin/python tests/run_all.py        # all suites, one summary
./.venv/bin/python tests/test_review.py    # one suite
```

**619 checks across 16 suites, 94% line coverage.** No AWS account is needed:
DynamoDB, SNS, IoT and Secrets Manager are **moto**, and the stacks are
synthesized in-process. Real-service emulation is deliberate: moto rejects
parameters a hand-written stub would accept.

| Suite | Checks | Covers |
|---|---:|---|
| **Review and learn** | | |
| `test_review.py` | 120 | Reviewer group only (403 `REVIEWER_NOT_AUTHORIZED`, group-claim formats, configurable group); pending and rejected codes never served by `GET /codes` or the catalog, approved ones are; submissions collapse repeats and RAW jitter; exact controller count with a 50-ID sample; list, paging, filters, limits, master comparison; approve INSERTED / ALREADY_MASTER / `MASTER_CODE_EXISTS` / REPLACED (learned or seeded master, SUPERSEDED, old code kept in audit); reject; re-learn and queue order; refused actions audited; log lines without code content; metrics; input validation; configuration and DynamoDB failures; races; retention |
| `test_controller_auth.py` | 62 | Controller routes end to end: who counts as a controller (other role, account, IAM user, non-certificate, unknown or orphan certificate → 401), `X-Controller-Id`, app token can't learn or bulk-download, learn → submission → reviewer approves/rejects → download, forged body identity ignored, registry refusals, plain and encrypted download |
| `test_handlers.py` | 75 | Catalog, codes and learn handler branches; learn audit, log and metric; dictionary reads; pagination edges |
| `test_idempotency.py` | 21 | `Idempotency-Key` state machine, FAILED recovery, lease reclaim |
| `test_registry.py` | 13 | Registered controller: IoT thing, certificate and subscription states |
| **Infrastructure** | | |
| `test_stacks.py` | 34 | Synthesized CloudFormation: learn has no master-table access, catalog/codes can't reach submissions, review is the only master writer, controller role can't invoke review routes, authorizers per route, submissions table settings, review Lambda config and logging, alarms |
| **Shared modules** | | |
| `test_middleware.py` | 51 | Request pipeline: identity, permission, validation, error envelope, redaction, rate-limit gating, replay of stored outcomes |
| `test_shared_branches.py` | 56 | Logging and redaction, metric dimension sets, response sizing, validation edges, DECODED bit widths |
| `test_acceptance.py` | 31 | Encryption key binding and rotation, RAW tolerance, code validation, token bucket, alert storm recovery |
| `test_failure_paths.py` | 35 | Outages of Secrets Manager, IoT and DynamoDB; transaction errors |
| `test_repository_integration.py` | 23 | Direct master writes used by the seed tool (insert, update, conflict), catalog entries, reconcile, manufacturers by device type |
| `test_dictionary.py` | 16 | Button definitions, applicability, migration rules |
| `test_bootstrap.py` | 32 | Dictionary deploy-time resource: response contract, downgrade/rebind refusal, deactivation, delete |
| `test_seed_tool.py` | 17 | Public-code seed loader: plan, load, status, remove |
| **Conflict alerts** | | |
| `test_conflict_notifier.py` | 16 | Alert selection, cap, digest, delivery audit |
| `test_notifier_failures.py` | 17 | SNS retry classes, dedup store outage, lease reclaim, digest failure |

`tests/_callers.py` sends a test event marked as a controller through the
middleware with a certificate-verified controller identity, the way production
resolves it from the AWS signature (proved end to end in
`test_controller_auth.py`); other events go through the handler as a signed-in
user.

Coverage:

```bash
./.venv/bin/python -m coverage run --append tests/test_<name>.py
./.venv/bin/python -m coverage report
```

Known flake: `test_acceptance.py` "concurrent spends do not overspend the
bucket" can fail under `coverage run`, which slows the threads it races. It
passes on a rerun.
