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

NAMESPACE = "DigiluxIR"


class AlarmsStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: dict,
        rest_api: apigw.RestApi,
        device_fn: lambda_.Function,
        device_rule_errors=None,
        codes_fn: lambda_.Function,
        catalog_fn: lambda_.Function,
        conflict_notifier_fn: lambda_.Function,
        alerts_topic=None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = config["namePrefix"]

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

        for label, fn in (("Device", device_fn), ("Codes", codes_fn),
                          ("Catalog", catalog_fn), ("ConflictNotifier", conflict_notifier_fn)):
            alarm(f"{label}ErrorsAlarm", f"{label.lower()}-errors",
                  fn.metric_errors(period=Duration.minutes(5), statistic="Sum"),
                  description=f"{label} Lambda errors")

        # Security/business metric alarms from EMF (COM-12).
        def emf(metric_name: str) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace=NAMESPACE,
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
        alarm("CodeConflictAlarm", "code-conflict", emf("CodeConflict"), threshold=1,
              description="IR code conflicts detected (RED ALERT)")

        # INF-12: complete operational coverage — throttles, latency and the
        # stream iterator age that reveals a stalled consumer. The platform has
        # a history of consumers left disabled, so iterator age is the alarm
        # that catches a silently dead notifier.
        for label, fn in (("Device", device_fn), ("Codes", codes_fn), ("Catalog", catalog_fn)):
            alarm(f"{label}ThrottlesAlarm", f"{label.lower()}-throttles",
                  fn.metric_throttles(period=Duration.minutes(5), statistic="Sum"),
                  threshold=1, description=f"{label} Lambda throttled")
            alarm(f"{label}DurationAlarm", f"{label.lower()}-latency",
                  fn.metric_duration(period=Duration.minutes(5), statistic="p99"),
                  threshold=config.get("latencyAlarmMs", 3000),
                  description=f"{label} Lambda p99 duration above target")

        # Iterator age on the conflict stream: a stalled consumer shows up here
        # before it shows up as missing alerts.
        age = conflict_notifier_fn.metric(
            "IteratorAge", period=Duration.minutes(5), statistic="Maximum")
        alarm("ConflictIteratorAgeAlarm", "conflict-iterator-age", age,
              threshold=config.get("iteratorAgeAlarmMs", 300_000),
              description="Conflict notifier stream is falling behind")

        # A controller request the IoT rule could not deliver to the device
        # Lambda lands in this queue; any message there is a lost request.
        if device_rule_errors is not None:
            alarm("DeviceRuleErrorsAlarm", "device-rule-errors",
                  device_rule_errors.metric_approximate_number_of_messages_visible(
                      period=Duration.minutes(5), statistic="Maximum"),
                  threshold=1,
                  description="IoT rule failed to deliver controller IR requests")

        # Iterator age on the idempotency/rate tables is not modelled: those are
        # request-path writes, not consumed streams.

        # CNF-06: the notifier's failure alarms. These are the ones that matter
        # operationally — a conflict whose alert never went out is invisible
        # without them.
        alarm("AlertPublishFailureAlarm", "alert-publish-failure",
              emf("AlertPublishFailure"), threshold=1,
              description="A conflict alert could not be published to SNS")
        alarm("AlertStormAlarm", "alert-storm", emf("AlertStorm"), threshold=1,
              description="Conflict alerts exceeded the per-minute cap")
        alarm("AlertSuppressedAlarm", "alert-suppressed", emf("AlertSuppressed"),
              threshold=10, description="Conflict alerts suppressed by storm control")
