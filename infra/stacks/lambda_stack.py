"""IR Lambda functions, roles and the RED ALERT notification path.

Asset layout — one shared root so `import ir_shared` resolves for every handler:

    infra/lambda/
      ir_shared/            shared repository, response, dictionary modules
      catalog/handler.py    GET  /manufacturers /device-types /models /buttons
      codes/handler.py      POST /codes/download, GET /codes
      learn/handler.py      POST /codes/learn
      bootstrap_dictionary/handler.py   one-shot dictionary seed (custom resource)
      conflict_notifier/handler.py      Streams -> SNS RED ALERT

Least privilege: each role grants only the actions and tables it needs.
"""
import os

from aws_cdk import (
    Duration,
    Stack,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_sns as sns,
    aws_sns_subscriptions as subs,
    aws_lambda_event_sources as event_sources,
)
from constructs import Construct

LAMBDA_ROOT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "lambda")


class LambdaStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: dict,
        codes_table: dynamodb.Table,
        buttons_table: dynamodb.Table,
        conflicts_table: dynamodb.Table,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = config["namePrefix"]
        runtime = lambda_.Runtime.PYTHON_3_12
        code = lambda_.Code.from_asset(LAMBDA_ROOT, exclude=["**/__pycache__", "**/*.pyc"])
        common_env = {
            "CODES_TABLE": codes_table.table_name,
            "BUTTONS_TABLE": buttons_table.table_name,
            "CONFLICTS_TABLE": conflicts_table.table_name,
            "API_VERSION": "1.0",
        }

        def log_group(name: str) -> logs.LogGroup:
            return logs.LogGroup(
                self,
                f"{name}Logs",
                retention=logs.RetentionDays.ONE_MONTH,
            )

        # ── RED ALERT topic ────────────────────────────────────────────────
        self.alerts_topic = sns.Topic(self, "IrAlerts", topic_name=f"{prefix}-alerts")
        if config.get("alertEmail"):
            self.alerts_topic.add_subscription(
                subs.EmailSubscription(config["alertEmail"])
            )

        # ── read paths ─────────────────────────────────────────────────────
        read_role = iam.Role(
            self, "IrReadRole", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com")
        )
        codes_table.grant_read_data(read_role)
        buttons_table.grant_read_data(read_role)

        self.catalog_fn = lambda_.Function(
            self,
            "CatalogFn",
            function_name=f"{prefix}-catalog",
            runtime=runtime,
            handler="catalog.handler.handler",
            code=code,
            role=read_role,
            timeout=Duration.seconds(15),
            memory_size=256,
            environment=common_env,
            log_group=log_group("Catalog"),
        )

        self.codes_fn = lambda_.Function(
            self,
            "CodesFn",
            function_name=f"{prefix}-codes",
            runtime=runtime,
            handler="codes.handler.handler",
            code=code,
            role=read_role,
            timeout=Duration.seconds(15),
            memory_size=256,
            environment=common_env,
            log_group=log_group("Codes"),
        )

        # ── write path ─────────────────────────────────────────────────────
        write_role = iam.Role(
            self, "IrWriteRole", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com")
        )
        codes_table.grant_read_write_data(write_role)
        conflicts_table.grant_read_write_data(write_role)
        buttons_table.grant_read_data(write_role)

        self.learn_fn = lambda_.Function(
            self,
            "LearnFn",
            function_name=f"{prefix}-learn",
            runtime=runtime,
            handler="learn.handler.handler",
            code=code,
            role=write_role,
            timeout=Duration.seconds(10),
            memory_size=256,
            environment=common_env,
            log_group=log_group("Learn"),
        )

        # ── dictionary bootstrap (custom resource) ─────────────────────────
        bootstrap_role = iam.Role(
            self, "BootstrapRole", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com")
        )
        buttons_table.grant_read_write_data(bootstrap_role)

        bootstrap_fn = lambda_.Function(
            self,
            "DictionaryBootstrapFn",
            function_name=f"{prefix}-dictionary-bootstrap",
            runtime=runtime,
            handler="bootstrap_dictionary.handler.handler",
            code=code,
            role=bootstrap_role,
            timeout=Duration.seconds(300),
            memory_size=256,
            environment={"BUTTONS_TABLE": buttons_table.table_name},
            log_group=log_group("Bootstrap"),
        )

        from aws_cdk import CustomResource, custom_resources as cr

        provider = cr.Provider(
            self, "DictionaryProvider",
            on_event_handler=bootstrap_fn,
        )
        CustomResource(
            self, "DictionarySeed",
            service_token=provider.service_token,
            properties={"Version": "1"},
        )

        # ── conflict notifier (Streams -> SNS) ─────────────────────────────
        notifier_role = iam.Role(
            self, "ConflictNotifierRole", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com")
        )
        self.alerts_topic.grant_publish(notifier_role)
        notifier_role.add_to_policy(
            iam.PolicyStatement(
                actions=[
                    "dynamodb:DescribeStream",
                    "dynamodb:GetRecords",
                    "dynamodb:GetShardIterator",
                    "dynamodb:ListStreams",
                ],
                resources=[f"{conflicts_table.table_arn}/stream/*"],
            )
        )

        self.conflict_notifier_fn = lambda_.Function(
            self,
            "ConflictNotifierFn",
            function_name=f"{prefix}-conflict-notifier",
            runtime=runtime,
            handler="conflict_notifier.handler.handler",
            code=code,
            role=notifier_role,
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={"ALERTS_TOPIC_ARN": self.alerts_topic.topic_arn},
            log_group=log_group("ConflictNotifier"),
        )
        self.conflict_notifier_fn.add_event_source(
            event_sources.DynamoEventSource(
                conflicts_table,
                starting_position=lambda_.StartingPosition.TRIM_HORIZON,
                batch_size=10,
                retry_attempts=3,
                bisect_batch_on_error=True,
            )
        )
