"""IR REST API — dedicated REST API sharing the platform's Cognito user pool.

Why a dedicated API rather than new routes on ds6nxf8ac5:
    That API and its stage are owned by a CloudFormation stack whose source is
    not in this repo. Importing it into CDK and adding routes would create a
    new Deployment, silently dropping every live route CDK does not know about.
    A dedicated API gives identical authentication at zero risk to the platform
    API, and is a single-file change if the team later decides to merge it.

Auth: COGNITO_USER_POOLS on the same Cognito user pool the platform routes use.
Application-level authorization (role -> permission) is enforced inside the
handler middleware, not only at the gateway.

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
        learn_fn: lambda_.Function,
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
                method_options={
                    "/api/v1/ir/codes/learn/POST": apigw.MethodDeploymentOptions(
                        throttling_rate_limit=config.get("learnRateLimit", 10),
                        throttling_burst_limit=config.get("learnBurstLimit", 20),
                    ),
                },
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

        # ── codes: download (POST) and retrieval (GET) ────────────────────
        codes = ir.add_resource("codes")
        codes_integration = apigw.LambdaIntegration(codes_fn, proxy=True)
        codes.add_method("GET", codes_integration, **auth_kwargs)

        download = codes.add_resource("download")
        download.add_method("POST", codes_integration, **auth_kwargs)

        # ── learn (write, tighter throttle) ───────────────────────────────
        learn = codes.add_resource("learn")
        # Per-method throttling is only available on MethodOptions in newer
        # CDK releases; stage-level throttling is applied in StageOptions above.
        learn.add_method(
            "POST",
            apigw.LambdaIntegration(learn_fn, proxy=True),
            **auth_kwargs,
        )
