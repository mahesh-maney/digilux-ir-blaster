"""DynamoDB storage for the IR code repository and its operational tables.

Tables
------
{dp}-buttons
    Engineering-owned dictionary. PK=button_id, operation_id immutable.
    Bootstrapped once from lambda/ir_shared/button_dictionary.py.

{dp}-codes
    Code items    PK catalog_key = "<MANUFACTURER>#<DEVICE_TYPE>#<MODEL>", SK "BUTTON#<ID>"
    Catalog items PK "~CATALOG~#..." (markers written on first insert)
    One key space, no GSI, no Scans: every access pattern is a Query.

{dp}-manufacturers
    Manufacturer registry: PK "~REGISTRY~", SK "M#<NAME>" with a stable
    `manufacturer_id`; SK "~NEXT-ID~" is the allocation counter. Ids are
    allocated once and never reused (gaps are possible; not reused).

{dp}-submissions
    Learned codes awaiting review. PK submission_id (hash of model + button +
    user_id); GSI status-index (review_status, queued_at) lists a status
    without a Scan; GSI user-index (user_id, catalog_key) finds one user's
    PENDING rows for a model (download fallback). Learn writes only here; an
    approval copies the code into {dp}-codes and deletes the row. TTL per
    final status (REJECTED) from config `submissionRetentionDays`.

{dp}-conflicts
    Durable audit of rejected conflicting uploads; streams feed the RED ALERT.

{dp}-audit
    Security and business audit trail, 90-day TTL, separate from app logs.
    PK record_type (SECURITY | BUSINESS).

{dp}-ratelimit
    Per-identity fixed-window counters, short TTL, self-cleaning.

{dp}-idempotency
    Durable Idempotency-Key records: payload fingerprint + original outcome.
    24h TTL. Keyed by principal+route, sort key hashed from the raw key.
"""
from aws_cdk import (
    RemovalPolicy,
    Stack,
    aws_dynamodb as dynamodb,
    aws_kms as kms,
)
from constructs import Construct


def _retained_pitr():
    return dynamodb.PointInTimeRecoverySpecification(
        point_in_time_recovery_enabled=True
    )


class StorageStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, config: dict, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = config["namePrefix"]

        # INF-09: a dedicated customer-managed key for this subsystem. The
        # platform's Foundation key belongs to another stack and is shared by
        # unrelated workloads; a dedicated key keeps the blast radius and the
        # rotation policy local to IR.
        self.key = kms.Key(
            self,
            "IrDataKey",
            alias=f"alias/{prefix}-data",
            description="IR code repository, audit and idempotency data",
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        encryption = dynamodb.TableEncryption.CUSTOMER_MANAGED
        enc_kwargs = {"encryption": encryption, "encryption_key": self.key}

        self.buttons = dynamodb.Table(
            self,
            "IrButtons",
            table_name=f"{prefix}-buttons",
            partition_key=dynamodb.Attribute(name="button_id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=_retained_pitr(),
            **enc_kwargs,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # Manufacturer registry. The id is a stable handle for the app; the
        # canonical name stays the key segment in the codes table, so nothing
        # about stored codes depends on this table.
        self.manufacturers = dynamodb.Table(
            self,
            "IrManufacturers",
            table_name=f"{prefix}-manufacturers",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=_retained_pitr(),
            **enc_kwargs,
            removal_policy=RemovalPolicy.RETAIN,
        )

        self.codes = dynamodb.Table(
            self,
            "IrCodes",
            table_name=f"{prefix}-codes",
            partition_key=dynamodb.Attribute(name="catalog_key", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=_retained_pitr(),
            **enc_kwargs,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # Review queue. Learn writes here and never to the codes table; only
        # an approval moves a code into the master. PITR on: these rows are the
        # history of who submitted and who approved each master code.
        self.submissions = dynamodb.Table(
            self,
            "IrSubmissions",
            table_name=f"{prefix}-submissions",
            partition_key=dynamodb.Attribute(name="submission_id", type=dynamodb.AttributeType.STRING),
            time_to_live_attribute="expires_at",
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=_retained_pitr(),
            **enc_kwargs,
            removal_policy=RemovalPolicy.RETAIN,
        )
        self.submissions.add_global_secondary_index(
            index_name="status-index",
            partition_key=dynamodb.Attribute(name="review_status", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="queued_at", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.ALL,
        )
        self.submissions.add_global_secondary_index(
            index_name="user-index",
            partition_key=dynamodb.Attribute(name="user_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="catalog_key", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        self.conflicts = dynamodb.Table(
            self,
            "IrConflicts",
            table_name=f"{prefix}-conflicts",
            partition_key=dynamodb.Attribute(name="conflict_id", type=dynamodb.AttributeType.STRING),
            # No sort key: conflict_id is the identity. A time-based sort key
            # would let a retry of the same conflict create a second row.
            stream=dynamodb.StreamViewType.NEW_IMAGE,
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=_retained_pitr(),
            **enc_kwargs,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # Audit trail. TTL bounds retention without a cleanup job.
        self.audit = dynamodb.Table(
            self,
            "IrAudit",
            table_name=f"{prefix}-audit",
            partition_key=dynamodb.Attribute(name="record_type", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            time_to_live_attribute="expires_at",
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            **enc_kwargs,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # Idempotency-Key records (claim -> outcome). TTL bounds retention to
        # the replay window; without it the table grows by one item per request.
        self.idempotency = dynamodb.Table(
            self,
            "IrIdempotency",
            table_name=f"{prefix}-idempotency",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            time_to_live_attribute="expires_at",
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=_retained_pitr(),
            **enc_kwargs,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # Rate limiter buckets. TTL is required, not optional: without it the
        # table grows unbounded with one item per identity per window.
        self.rate_limit = dynamodb.Table(
            self,
            "IrRateLimit",
            table_name=f"{prefix}-ratelimit",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            time_to_live_attribute="expires_at",
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            **enc_kwargs,
            removal_policy=RemovalPolicy.DESTROY,
        )
