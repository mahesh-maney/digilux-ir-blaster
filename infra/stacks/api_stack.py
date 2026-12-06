"""IR REST API — dedicated REST API sharing the platform's Cognito user pool.

Why a dedicated API rather than new routes on ds6nxf8ac5:
    That API and its stage are owned by a CloudFormation stack whose source is
    not in this repo. Importing it into CDK and adding routes would create a
    new Deployment, silently dropping every live route CDK does not know about.
    A dedicated API gives identical authentication at zero risk to the platform
    API, and is a single-file change if the team later decides to merge it.

Who calls it: the mobile app, on behalf of a signed-in person. Auth is
COGNITO_USER_POOLS on the platform pool; any signed-in user may read. IR uses
no Cognito groups.

Controllers do NOT use this API. They authenticate with their X.509
certificate and use MQTT (controllers/{id}/ir/{learn|codes}/request), handled
by the device Lambda — see stacks/lambda_stack.py.

Throttling: stage-level baseline plus per-method overrides for the write path
(learn is deliberately tighter than read).
"""
from aws_cdk import (
    Stack,
    aws_apigateway as apigw,
    aws_cognito as cognito,
    aws_lambda as lambda_,
)
from constructs import Construct


class ApiStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        config: dict,
        catalog_fn: lambda_.Function,
        codes_fn: lambda_.Function,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = config["namePrefix"]

        self.rest_api = apigw.RestApi(
            self,
            "IrApi",
            rest_api_name=f"{prefix}-api",
            description="Digilux IR code repository API",
            endpoint_types=[apigw.EndpointType.REGIONAL],
            deploy_options=apigw.StageOptions(
                stage_name=config.get("apiStageName", "dev"),
                throttling_rate_limit=config.get("readRateLimit", 20),
                throttling_burst_limit=config.get("readBurstLimit", 40),
                # Account-level method logging is deliberately NOT enabled here.
                # AWS::ApiGateway::Account is an ACCOUNT-WIDE singleton already
                # owned by the OTA stack (digiluxtest-ota-api-...CloudWatchRole).
                # Declaring it would overwrite the platform's setting, and a
                # rollback would not restore it. Metrics and X-Ray tracing are
                # per-stage and safe; detailed access logs are not.
                metrics_enabled=True,
                tracing_enabled=True,
            ),
            # RestApi defaults cloudWatchRole to True, which synthesises an
            # account-wide AWS::ApiGateway::Account. It must be OFF.
            cloud_watch_role=False,
        )

        authorizer = apigw.CognitoUserPoolsAuthorizer(
            self,
            "IrAuthorizer",
            cognito_user_pools=[
                cognito.UserPool.from_user_pool_id(
                    self, "IrUserPool", config["cognitoUserPoolId"]
                )
            ],
            authorizer_name=f"{prefix}-cognito-authorizer",
            identity_source="method.request.header.Authorization",
        )

        auth_kwargs = dict(
            authorization_type=apigw.AuthorizationType.COGNITO,
            authorizer=authorizer,
        )

        v1 = self.rest_api.root.add_resource("api").add_resource("v1")
        ir = v1.add_resource("ir")

        # ── catalog reads ──────────────────────────────────────────────────
        catalog_integration = apigw.LambdaIntegration(catalog_fn, proxy=True)
        for name in ("manufacturers", "device-types", "models", "buttons"):
            ir.add_resource(name).add_method(
                "GET", catalog_integration, **auth_kwargs
            )

        # ── codes: retrieval for the app (GET) ────────────────────────────
        # Bulk download and learning are controller operations over MQTT.
        codes = ir.add_resource("codes")
        codes_integration = apigw.LambdaIntegration(codes_fn, proxy=True)
        codes.add_method("GET", codes_integration, **auth_kwargs)
