"""IR Lambda functions, roles and the RED ALERT notification path.

Asset layout — one shared root so `import ir_shared` resolves for every handler:

    infra/lambda/
      ir_shared/            config, errors, applog, metrics, audit, validators,
                            ratelimit, middleware, repository
      catalog/handler.py    GET  /manufacturers /device-types /models /buttons
      codes/handler.py      GET /codes (app), POST /codes/download (controller)
      learn/handler.py      POST /codes/learn (controller) -> submissions only
      review/handler.py     GET/POST /submissions… (reviewer group)
      bootstrap_dictionary/handler.py   one-shot dictionary seed (custom resource)
      conflict_notifier/handler.py      Streams -> SNS RED ALERT

One Lambda per API route group, so per-identity rate limits are configurable
per route class rather than shared across the API.
"""
import json
import os
import re

from aws_cdk import (
    Duration,
    Stack,
    aws_dynamodb as dynamodb,
    aws_ec2 as ec2,
    aws_iam as iam,
    aws_kms as kms,
    aws_lambda as lambda_,
    aws_lambda_event_sources as event_sources,
    aws_logs as logs,
    aws_sns as sns,
    aws_sqs as sqs,
    aws_sns_subscriptions as subs,
)
from constructs import Construct

# Pinned so a deploy never depends on the build machine's architecture.
# The functions are pure Python with no packaged dependencies.
ARCHITECTURE = lambda_.Architecture.X86_64

LAMBDA_ROOT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "lambda")


_SUB = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _review_viewer_subs(config) -> list:
    """`reviewViewers`: [{"email": ..., "sub": ...}]. Only the Cognito sub is
    used (it cannot change; an email can). The email is for people reading
    the config. A malformed sub fails synth rather than silently matching no one."""
    subs = []
    for entry in config.get("reviewViewers") or []:
        sub = str((entry or {}).get("sub", "")).strip().lower()
        if not _SUB.match(sub):
            raise ValueError(f"reviewViewers entry needs a Cognito sub (UUID), got {entry!r}")
        subs.append(sub)
    return subs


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
        manufacturers_table: dynamodb.Table,
        conflicts_table: dynamodb.Table,
        submissions_table: dynamodb.Table,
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

        # Pure Python, no third-party packages: boto3 comes with the runtime.
        code = lambda_.Code.from_asset(
            LAMBDA_ROOT, exclude=["**/__pycache__", "**/*.pyc", "**/.cache"])

        # INF-03/04: optional VPC attachment. When configured, every function
        # joins the approved private subnets and reaches AWS services through
        # the platform's VPC endpoints. This is configuration, not a default:
        # attaching to a VPC without egress silently breaks Secrets Manager and
        # IoT lookups, which the handlers depend on.
        vpc_config = _vpc_config(self, config)

        # Firmware endpoint types live in config/<env>.json so the numbers are
        # identical in every environment and move with the firmware contract.
        # A missing map or a duplicate number fails synth: the catalog would
        # otherwise silently lose a device type or hand out a wrong id.
        endpoint_types = config.get("endpointTypes") or {}
        if not endpoint_types:
            raise ValueError("endpointTypes is required in config/<env>.json")
        numbers = [int(v) for v in endpoint_types.values()]
        if len(set(numbers)) != len(numbers):
            raise ValueError(f"endpointTypes numbers must be unique: {endpoint_types!r}")

        # Operational settings shared by every handler. Per-environment
        # switches live in config/<env>.json, never in code.
        common_env = {
            "CODES_TABLE": codes_table.table_name,
            "BUTTONS_TABLE": buttons_table.table_name,
            "MANUFACTURERS_TABLE": manufacturers_table.table_name,
            "CONFLICTS_TABLE": conflicts_table.table_name,
            "SUBMISSIONS_TABLE": submissions_table.table_name,
            "REVIEWER_GROUP": config.get("reviewerGroup", "admin"),
            "REVIEW_VIEWERS": ",".join(_review_viewer_subs(config)),
            "SUBMISSION_RETENTION_DAYS": json.dumps(
                config.get("submissionRetentionDays")
                or {"REJECTED": 90}),
            "AUDIT_TABLE": audit_table.table_name,
            "RATE_LIMIT_TABLE": rate_limit_table.table_name,
            "IDEMPOTENCY_TABLE": idempotency_table.table_name,
            "SUBSCRIPTIONS_TABLE": config.get("subscriptionsTable", ""),
            "DEVICE_DATA_TABLE": config.get("deviceDataTable", "digilux_device_data"),
            "DEVICE_INVENTORY_TABLE": config.get("deviceInventoryTable",
                                                 "digilux_device_inventory"),
            "VERIFY_CONTROLLER": str(config.get("verifyController", True)).lower(),
            "CONTROLLER_THING_TYPES": ",".join(
                config.get("controllerThingTypes", ["digilux-network-controller"])),
            "CERT_CACHE_SECONDS": str(config.get("certCacheSeconds", 30)),
            # Controllers sign requests with credentials for this role (issued
            # by the IoT credentials provider); any other signer is refused.
            "CONTROLLER_ROLE_NAME": config["controllerRoleName"],
            "AWS_ACCOUNT_ID": self.account,
            "IDEMPOTENCY_TTL_SECONDS": str(config.get("idempotencyTtlSeconds", 86400)),
            "METRICS_ENVIRONMENT": config.get("metricsEnvironment", "ir"),
            "LOG_LEVEL": config.get("logLevel", "INFO"),
            "IDEMPOTENCY_LEASE_SECONDS": str(config.get("idempotencyLeaseSeconds", 15)),
            "AUDIT_ENABLED": str(config.get("auditEnabled", True)).lower(),
            "AUDIT_RETENTION_DAYS": str(config.get("auditRetentionDays", 90)),
            "IR_PAGE_DEFAULT": str(config.get("pageDefault", 50)),
            "IR_PAGE_MAX": str(config.get("pageMax", 200)),
            "DICTIONARY_VERSION": str(config.get("dictionaryVersion", 1)),
            "ENDPOINT_TYPES": json.dumps(
                {str(name).upper(): int(value) for name, value in endpoint_types.items()}),
            "PAGINATION_KEY_ID": config.get("paginationKeyId", "k1"),
            "PAGINATION_SECRET": config.get("paginationSecret", ""),
            "DICTIONARY_CACHE_SECONDS": str(config.get("dictionaryCacheSeconds", 300)),
        }

        self.alerts_topic = sns.Topic(self, "IrAlerts", topic_name=f"{prefix}-alerts")
        # Alert email recipients are optional (client bundles may deploy
        # without an email subscription so no manual confirmation is needed).
        recipients = config.get("alertEmails") or []
        if config.get("alertEmail"):
            recipients = [*recipients, config["alertEmail"]]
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
            secret = config.get("paginationSecret")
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
                name.lower() in ("learn", "catalog", "codes", "review"),
            )
            # One config block feeds both the gateway throttle (api_stack) and
            # this bucket; the handler reads these two values.
            limits = config.get("rateLimits", {}).get(name.lower(), {})
            fn_env = {**common_env,
                      "RATE_LIMIT_ENABLED": str(rate_limit_enabled).lower(),
                      "RATE_LIMIT_LIMIT": str(limits.get("limit", 20)),
                      "RATE_LIMIT_BURST": str(limits.get("burst", 40)),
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
                architecture=ARCHITECTURE,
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

        catalog_role = read_role("Catalog")
        # The catalog lists manufacturers with their ids. The table is the id
        # registry only, so the read path may allocate a missing id (self-heal)
        # without gaining any access to codes or buttons.
        manufacturers_table.grant_read_data(catalog_role)
        manufacturers_table.grant(catalog_role,
                                  "dynamodb:PutItem", "dynamodb:UpdateItem")
        self.catalog_fn = make_fn("Catalog", "catalog.handler.handler", catalog_role)
        codes_role = read_role("Codes")
        # Codes resolves a manufacturer id to its name. The repair path writes
        # an id row for manufacturers registered before reverse rows existed,
        # so it needs the same narrow registry access as catalog.
        manufacturers_table.grant_read_data(codes_role)
        manufacturers_table.grant(codes_role,
                                  "dynamodb:PutItem", "dynamodb:UpdateItem")
        # POST /codes/download maps the signing certificate to its controller.
        codes_role.add_to_policy(iam.PolicyStatement(
            actions=["iot:ListPrincipalThings"],
            resources=["*"],  # does not support resource-level scoping
        ))
        # Download's pending fallback reads the caller's PENDING rows from the
        # transactional table (read-only).
        submissions_table.grant_read_data(codes_role)
        self.codes_fn = make_fn("Codes", "codes.handler.handler", codes_role)

        # ── learn role: submissions write; master is READ-ONLY (the
        # already-approved check and the transaction ConditionCheck). Learn
        # can never write a master code, even by a bug; only the review role
        # below can.
        write_role = iam.Role(self, "IrWriteRole",
                              assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
        codes_table.grant_read_data(write_role)
        submissions_table.grant_read_write_data(write_role)
        buttons_table.grant_read_data(write_role)
        # Learn resolves the final mapping's integer manufacturer id to its
        # canonical name via the registry, and repairs a missing reverse row.
        manufacturers_table.grant_read_data(write_role)
        manufacturers_table.grant(write_role, "dynamodb:PutItem")
        audit_table.grant_read_write_data(write_role)
        rate_limit_table.grant_read_write_data(write_role)
        idempotency_table.grant_read_write_data(write_role)

        secret_arn_action(write_role)
        grant_logging(write_role)
        grant_kms(write_role)
        self.learn_fn = make_fn("Learn", "learn.handler.handler", write_role,
                                timeout=10)

        # Controller verification needs live reads from IoT Core and the
        # subscription table; both are read-only and scoped as tightly as the
        # APIs allow.
        subscriptions_table = _import_subscriptions(self, config)
        if subscriptions_table is not None:
            subscriptions_table.grant_read_data(write_role)

        # App-invoked learns verify device ownership against the platform's
        # device tables (read-only; the tables are platform-owned).
        device_tables = [name for name in (
            config.get("deviceDataTable", "digilux_device_data"),
            config.get("deviceInventoryTable", "digilux_device_inventory")) if name]
        write_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:Query",
                     "dynamodb:DescribeTable"],
            resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/{name}"
                       for name in device_tables]
                      + [f"arn:aws:dynamodb:{self.region}:{self.account}:table/{name}/index/*"
                         for name in device_tables],
        ))
        write_role.add_to_policy(iam.PolicyStatement(
            actions=["iot:DescribeThing", "iot:ListThingPrincipals",
                     "iot:DescribeCertificate", "iot:ListAttachedPolicies"],
            resources=["*"],  # IoT read APIs do not support resource scoping
        ))

        # The learn path maps the signing certificate to its controller.
        write_role.add_to_policy(iam.PolicyStatement(
            actions=["iot:ListPrincipalThings"],
            resources=["*"],  # does not support resource-level scoping
        ))

        # ── review role: the only writer of the master table ──────────────
        review_role = iam.Role(self, "ReviewRole",
                               assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
        codes_table.grant_read_write_data(review_role)
        submissions_table.grant_read_write_data(review_role)
        # Approving a code into the master can be the first sighting of a
        # manufacturer; the id is allocated here.
        manufacturers_table.grant_read_write_data(review_role)
        # Approval can add a button, an alias or a device type to the
        # dictionary: read, put and update only (never delete).
        buttons_table.grant_read_data(review_role)
        buttons_table.grant(review_role, "dynamodb:PutItem", "dynamodb:UpdateItem")
        audit_table.grant_read_write_data(review_role)
        rate_limit_table.grant_read_write_data(review_role)
        secret_arn_action(review_role)
        grant_logging(review_role)
        grant_kms(review_role)
        # The review page shows friendly submitter labels (email by default)
        # instead of raw Cognito sub UUIDs. Read-only, scoped to the shared pool.
        review_env = {}
        if config.get("cognitoUserPoolId"):
            review_env = {
                "COGNITO_USER_POOL_ID": config["cognitoUserPoolId"],
                "USER_LABEL_ATTRIBUTE": config.get("userLabelAttribute", "email"),
            }
            review_role.add_to_policy(iam.PolicyStatement(
                actions=["cognito-idp:AdminGetUser"],
                resources=[f"arn:aws:cognito-idp:{self.region}:{self.account}:"
                           f"userpool/{config['cognitoUserPoolId']}"],
            ))
        self.review_fn = make_fn("Review", "review.handler.handler", review_role,
                                 env=review_env)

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
