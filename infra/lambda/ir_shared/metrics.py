"""Custom operational and business metrics (COM-12).

Publishes via CloudWatch Embedded Metric Format: the metric is written through
the normal structured log stream, so there is no synchronous PutMetricData call
on the request path and no added latency or IAM action.

Dimensions are intentionally low-cardinality (Environment, Route). Business
metrics (accepted inserts/updates, conflicts) and security metrics (auth
denials, throttles) share the configured namespace (`METRICS_NAMESPACE`).
"""
import os

from . import applog

NAMESPACE = os.environ.get("METRICS_NAMESPACE", "IRMetrics")
ENVIRONMENT = os.environ.get("METRICS_ENVIRONMENT", "ir")
ENABLED = os.environ.get("METRICS_ENABLED", "true").strip().lower() not in (
    "0", "false", "no", "off")

METRIC_NAMES = {
    "RequestsCount": "Count",
    "CodeInserted": "Count",
    "CodeUpdated": "Count",
    "CodeConflict": "Count",
    "AuthDenied": "Count",
    "RateLimited": "Count",
    "ValidationFailed": "Count",
    "DependencyFailure": "Count",
    "AuditWriteFailure": "Count",
    "RateLimiterFailure": "Count",
    "AlertPublishFailure": "Count",
    "AlertStorm": "Count",
    "AlertSuppressed": "Count",
    "AlertClaimReclaimed": "Count",
    "IdempotencyReclaimed": "Count",
    "CatalogMarkerFailure": "Count",
    "IdempotencyInProgress": "Count",
    "ConflictReplay": "Count",
    "ResponseTooLarge": "Count",
    "LatencyMs": "Milliseconds",
    # Learned-code review
    "CodeSubmitted": "Count",
    "CodeAlreadyApproved": "Count",
    "SubmissionApproved": "Count",
    "SubmissionRejected": "Count",
    "MasterReplaced": "Count",
    "ReviewRefused": "Count",
}


def emit(name: str, value: float = 1, *, unit: str | None = None, **dimensions) -> None:
    """Emit one EMF metric line. Dimensions stay within Environment + Route."""
    if name not in METRIC_NAMES:
        raise ValueError(f"Unknown metric: {name}")
    if not ENABLED:
        return
    dims = {"Environment": ENVIRONMENT}
    dims.update({k: str(v) for k, v in dimensions.items() if v is not None})
    dim_names = list(dims.keys())
    # Publish under {Environment} as well as {Environment, Route}. CloudWatch
    # treats each dimension set as a separate metric, and the alarms watch
    # {Environment} alone: with only the full set they never saw a datapoint.
    dim_sets = [["Environment"], dim_names] if dim_names != ["Environment"] else [dim_names]
    applog.info(
        name,
        _aws={
            "CloudWatchMetrics": [
                {
                    "Namespace": NAMESPACE,
                    "Dimensions": dim_sets,
                    "Metrics": [{"Name": name, "Unit": unit or METRIC_NAMES[name]}],
                }
            ]
        },
        _metrics=None,
        **dims,
        **{name: value},
    )
