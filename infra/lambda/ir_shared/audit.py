"""Audit trail (COM-08).

Two classes of record, both written to the same audit table and separated by
`record_type`:

- SECURITY : unauthorized attempts (401/403 authentication/authorization denials)
- BUSINESS : learn submissions (`codes:learn/SUBMITTED`) and review decisions
  (`codes:review/APPROVED|REJECTED`)

Downloads, rate limiting, idempotent replays and refused review attempts are
not audited: this table is intentionally limited to those use cases.

Audit records are deliberately separate from routine application logs: they
carry actor, target, outcome and correlation ID, are retained independently,
and are never subject to log-level filtering.

A failed audit write must not lose the business outcome, but it must be
visible — logged as ERROR plus an AuditWriteFailure metric.
"""
import os
import secrets
import time

import boto3
from botocore.exceptions import ClientError

from . import applog, config, metrics

_ddb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))

RETENTION_DAYS = int(os.environ.get("AUDIT_RETENTION_DAYS", "90"))


def _table():
    if not config.AUDIT_TABLE:
        raise RuntimeError("AUDIT_TABLE is not configured")
    return _ddb.Table(config.AUDIT_TABLE)


def record(record_type: str, action: str, outcome: str, *, actor: str,
           target: str | None = None, request_id: str = "", details=None) -> None:
    if not config.AUDIT_ENABLED:
        return
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    item = {
        "record_type": str(record_type).upper(),
        # The random suffix keeps two records of one request in the same second
        # apart (a bulk review audits every submission under one request id);
        # without it the second put would overwrite the first.
        "sk": f"{ts}#{request_id or '-'}#{secrets.token_hex(4)}",
        "action": action,
        "outcome": outcome,
        "actor": actor,
        "target": target or "",
        "request_id": request_id,
        "details": details or {},
        "expires_at": int(time.time()) + RETENTION_DAYS * 86400,
    }
    try:
        _table().put_item(Item=item)
    except ClientError as exc:
        applog.error("audit write failed", action=action, outcome=outcome, error=str(exc))
        metrics.emit("AuditWriteFailure", 1, Route=action)
