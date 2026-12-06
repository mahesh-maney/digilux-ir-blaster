"""DynamoDB storage for the IR code repository and the controlled dictionary.

Tables
------
{dp}-buttons
    Engineering-owned dictionary. PK=button_id, operation_id is immutable.
    Bootstrapped once from lambda/ir_shared/button_dictionary.py.

{dp}-codes
    Code items    PK catalog_key = "<MANUFACTURER>#<DEVICE_TYPE>#<MODEL>", SK "BUTTON#<ID>"
    Catalog items PK "~CATALOG~#..." (markers written on first insert)
    One key space, no GSI, no Scans: every access pattern is a Query.

{dp}-conflicts
    Durable audit of rejected conflicting uploads; streams feed the RED ALERT.
"""
from aws_cdk import (
    RemovalPolicy,
    Stack,
    aws_dynamodb as dynamodb,
)
from constructs import Construct


class StorageStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, config: dict, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = config["namePrefix"]

        self.buttons = dynamodb.Table(
            self,
            "IrButtons",
            table_name=f"{prefix}-buttons",
            partition_key=dynamodb.Attribute(
                name="button_id", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            removal_policy=RemovalPolicy.RETAIN,
        )

        self.codes = dynamodb.Table(
            self,
            "IrCodes",
            table_name=f"{prefix}-codes",
            partition_key=dynamodb.Attribute(
                name="catalog_key", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            removal_policy=RemovalPolicy.RETAIN,
        )

        self.conflicts = dynamodb.Table(
            self,
            "IrConflicts",
            table_name=f"{prefix}-conflicts",
            partition_key=dynamodb.Attribute(
                name="conflict_id", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="detected_at", type=dynamodb.AttributeType.STRING
            ),
            stream=dynamodb.StreamViewType.NEW_IMAGE,
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            removal_policy=RemovalPolicy.RETAIN,
        )
