"""IR Lambda functions, roles and the RED ALERT notification path.

Asset layout — one shared root so `import ir_shared` resolves for every handler:

    infra/lambda/
      ir_shared/            config, errors, applog, metrics, audit, validators,
                            ratelimit, crypto, middleware, repository
      catalog/handler.py    GET  /manufacturers /device-types /models /buttons
      codes/handler.py      POST /codes/download, GET /codes
      learn/handler.py      learn logic (reached over MQTT via device/)
      device/handler.py     MQTT entry for controllers: learn + bulk download
      bootstrap_dictionary/handler.py   one-shot dictionary seed (custom resource)
      conflict_notifier/handler.py      Streams -> SNS RED ALERT

One Lambda per API route group, so per-identity rate limits are configurable
per route class rather than shared across the API.
"""
import os

import aws_cdk as cdk
from aws_cdk import (
    Duration,
    Stack,
    aws_dynamodb as dynamodb,
    aws_ec2 as ec2,
    aws_iam as iam,
    aws_iot as iot,
    aws_kms as kms,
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


def _vpc_config(scope, config):
    """Build the VPC attachment from configuration, or return None.

    INF-03/04: the Lambdas may run outside a VPC or inside the approved one.
    When inside, the subnets must have a route to Secrets Manager and IoT Core;
    DynamoDB and S3 are reachable through the platform's gateway endpoints.
    """
    settings = config.get("vpc") or {}
    if not settings.get("vpcId") or not settings.get("subnetIds"):
        return None

    subnets = [
        ec2.Subnet.from_subnet_id(scope, f"IrSubnet{index}", subnet_id)
        for index, subnet_id in enumerate(settings["subnetIds"])
    ]
    security_groups = None
    if settings.get("securityGroupId"):
        security_groups = [
            ec2.SecurityGroup.from_security_group_id(
                scope, "IrLambdaSg", settings["securityGroupId"])
        ]
    return {"subnets": ec2.SubnetSelection(subnets=subnets),
            "security_groups": security_groups}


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
        data_key: kms.Key,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = config["namePrefix"]

        # INF-06: honour the configured runtime instead of hardcoding it.
        runtime_map = {
            "python3.12": lambda_.Runtime.PYTHON_3_12,
            "python3.13": lambda_.Runtime.PYTHON_3_13,
        }
        configured = config.get("lambdaRuntime", "python3.12")
        if configured not in runtime_map:
            raise ValueError(
                f"Unsupported lambdaRuntime {configured!r}; "
                f"choose one of {sorted(runtime_map)}"
            )
        runtime = runtime_map[configured]

        # INF-05: retention comes from configuration; unknown names fail fast.
        retention_name = config.get("logRetentionDays", 30)
        retention_map = {
            7: logs.RetentionDays.ONE_WEEK,
            14: logs.RetentionDays.TWO_WEEKS,
            30: logs.RetentionDays.ONE_MONTH,
            90: logs.RetentionDays.THREE_MONTHS,
            365: logs.RetentionDays.ONE_YEAR,
        }
        if retention_name not in retention_map:
            raise ValueError(
                f"Unsupported logRetentionDays {retention_name!r}; "
                f"choose one of {sorted(retention_map)}"
            )
        retention = retention_map[retention_name]

        # R3-25: package the encryption dependency with the asset. Installing
        # into a staging copy keeps the source tree clean and makes the
        # dependency explicit rather than hoping the runtime provides it.
        if config.get("packageEncryptionDependency", True):
            code = lambda_.Code.from_asset(
                LAMBDA_ROOT,
                exclude=["**/__pycache__", "**/*.pyc", "**/.cache"],
                bundling=cdk.BundlingOptions(
                    image=lambda_.Runtime.PYTHON_3_12.bundling_image,
                    command=[
                        "bash", "-c",
                        "pip install --no-cache-dir --target /asset-output "
                        "-r /asset-input/requirements.txt && "
                        "cp -au /asset-input/. /asset-output/ && "
                        "rm -rf /asset-output/requirements.txt",
                    ],
                ),
            )
        else:
            code = lambda_.Code.from_asset(
                LAMBDA_ROOT, exclude=["**/__pycache__", "**/*.pyc"])

        # INF-03/04: optional VPC attachment. When configured, every function
        # joins the approved private subnets and reaches AWS services through
        # the platform's VPC endpoints. This is configuration, not a default:
        # attaching to a VPC without egress silently breaks Secrets Manager and
        # IoT lookups, which the handlers depend on.
        vpc_config = _vpc_config(self, config)

        # Operational settings shared by every handler. Per-environment
        # switches live in config/<env>.json, never in code.
        common_env = {
            "CODES_TABLE": codes_table.table_name,
            "BUTTONS_TABLE": buttons_table.table_name,
            "CONFLICTS_TABLE": conflicts_table.table_name,
            "AUDIT_TABLE": audit_table.table_name,
            "RATE_LIMIT_TABLE": rate_limit_table.table_name,
            "IDEMPOTENCY_TABLE": idempotency_table.table_name,
            "SUBSCRIPTIONS_TABLE": config.get("subscriptionsTable", ""),
            "VERIFY_CONTROLLER": str(config.get("verifyController", True)).lower(),
            "CONTROLLER_THING_TYPES": ",".join(
                config.get("controllerThingTypes", ["digilux-network-controller"])),
            "CERT_CACHE_SECONDS": str(config.get("certCacheSeconds", 30)),
            "IDEMPOTENCY_TTL_SECONDS": str(config.get("idempotencyTtlSeconds", 86400)),
            "API_VERSION": "1.0",
            "METRICS_ENVIRONMENT": config.get("metricsEnvironment", "ir"),
            "LOG_LEVEL": config.get("logLevel", "INFO"),
            "RESPONSE_ENCRYPTION": config.get("responseEncryption", "enforce"),
            "ENCRYPTION_KEY_SECRET": config.get("encryptionKeySecret", ""),
            "ENCRYPTION_KEY_CACHE_SECONDS": str(config.get("encryptionKeyCacheSeconds", 300)),
            "IDEMPOTENCY_LEASE_SECONDS": str(config.get("idempotencyLeaseSeconds", 15)),
            "AUDIT_ENABLED": str(config.get("auditEnabled", True)).lower(),
            "IR_PAGE_DEFAULT": str(config.get("pageDefault", 50)),
            "IR_PAGE_MAX": str(config.get("pageMax", 200)),
            "DICTIONARY_VERSION": str(config.get("dictionaryVersion", 1)),
            "PAGINATION_KEY_ID": config.get("paginationKeyId", "k1"),
            "PAGINATION_SECRET": config.get("paginationSecret", ""),
            "DICTIONARY_CACHE_SECONDS": str(config.get("dictionaryCacheSeconds", 300)),
        }

        # R3-01: encryption is mandatory outside "off". Enforcing it without a
        # secret or without the packaged dependency is a deploy-time failure,
        # not a runtime surprise.
        encryption_mode = config.get("responseEncryption", "enforce")
        if encryption_mode not in ("off", "observe", "enforce"):
            raise ValueError(
                f"responseEncryption must be off|observe|enforce, got {encryption_mode!r}")
        if encryption_mode != "off" and not config.get("encryptionKeySecret"):
            raise ValueError(
                "responseEncryption is enabled but encryptionKeySecret is not set. "
                "Per-controller key material must exist before deploy.")
        if encryption_mode != "off" and not config.get("packageEncryptionDependency"):
            raise ValueError(
                "responseEncryption is enabled but packageEncryptionDependency is false; "
                "cryptography must be packaged or every encrypted response fails.")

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
            return logs.LogGroup(self, f"{name}Logs", retention=retention)

        def grant_logging(role: iam.Role) -> None:
            """INF-01: custom roles get no basic-execution policy from CDK.

            Without these actions the function runs but every log write silently
            fails, so the platform loses its primary observability signal.
            Scoped to this function set's own log groups only.
            """
            role.add_to_policy(iam.PolicyStatement(
                actions=["logs:CreateLogStream", "logs:PutLogEvents"],
                resources=[f"arn:aws:logs:{self.region}:{self.account}:log-group:/aws/lambda/{prefix}-*:*"],
            ))

        def grant_kms(role: iam.Role) -> None:
            """INF-09: read/write through the dedicated data key."""
            data_key.grant_encrypt_decrypt(role)

        def secret_arn_action(role: iam.Role) -> None:
            for secret in (config.get("paginationSecret"),
                           config.get("encryptionKeySecret")):
                if secret:
                    role.add_to_policy(iam.PolicyStatement(
                        actions=["secretsmanager:GetSecretValue"],
                        resources=[f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:{secret}*"],
                    ))

        fn_settings = config.get("lambdaSettings") or {}

        def make_fn(name: str, handler_path: str, role: iam.Role, *,
                    timeout: int | None = None, memory: int | None = None,
                    env=None):
            # INF-07: per-function memory/timeout overrides live in config.
            overrides = fn_settings.get(name.lower(), {})
            timeout = timeout or overrides.get("timeout", 15)
            memory = memory or overrides.get("memory", 256)

            # #9: every API Lambda (learn, catalog, codes) is rate-limited by
            # default; non-API functions are not. The per-function
            # `lambdaSettings.<fn>.rateLimitEnabled` is the only switch — there
            # is deliberately no global default in config.
            rate_limit_enabled = overrides.get(
                "rateLimitEnabled",
                name.lower() in ("learn", "catalog", "codes", "device"),
            )
            fn_env = {**common_env,
                      "RATE_LIMIT_ENABLED": str(rate_limit_enabled).lower(),
            "RATE_LIMIT_AGGREGATE": str(config.get("rateLimitAggregate", 0)),
            "RATE_LIMIT_FAIL_CLOSED": str(config.get("rateLimitFailClosed", True)).lower(),
            "RATE_LIMIT_TTL_SECONDS": str(config.get("rateLimitTtlSeconds", 3600)),
                      **(env or {})}
            kwargs = {}
            # INF-08: reserved concurrency protects critical paths from being
            # starved by a noisy neighbour. Unset means account-pooled.
            if "reservedConcurrency" in overrides:
                kwargs["reserved_concurrent_executions"] = overrides["reservedConcurrency"]
            if vpc_config:
                kwargs["vpc"] = vpc_config["vpc"]
                kwargs["vpc_subnets"] = vpc_config["subnets"]
                if vpc_config.get("security_groups"):
                    kwargs["security_groups"] = vpc_config["security_groups"]
            fn = lambda_.Function(
                self,
                f"{name}Fn",
                function_name=f"{prefix}-{name.lower()}",
                runtime=runtime,
                handler=handler_path,
                code=code,
                role=role,
                timeout=Duration.seconds(timeout),
                memory_size=memory,
                environment=fn_env,
                log_group=log_group(name),
                tracing=lambda_.Tracing.ACTIVE,
                **kwargs,
            )
            # INF-11: publish an immutable version and point a stable alias at
            # it. Rollback is "repoint the alias", not "redeploy the stack".
            # The API and event sources reference the alias through the
            # function object returned here, so this is transparent to callers.
            if config.get("publishVersions", True):
                alias = lambda_.Alias(
                    self,
                    f"{name}Alias",
                    alias_name=config.get("lambdaAliasName", "live"),
                    version=fn.current_version,
                )
                return alias
            return fn

        # ── read roles: codes/buttons read, audit write, rate-limit write ──
        def read_role(name: str) -> iam.Role:
            role = iam.Role(self, f"{name}Role",
                            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
            # Read paths: no write to codes, no access to conflicts or
            # idempotency records at all (INF-02).
            codes_table.grant_read_data(role)
            buttons_table.grant_read_data(role)
            audit_table.grant_read_write_data(role)
            rate_limit_table.grant_read_write_data(role)
            secret_arn_action(role)
            grant_logging(role)
            grant_kms(role)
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
        grant_logging(write_role)
        grant_kms(write_role)
        self.learn_fn = make_fn("Learn", "learn.handler.handler", write_role,
                                timeout=10)
        # DEPRECATED (MQTT migration, phase 1 of 2). Learning moved to the
        # device function below and the REST learn route is gone. This
        # function is kept for exactly one deploy so the API and alarms stacks
        # can drop their imports of it; CloudFormation refuses to delete an
        # export that another stack still imports. The pinned exports below
        # keep the current values alive during that deploy.
        # Phase 2: delete this function and both export_value calls.
        self.export_value(self.learn_fn.function_arn)
        self.export_value(self.learn_fn.version.lambda_.function_name)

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

        # ── controller entry over MQTT (learn + bulk download) ─────────────
        # Controllers authenticate with their X.509 certificate and speak MQTT
        # only. The rule forwards the payload base64-wrapped plus the topic's
        # controller id and principal() — the id of the certificate that sent
        # the message — which the handler checks against the thing registry.
        write_role.add_to_policy(iam.PolicyStatement(
            actions=["iot:ListPrincipalThings", "iot:DescribeEndpoint"],
            resources=["*"],  # neither action supports resource-level scoping
        ))
        write_role.add_to_policy(iam.PolicyStatement(
            actions=["iot:Publish"],
            resources=[f"arn:aws:iot:{self.region}:{self.account}:topic/controllers/*/ir/*/response"],
        ))
        device_env = {
            "AWS_ACCOUNT_ID": self.account,
            "MQTT_MAX_RESPONSE_BYTES": str(config.get("mqttMaxResponseBytes", 120000)),
        }
        if config.get("iotDataEndpoint"):
            device_env["IOT_DATA_ENDPOINT"] = config["iotDataEndpoint"]
        self.device_fn = make_fn("Device", "device.handler.handler", write_role,
                                 env=device_env)

        rule_errors = sqs.Queue(
            self, "DeviceRuleErrors",
            queue_name=f"{prefix}-device-rule-errors",
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
        )
        rule_error_role = iam.Role(self, "DeviceRuleErrorRole",
                                   assumed_by=iam.ServicePrincipal("iot.amazonaws.com"))
        rule_errors.grant_send_messages(rule_error_role)

        rule_name = prefix.replace("-", "_") + "_device_request"
        self.device_rule = iot.CfnTopicRule(
            self, "DeviceRequestRule",
            rule_name=rule_name,
            topic_rule_payload=iot.CfnTopicRule.TopicRulePayloadProperty(
                sql=("SELECT encode(*, 'base64') AS payload_b64, "
                     "topic(2) AS controller_id, topic(4) AS operation, "
                     "principal() AS principal, clientid() AS client_id, "
                     "timestamp() AS received_at "
                     "FROM 'controllers/+/ir/+/request'"),
                aws_iot_sql_version="2016-03-23",
                rule_disabled=False,
                description="IR controller requests (learn, codes) -> digilux-ir-device",
                actions=[iot.CfnTopicRule.ActionProperty(
                    lambda_=iot.CfnTopicRule.LambdaActionProperty(
                        function_arn=self.device_fn.function_arn))],
                error_action=iot.CfnTopicRule.ActionProperty(
                    sqs=iot.CfnTopicRule.SqsActionProperty(
                        queue_url=rule_errors.queue_url,
                        role_arn=rule_error_role.role_arn,
                        use_base64=False)),
            ),
        )
        self.device_fn.add_permission(
            "AllowIotRuleInvoke",
            principal=iam.ServicePrincipal("iot.amazonaws.com"),
            source_arn=self.device_rule.attr_arn,
            source_account=self.account,
        )
        self.device_rule_errors = rule_errors

        # ── dictionary bootstrap (custom resource) ─────────────────────────
        bootstrap_role = iam.Role(self, "BootstrapRole",
                                  assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
        buttons_table.grant_read_write_data(bootstrap_role)
        audit_table.grant_read_write_data(bootstrap_role)
        grant_logging(bootstrap_role)
        grant_kms(bootstrap_role)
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
        grant_logging(notifier_role)
        grant_kms(notifier_role)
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
