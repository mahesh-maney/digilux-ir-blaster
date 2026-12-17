"""IR REST API — dedicated REST API sharing the platform's Cognito user pool.

Why a dedicated API rather than new routes on ds6nxf8ac5:
    That API and its stage are owned by a CloudFormation stack whose source is
    not in this repo. Importing it into CDK and adding routes would create a
    new Deployment, silently dropping every live route CDK does not know about.
    A dedicated API gives identical authentication at zero risk to the platform
    API, and is a single-file change if the team later decides to merge it.

Two kinds of caller, one authorizer per route:

  app         GET catalog + GET /codes. COGNITO_USER_POOLS on the platform
              pool; any signed-in user may read. The method declares OAuth
              scopes, so API Gateway validates the caller's Cognito *access*
              token (the platform's existing scopes), never the ID token.
  reviewer    GET/POST /submissions… on the same authorizer; the Lambda
              admits only the platform's existing reviewer group ("admin").
              Writes require the write scope.
  page        GET /review: the review web page, read from the private
              ReviewUiStack bucket by an API role. No authorizer: the page is
              static and holds no data; every call it makes is authorized.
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
    aws_s3 as s3,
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
        review_ui_bucket: s3.IBucket | None = None,
        review_ui_key: str = "review/index.html",
        docs_key: str = "docs/index.html",
        docs_redirect_key: str = "docs/oauth2-redirect.html",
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
                        throttling_rate_limit=config.get("rateLimits", {}).get(
                            "learn", {}).get("limit", 10),
                        throttling_burst_limit=config.get("rateLimits", {}).get(
                            "learn", {}).get("burst", 20),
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

        # Token type is chosen by API Gateway per method: with OAuth scopes
        # declared it validates an access token and its `scope` claim; with no
        # scopes it would validate an ID token. These are the platform's
        # existing resource-server scopes, so the shared pool and the app's
        # sign-in need no change. Matching is "any of", so each method lists
        # exactly the one scope it needs.
        auth_kwargs = dict(
            authorization_type=apigw.AuthorizationType.COGNITO,
            authorizer=authorizer,
            authorization_scopes=[config.get("readScope", "smarthome_server/read")],
        )
        write_kwargs = dict(
            authorization_type=apigw.AuthorizationType.COGNITO,
            authorizer=authorizer,
            authorization_scopes=[config.get("writeScope", "smarthome_server/write")],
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
        submission.add_resource("approve").add_method("POST", review_integration, **write_kwargs)
        submission.add_resource("reject").add_method("POST", review_integration, **write_kwargs)
        # A static segment outranks {submission_id}, so /submissions/bulk
        # never reaches the per-submission routes.
        submissions.add_resource("bulk").add_method("POST", review_integration, **write_kwargs)

        # ── the review web page (private S3, same origin as the API) ───────
        if review_ui_bucket is not None:
            self._review_page(review_ui_bucket, review_ui_key)
            self._docs_page(review_ui_bucket, docs_key, docs_redirect_key)

        # ── app learn/download (Cognito access token) ─────────────────────
        # The Flutter app invokes both; the controller role below is retained
        # for device credentials but no longer authorizes these routes.
        download = codes.add_resource("download").add_method(
            "POST", codes_integration, **write_kwargs)
        learn = codes.add_resource("learn").add_method(
            "POST", apigw.LambdaIntegration(learn_fn, proxy=True), **write_kwargs)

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

        CfnOutput(self, "ReviewPageUrl", value=f"{self.rest_api.url}review",
                  description="Review web page (HTTPS, served from the private S3 bucket)")
        CfnOutput(self, "ControllerRoleAliasName", value=config["controllerRoleAlias"],
                  description="Role alias controllers request credentials for")
        CfnOutput(self, "ControllerRoleAliasArn", value=role_alias.attr_role_alias_arn,
                  description="Grant iot:AssumeRoleWithCertificate on this in the device IoT policy")

    def _review_page(self, bucket: s3.IBucket, key: str) -> None:
        """GET /review -> the page object, read with a role that can read only it.

        Content-Type and the Content-Security-Policy come from the object itself
        (its content type and `x-amz-meta-csp`): a policy contains single quotes,
        which an API Gateway static header value cannot carry.
        """
        role = iam.Role(
            self, "ReviewPageReadRole",
            assumed_by=iam.ServicePrincipal("apigateway.amazonaws.com"),
            description="IR API: read the review page from its private bucket",
        )
        bucket.grant_read(role, key)

        headers = {
            "Content-Type": "integration.response.header.Content-Type",
            "Cache-Control": "'no-cache'",
            "Content-Security-Policy": "integration.response.header.x-amz-meta-csp",
            "X-Content-Type-Options": "'nosniff'",
            "X-Frame-Options": "'DENY'",
            "Referrer-Policy": "'no-referrer'",
            "Strict-Transport-Security": "'max-age=31536000'",
        }
        integration = apigw.AwsIntegration(
            service="s3",
            integration_http_method="GET",
            path=f"{bucket.bucket_name}/{key}",
            options=apigw.IntegrationOptions(
                credentials_role=role,
                integration_responses=[
                    apigw.IntegrationResponse(
                        status_code="200",
                        response_parameters={f"method.response.header.{k}": v
                                             for k, v in headers.items()},
                    ),
                    apigw.IntegrationResponse(
                        status_code="404", selection_pattern=r"4\d{2}",
                        response_templates={"application/json": '{"message":"Not found"}'},
                    ),
                    apigw.IntegrationResponse(
                        status_code="502", selection_pattern=r"5\d{2}",
                        response_templates={"application/json": '{"message":"Page unavailable"}'},
                    ),
                ],
            ),
        )
        self.rest_api.root.add_resource("review").add_method(
            "GET", integration,
            authorization_type=apigw.AuthorizationType.NONE,
            method_responses=[
                apigw.MethodResponse(status_code="200", response_parameters={
                    f"method.response.header.{k}": True for k in headers}),
                apigw.MethodResponse(status_code="404"),
                apigw.MethodResponse(status_code="502"),
            ],
        )

    def _docs_page(self, bucket: s3.IBucket, key: str, redirect_key: str) -> None:
        """GET /docs -> the Swagger UI page, read from the same private bucket."""
        role = iam.Role(
            self, "DocsPageReadRole",
            assumed_by=iam.ServicePrincipal("apigateway.amazonaws.com"),
            description="IR API: read the API docs page from its private bucket",
        )
        bucket.grant_read(role, key)
        bucket.grant_read(role, redirect_key)
        headers = {
            "Content-Type": "integration.response.header.Content-Type",
            "Cache-Control": "'no-cache'",
            "Content-Security-Policy": "integration.response.header.x-amz-meta-csp",
            "X-Content-Type-Options": "'nosniff'",
            "X-Frame-Options": "'DENY'",
            "Referrer-Policy": "'no-referrer'",
            "Strict-Transport-Security": "'max-age=31536000'",
        }
        integration = apigw.AwsIntegration(
            service="s3",
            integration_http_method="GET",
            path=f"{bucket.bucket_name}/{key}",
            options=apigw.IntegrationOptions(
                credentials_role=role,
                integration_responses=[
                    apigw.IntegrationResponse(
                        status_code="200",
                        response_parameters={f"method.response.header.{k}": v
                                             for k, v in headers.items()},
                    ),
                    apigw.IntegrationResponse(
                        status_code="404", selection_pattern=r"4\d{2}",
                        response_templates={"application/json": '{"message":"Not found"}'},
                    ),
                    apigw.IntegrationResponse(
                        status_code="502", selection_pattern=r"5\d{2}",
                        response_templates={"application/json": '{"message":"Page unavailable"}'},
                    ),
                ],
            ),
        )
        docs_resource = self.rest_api.root.add_resource("docs")
        docs_resource.add_method(
            "GET", integration,
            authorization_type=apigw.AuthorizationType.NONE,
            method_responses=[
                apigw.MethodResponse(status_code="200", response_parameters={
                    f"method.response.header.{k}": True for k in headers}),
                apigw.MethodResponse(status_code="404"),
                apigw.MethodResponse(status_code="502"),
            ],
        )
        redirect_integration = apigw.AwsIntegration(
            service="s3",
            integration_http_method="GET",
            path=f"{bucket.bucket_name}/{redirect_key}",
            options=apigw.IntegrationOptions(
                credentials_role=role,
                integration_responses=[
                    apigw.IntegrationResponse(
                        status_code="200",
                        response_parameters={f"method.response.header.{k}": v
                                             for k, v in headers.items()},
                    ),
                    apigw.IntegrationResponse(
                        status_code="404", selection_pattern=r"4\d{2}",
                        response_templates={"application/json": '{"message":"Not found"}'},
                    ),
                    apigw.IntegrationResponse(
                        status_code="502", selection_pattern=r"5\d{2}",
                        response_templates={"application/json": '{"message":"Page unavailable"}'},
                    ),
                ],
            ),
        )
        docs_resource.add_resource("oauth2-redirect.html").add_method(
            "GET", redirect_integration,
            authorization_type=apigw.AuthorizationType.NONE,
            method_responses=[
                apigw.MethodResponse(status_code="200", response_parameters={
                    f"method.response.header.{k}": True for k in headers}),
                apigw.MethodResponse(status_code="404"),
                apigw.MethodResponse(status_code="502"),
            ],
        )
        CfnOutput(self, "ApiDocsUrl", value=f"{self.rest_api.url}docs",
                  description="Swagger UI for the IR API")
