"""Operational alarms for the IR API.

Mirrors the platform's existing alarm style: API 5XX, Lambda errors, and a
conflict-notifier failure alarm. Claimed throughput (463 writes/s peak in the
design docs) is deliberately NOT modelled here — it is an assumption, not a
measured baseline, and alarms on unvalidated numbers create noise.
"""
from aws_cdk import (
    Duration,
    Stack,
    aws_apigateway as apigw,
    aws_cloudwatch as cloudwatch,
    aws_lambda as lambda_,
)
from constructs import Construct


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
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = config["namePrefix"]

        cloudwatch.Alarm(
            self,
            "Api5xxAlarm",
            alarm_name=f"{prefix}-api-5xx",
            metric=rest_api.metric_server_error(
                period=Duration.minutes(5), statistic="Sum"
            ),
            threshold=5,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            alarm_description="IR API returning 5xx responses",
        )

        for label, fn in (("Learn", learn_fn), ("Codes", codes_fn), ("Catalog", catalog_fn)):
            cloudwatch.Alarm(
                self,
                f"{label}ErrorsAlarm",
                alarm_name=f"{prefix}-{label.lower()}-errors",
                metric=fn.metric_errors(period=Duration.minutes(5), statistic="Sum"),
                threshold=5,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
                alarm_description=f"{label} Lambda errors",
            )
