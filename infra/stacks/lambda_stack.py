"""IR Lambda functions, roles and the RED ALERT notification path.

Asset layout — one shared root so `import ir_shared` resolves for every handler:

    infra/lambda/
      ir_shared/            config, errors, applog, metrics, audit, validators,
                            ratelimit, crypto, middleware, repository
      catalog/handler.py    GET  /manufacturers /device-types /models /buttons
      codes/handler.py      POST /codes/download, GET /codes
      learn/handler.py      POST /codes/learn
      bootstrap_dictionary/handler.py   one-shot dictionary seed (custom resource)
      conflict_notifier/handler.py      Streams -> SNS RED ALERT

One Lambda per API route group, so per-identity rate limits are configurable
per route class rather than shared across the API.
"""
import os

from aws_cdk import (
    Duration,
    Stack,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_lambda_event_sources as event_sources,
    aws_logs as logs,
    aws_sns as sns,
    aws_sqs as sqs,
    aws_sns_subscriptions as subs,
)
from constructs import Construct

LAMBDA_ROOT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "lambda")


def _import_subscriptions(scope, config):
    """Reference the platform's existing subscription table, if present."""
    if not config.get("subscriptionsTable"):
        return None
    return dynamodb.Table.from_table_name(
        scope, "ImportedSubscriptions", config["subscriptionsTable"]
    )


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
        audit_table: dynamodb.Table,
        rate_limit_table: dynamodb.Table,
        idempotency_table: dynamodb.Table,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = config["namePrefix"]
        runtime = lambda_.Runtime.PYTHON_3_12
        code = lambda_.Code.from_asset(LAMBDA_ROOT, exclude=["**/__pycache__", "**/*.pyc"])

        # Operational settings, identical for every handler. LOG_LEVEL and
        # RESPONSE_ENCRYPTION are the two switches expected to change per env.
        common_env = {
            "CODES_TABLE": codes_table.table_name,
            "BUTTONS_TABLE": buttons_table.table_name,
            "CONFLICTS_TABLE": conflicts_table.table_name,
            "AUDIT_TABLE": audit_table.table_name,
            "RATE_LIMIT_TABLE": rate_limit_table.table_name,
            "IDEMPOTENCY_TABLE": idempotency_table.table_name,
            "SUBSCRIPTIONS_TABLE": config.get("subscriptionsTable", "digilux_controller_subscriptions"),
            "VERIFY_CONTROLLER": str(config.get("verifyController", True)).lower(),
            "CONTROLLER_THING_TYPES": ",".join(config.get("controllerThingTypes", ["digilux-network-controller"])),
            "CERT_CACHE_SECONDS": str(config.get("certCacheSeconds", 30)),
            "IDEMPOTENCY_TTL_SECONDS": str(config.get("idempotencyTtlSeconds", 86400)),
            "API_VERSION": "1.0",
            "METRICS_ENVIRONMENT": config.get("metricsEnvironment", "ir"),
            "LOG_LEVEL": config.get("logLevel", "INFO"),
            "RESPONSE_ENCRYPTION": config.get("responseEncryption", "off"),
            "RATE_LIMIT_ENABLED": str(config.get("rateLimitEnabled", True)).lower(),
            "AUDIT_ENABLED": str(config.get("auditEnabled", True)).lower(),
            "IR_PAGE_DEFAULT": str(config.get("pageDefault", 50)),
            "IR_PAGE_MAX": str(config.get("pageMax", 200)),
            "DICTIONARY_VERSION": str(config.get("dictionaryVersion", 1)),
            "PAGINATION_KEY_ID": config.get("paginationKeyId", "k1"),
            "PAGINATION_SECRET": config.get("paginationSecret", ""),
            "DICTIONARY_CACHE_SECONDS": str(config.get("dictionaryCacheSeconds", 300)),
        }

        self.alerts_topic = sns.Topic(self, "IrAlerts", topic_name=f"{prefix}-alerts")
        # CNF-05: never leave the topic without a recipient. DEV falls back to
        # the configured default; an empty list fails the synth so a silent
        # alert channel cannot be deployed by accident.
        recipients = config.get("alertEmails") or []
        if config.get("alertEmail"):
            recipients = [*recipients, config["alertEmail"]]
        if not recipients:
            raise ValueError(
                "No alert recipient configured. Set alertEmails in config/<env>.json "
                "— a conflict alert topic with no subscriber is a silent failure."
            )
        for address in sorted(set(recipients)):
            self.alerts_topic.add_subscription(subs.EmailSubscription(address))

        def log_group(name: str) -> logs.LogGroup:
            return logs.LogGroup(self, f"{name}Logs", retention=logs.RetentionDays.ONE_MONTH)

        def secret_arn_action(role: iam.Role) -> None:
            secret = config.get("paginationSecret")
            if secret:
                role.add_to_policy(iam.PolicyStatement(
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:{secret}*"],
                ))

        def make_fn(name: str, handler_path: str, role: iam.Role, *,
                    timeout: int = 15, memory: int = 256, env=None):
            return lambda_.Function(
                self,
                f"{name}Fn",
                function_name=f"{prefix}-{name.lower()}",
                runtime=runtime,
                handler=handler_path,
                code=code,
                role=role,
                timeout=Duration.seconds(timeout),
                memory_size=memory,
                environment={**common_env, **(env or {})},
                log_group=log_group(name),
                tracing=lambda_.Tracing.ACTIVE,
            )

        # ── read roles: codes/buttons read, audit write, rate-limit write ──
        def read_role(name: str) -> iam.Role:
            role = iam.Role(self, f"{name}Role",
                            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
            codes_table.grant_read_data(role)
            buttons_table.grant_read_data(role)
            audit_table.grant_read_write_data(role)
            rate_limit_table.grant_read_write_data(role)
            secret_arn_action(role)
            return role

        self.catalog_fn = make_fn("Catalog", "catalog.handler.handler",
                                  read_role("Catalog"))
        self.codes_fn = make_fn("Codes", "codes.handler.handler", read_role("Codes"))

        # ── write role: codes/conflicts write, audit, rate-limit, buttons read
        write_role = iam.Role(self, "IrWriteRole",
                              assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
        codes_table.grant_read_write_data(write_role)
        write_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:TransactWriteItems"],
            resources=[codes_table.table_arn],
        ))
        conflicts_table.grant_read_write_data(write_role)
        buttons_table.grant_read_data(write_role)
        audit_table.grant_read_write_data(write_role)
        rate_limit_table.grant_read_write_data(write_role)
        idempotency_table.grant_read_write_data(write_role)

        secret_arn_action(write_role)
        self.learn_fn = make_fn("Learn", "learn.handler.handler", write_role,
                                timeout=10)

        # Controller verification needs live reads from IoT Core and the
        # subscription table; both are read-only and scoped as tightly as the
        # APIs allow.
        subscriptions_table = _import_subscriptions(self, config)
        if subscriptions_table is not None:
            subscriptions_table.grant_read_data(write_role)
        write_role.add_to_policy(iam.PolicyStatement(
            actions=["iot:DescribeThing", "iot:ListThingPrincipals",
                     "iot:DescribeCertificate", "iot:ListAttachedPolicies"],
            resources=["*"],  # IoT read APIs do not support resource scoping
        ))

        # ── dictionary bootstrap (custom resource) ─────────────────────────
        bootstrap_role = iam.Role(self, "BootstrapRole",
                                  assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
        buttons_table.grant_read_write_data(bootstrap_role)

        audit_table.grant_read_write_data(bootstrap_role)
        bootstrap_fn = make_fn("DictionaryBootstrap",
                               "bootstrap_dictionary.handler.handler",
                               bootstrap_role, timeout=300,
                               env={"BUTTONS_TABLE": buttons_table.table_name,
                                    "AUDIT_TABLE": audit_table.table_name})

        from aws_cdk import CustomResource, custom_resources as cr

        provider = cr.Provider(self, "DictionaryProvider", on_event_handler=bootstrap_fn)
        CustomResource(self, "DictionarySeed", service_token=provider.service_token,
                       properties={
                           "DictionaryVersion": str(config.get("dictionaryVersion", 1)),
                       })

        # ── conflict notifier (Streams -> SNS) ─────────────────────────────
        notifier_role = iam.Role(self, "ConflictNotifierRole",
                                 assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
        self.alerts_topic.grant_publish(notifier_role)
        notifier_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:DescribeStream", "dynamodb:GetRecords",
                     "dynamodb:GetShardIterator", "dynamodb:ListStreams"],
            resources=[f"{conflicts_table.table_arn}/stream/*"],
        ))

        audit_table.grant_read_write_data(notifier_role)
        self.conflict_notifier_fn = make_fn(
            "ConflictNotifier", "conflict_notifier.handler.handler",
            notifier_role, timeout=30,
            env={"ALERTS_TOPIC_ARN": self.alerts_topic.topic_arn,
                 "AUDIT_TABLE": audit_table.table_name,
                 "ALERT_CAP_PER_MINUTE": str(config.get("alertCapPerMinute", 30))},
        )
        # CNF-03: partial batch responses require ReportBatchItemFailures.
        # CNF-04: a durable on-failure destination means an exhausted batch is
        # preserved for replay, never silently discarded.
        failure_queue = sqs.Queue(
            self, "ConflictAlertFailures",
            queue_name=f"{prefix}-alert-failures",
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
        )
        self.conflict_notifier_fn.add_event_source(event_sources.DynamoEventSource(
            conflicts_table,
            starting_position=lambda_.StartingPosition.TRIM_HORIZON,
            batch_size=10,
            retry_attempts=3,
            bisect_batch_on_error=True,
            report_batch_item_failures=True,
            on_failure=event_sources.SqsDlq(failure_queue),
        ))
        self.alert_failure_queue = failure_queue
