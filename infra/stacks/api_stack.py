"""IR REST API — dedicated REST API sharing the platform's Cognito user pool.

Why a dedicated API rather than new routes on ds6nxf8ac5:
    That API and its stage are owned by a CloudFormation stack whose source is
    not in this repo. Importing it into CDK and adding routes would create a
    new Deployment, silently dropping every live route CDK does not know about.
    A dedicated API gives identical authentication at zero risk to the platform
    API, and is a single-file change if the team later decides to merge it.

Two kinds of caller, one authorizer per route:

  app         GET catalog + GET /codes. COGNITO_USER_POOLS on the platform
              pool; any signed-in user may read.
  reviewer    GET/POST /submissions… on the same authorizer; the Lambda
              admits only the platform's existing reviewer group ("admin").
  controller  POST /codes/learn + POST /codes/download. AWS_IAM: the
              controller trades its X.509 certificate for short-lived
              credentials at the IoT credentials provider (role alias below)
              and signs the request. Only the IR controller role may invoke
              these two routes, and it may invoke nothing else. The Lambda then
              proves which controller's certificate it was
              (lambda/ir_shared/controller_auth.py).

Throttling: stage-level baseline plus a tighter per-method limit on learn.
"""
from aws_cdk import (
    CfnOutput,
    Duration,
    Stack,
    aws_apigateway as apigw,
    aws_cognito as cognito,
    aws_iam as iam,
    aws_iot as iot,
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
        review_fn: lambda_.Function,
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

        # ── codes: retrieval for the app (GET) ────────────────────────────
        codes = ir.add_resource("codes")
        codes_integration = apigw.LambdaIntegration(codes_fn, proxy=True)
        codes.add_method("GET", codes_integration, **auth_kwargs)

        # ── review of learned codes (reviewer group, checked in the Lambda) ─
        review_integration = apigw.LambdaIntegration(review_fn, proxy=True)
        submissions = ir.add_resource("submissions")
        submissions.add_method("GET", review_integration, **auth_kwargs)
        submission = submissions.add_resource("{submission_id}")
        submission.add_method("GET", review_integration, **auth_kwargs)
        submission.add_resource("approve").add_method("POST", review_integration, **auth_kwargs)
        submission.add_resource("reject").add_method("POST", review_integration, **auth_kwargs)

        # ── controller routes (AWS signature) ─────────────────────────────
        controller_auth = dict(authorization_type=apigw.AuthorizationType.IAM)
        download = codes.add_resource("download").add_method(
            "POST", codes_integration, **controller_auth)
        learn = codes.add_resource("learn").add_method(
            "POST", apigw.LambdaIntegration(learn_fn, proxy=True), **controller_auth)

        # The role the IoT credentials provider assumes for a controller. It
        # can invoke the two controller routes and nothing else; the Lambda
        # handlers refuse any other signer by role name.
        duration = int(config.get("controllerCredentialSeconds", 3600))
        controller_role = iam.Role(
            self, "ControllerRole",
            role_name=config["controllerRoleName"],
            assumed_by=iam.ServicePrincipal("credentials.iot.amazonaws.com"),
            max_session_duration=Duration.seconds(max(duration, 3600)),
            description="IR controllers: AWS IoT credentials provider -> IR controller routes",
        )
        controller_role.add_to_policy(iam.PolicyStatement(
            actions=["execute-api:Invoke"],
            resources=[download.method_arn, learn.method_arn],
        ))
        role_alias = iot.CfnRoleAlias(
            self, "ControllerRoleAlias",
            role_alias=config["controllerRoleAlias"],
            role_arn=controller_role.role_arn,
            credential_duration_seconds=duration,
        )

        CfnOutput(self, "ControllerRoleAliasName", value=config["controllerRoleAlias"],
                  description="Role alias controllers request credentials for")
        CfnOutput(self, "ControllerRoleAliasArn", value=role_alias.attr_role_alias_arn,
                  description="Grant iot:AssumeRoleWithCertificate on this in the device IoT policy")
