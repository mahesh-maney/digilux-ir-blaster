"""Operational alarms and business/security metric dashboards for the IR API.

Alarms are error- and outcome-based. Throughput thresholds are deliberately
not modelled: the design docs' 463 writes/s peak is an assumption, and alarms
on unvalidated numbers create noise.
"""
from aws_cdk import (
    Duration,
    Stack,
    aws_apigateway as apigw,
    aws_cloudwatch as cloudwatch,
    aws_lambda as lambda_,
    aws_cloudwatch_actions as cloudwatch_actions,
)
from constructs import Construct

DEFAULT_NAMESPACE = "IRMetrics"


class AlarmsStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: dict,
        rest_api: apigw.RestApi,
        learn_fn: lambda_.Function,
        codes_fn: lambda_.Function,
        catalog_fn: lambda_.Function,
        review_fn: lambda_.Function | None = None,
        alerts_topic=None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = config["namePrefix"]
        namespace = config.get("metricsNamespace", DEFAULT_NAMESPACE)

        def alarm(cid, name, metric, threshold=5, comparison=None, description=""):
            alarm_obj = cloudwatch.Alarm(
                self, cid,
                alarm_name=f"{prefix}-{name}",
                metric=metric,
                threshold=threshold,
                evaluation_periods=1,
                comparison_operator=(
                    comparison
                    or cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
                alarm_description=description,
            )
            if alerts_topic is not None:
                alarm_obj.add_alarm_action(
                    cloudwatch_actions.SnsAction(alerts_topic)
                )
            return alarm_obj

        alarm("Api5xxAlarm", "api-5xx",
              rest_api.metric_server_error(period=Duration.minutes(5), statistic="Sum"),
              description="IR API returning 5xx responses")

        for label, fn in (("Learn", learn_fn), ("Codes", codes_fn),
                          ("Catalog", catalog_fn), ("Review", review_fn)):
            if fn is None:
                continue
            alarm(f"{label}ErrorsAlarm", f"{label.lower()}-errors",
                  fn.metric_errors(period=Duration.minutes(5), statistic="Sum"),
                  description=f"{label} Lambda errors")

        # Security/business metric alarms from EMF (COM-12).
        def emf(metric_name: str) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace=namespace,
                metric_name=metric_name,
                dimensions_map={"Environment": config.get("metricsEnvironment", "ir")},
                period=Duration.minutes(5),
                statistic="Sum",
            )

        alarm("AuthDeniedAlarm", "auth-denied", emf("AuthDenied"), threshold=20,
              description="Elevated authorization failures")
        alarm("RateLimitedAlarm", "rate-limited", emf("RateLimited"), threshold=100,
              description="Elevated per-identity throttling")
        alarm("RateLimiterFailureAlarm", "ratelimiter-failure",
              emf("RateLimiterFailure"), threshold=1,
              description="Rate limiter dependency failing")
        alarm("AuditWriteFailureAlarm", "audit-write-failure",
              emf("AuditWriteFailure"), threshold=1,
              description="Audit trail writes failing")
        # Replacing a master changes the code every controller downloads for
        # that button: notify on each one so a wrong replacement is noticed.
        alarm("MasterReplacedAlarm", "master-replaced", emf("MasterReplaced"), threshold=1,
              description="A reviewer replaced an existing master IR code")

        # INF-12: complete operational coverage — throttles and latency.
        for label, fn in (("Learn", learn_fn), ("Codes", codes_fn), ("Catalog", catalog_fn)):
            alarm(f"{label}ThrottlesAlarm", f"{label.lower()}-throttles",
                  fn.metric_throttles(period=Duration.minutes(5), statistic="Sum"),
                  threshold=1, description=f"{label} Lambda throttled")
            alarm(f"{label}DurationAlarm", f"{label.lower()}-latency",
                  fn.metric_duration(period=Duration.minutes(5), statistic="p99"),
                  threshold=config.get("latencyAlarmMs", 3000),
                  description=f"{label} Lambda p99 duration above target")
