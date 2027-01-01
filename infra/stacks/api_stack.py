"""IR REST API — dedicated REST API sharing the platform's Cognito user pool.

Why a dedicated API rather than new routes on ds6nxf8ac5:
    That API and its stage are live, shared, and not managed by CloudFormation
    or this repo. A dedicated API gives identical authentication at zero risk
    to the platform API.

Platform custom domain:
    `iot.digilux.co.in` is a Regional custom domain whose `smarthome` base
    path maps to the platform API ds6nxf8ac5 (stage `smarthome`). When the
    optional `platformApi` config block is present, this stack also adds the
    same `/api/v1/ir/*` routes to that API (new resources/methods/authorizer
    only — no existing platform route is modified) and creates a new
    deployment on the platform stage, so the routes are reachable at
    `https://iot.digilux.co.in/smarthome/api/v1/ir/...`. The dedicated API
    remains the primary API for /review and /docs and the execute-api URL.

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

Throttling: stage-level baseline plus a tighter per-method limit on learn.
"""
import hashlib
import json

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_apigateway as apigw,
    aws_certificatemanager as acm,
    aws_cognito as cognito,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_s3 as s3,
)
from constructs import Construct

from stacks.features import (
    platform_base_path,
    resolve_features,
    review_ui_public,
    review_ui_public_origin,
    review_ui_public_url,
    split_admin_pool,
)


# Only the routes the review page calls are reachable cross-origin from the
# public S3 page, and only from that single bucket origin.
CORS_REVIEW_PATHS = frozenset({
    "/api/v1/ir/manufacturers",
    "/api/v1/ir/buttons",
    "/api/v1/ir/admin/manufacturers",
    "/api/v1/ir/admin/buttons",
    "/api/v1/ir/submissions",
    "/api/v1/ir/submissions/bulk",
    "/api/v1/ir/submissions/{submission_id}",
    "/api/v1/ir/submissions/{submission_id}/approve",
    "/api/v1/ir/submissions/{submission_id}/reject",
    "/api/v1/ir/stats",
})


def _cors_preflight(resource, origin: str) -> None:
    """OPTIONS preflight for a review route called by the public S3 page."""
    resource.add_cors_preflight(
        allow_origins=[origin],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key",
                       "X-Request-Id"],
    )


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
        review_fn: lambda_.Function | None = None,
        review_ui_bucket: s3.IBucket | None = None,
        review_ui_key: str = "review/index.html",
        docs_key: str = "docs/index.html",
        docs_redirect_key: str = "docs/oauth2-redirect.html",
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = config["namePrefix"]
        features = resolve_features(config)

        self.rest_api = apigw.RestApi(
            self,
            "IrApi",
            rest_api_name=f"{prefix}-api",
            description=config.get("apiDescription")
                        or f"IR code repository API ({prefix})",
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
                metrics_enabled=features["metrics"],
                tracing_enabled=features["metrics"],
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

        # Public review page (reviewUiPublic): the page is served from the
        # client's S3 bucket, so the browser calls this API cross-origin. The
        # header is added to Lambda responses by middleware; authorizer 4xx/5xx
        # responses generated by API Gateway need the same header here.
        cors_origin = review_ui_public_origin(config)
        if cors_origin:
            for name, response_type in (
                ("CorsDefault4xx", apigw.ResponseType.DEFAULT_4_XX),
                ("CorsDefault5xx", apigw.ResponseType.DEFAULT_5_XX),
                ("CorsUnauthorized", apigw.ResponseType.UNAUTHORIZED),
                ("CorsAccessDenied", apigw.ResponseType.ACCESS_DENIED),
                ("CorsExpiredToken", apigw.ResponseType.EXPIRED_TOKEN),
                ("CorsMissingToken", apigw.ResponseType.MISSING_AUTHENTICATION_TOKEN),
            ):
                self.rest_api.add_gateway_response(
                    name, type=response_type,
                    response_headers={
                        "Access-Control-Allow-Origin": f"'{cors_origin}'"})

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

        # Split-pool mode (`cognitoAdminPoolId`): reviewers live in a separate
        # Cognito pool, so the review page's routes get their own authorizer.
        # A REST Cognito authorizer trusts one pool, so app routes keep the
        # app-pool authorizer and admin tokens are accepted only on the
        # review routes and the admin-only catalog reads.
        admin_authorizer = None
        if split_admin_pool(config):
            admin_authorizer = apigw.CognitoUserPoolsAuthorizer(
                self,
                "IrAdminAuthorizer",
                cognito_user_pools=[
                    cognito.UserPool.from_user_pool_id(
                        self, "IrAdminUserPool", config["cognitoAdminPoolId"].strip()
                    )
                ],
                authorizer_name=f"{prefix}-admin-authorizer",
                identity_source="method.request.header.Authorization",
            )

        v1 = self.rest_api.root.add_resource("api").add_resource("v1")
        routes = self._ir_route_tree(
            v1,
            authorizer=authorizer,
            admin_authorizer=admin_authorizer,
            catalog_fn=catalog_fn,
            codes_fn=codes_fn,
            learn_fn=learn_fn,
            review_fn=review_fn,
            read_scope=config.get("readScope", "smarthome_server/read"),
            write_scope=config.get("writeScope", "smarthome_server/write"),
            cors_origin=cors_origin,
        )
        download, learn = routes["download"], routes["learn"]
        # Review dashboard aggregates live on the dedicated IR API only (the
        # review page is served by it); the shared platform mirror is unchanged.
        if features["review"] and routes.get("review_integration") is not None:
            stats = routes["ir"].add_resource("stats")
            stats.add_method(
                "GET", routes["review_integration"],
                authorization_type=apigw.AuthorizationType.COGNITO,
                authorizer=admin_authorizer or authorizer,
                authorization_scopes=[config.get("readScope", "smarthome_server/read")],
            )
            if cors_origin and stats.path in CORS_REVIEW_PATHS:
                _cors_preflight(stats, cors_origin)

        # ── the review web page / docs page (private S3, same origin) ─────
        # `reviewUiPublic` hosts the review page in an external public S3
        # bucket instead; it is uploaded by the deploy script, not served here.
        public_review_page = bool(review_ui_public(config))
        if review_ui_bucket is not None and features["review"] and not public_review_page:
            self._review_page(review_ui_bucket, review_ui_key)
        if review_ui_bucket is not None and features["docs"]:
            self._docs_page(review_ui_bucket, docs_key, docs_redirect_key)

        platform = config.get("platformApi")
        if platform:
            self._platform_routes(
                platform, config,
                catalog_fn=catalog_fn, codes_fn=codes_fn,
                learn_fn=learn_fn, review_fn=review_fn,
            )
            base_path = platform_base_path(platform)
            CfnOutput(
                self, "PlatformApiBaseUrl",
                value=(f"https://{platform['domainName']}"
                       + (f"/{base_path}" if base_path else "")
                       + "/api/v1/ir"),
                description="IR API on the platform custom domain (same routes)",
            )

        review_domain = config.get("reviewDomain")
        if review_domain and (features["review"] or features["docs"]):
            certificate = acm.Certificate.from_certificate_arn(
                self, "ReviewDomainCertificate",
                review_domain["certificateArn"],
            )
            domain = apigw.DomainName(
                self, "ReviewDomain",
                domain_name=review_domain["domainName"],
                certificate=certificate,
                endpoint_type=apigw.EndpointType.REGIONAL,
                security_policy=apigw.SecurityPolicy.TLS_1_2,
            )
            # Root mapping to this stage: /review, /docs and /api/v1/ir/* all
            # resolve on the custom domain (the review page derives its API
            # base from its own path, so /review calls /api/v1/ir same-origin).
            domain.add_base_path_mapping(self.rest_api, stage=self.rest_api.deployment_stage)
            CfnOutput(
                self, "ReviewDomainTarget",
                value=domain.node.default_child.attr_regional_domain_name,
                description="DNS target (CNAME) for the review custom domain",
            )
            if features["review"]:
                CfnOutput(
                    self, "CustomReviewPageUrl",
                    value=f"https://{review_domain['domainName']}/review",
                    description="Review web page on the custom domain",
                )
            if features["docs"]:
                CfnOutput(
                    self, "CustomApiDocsUrl",
                    value=f"https://{review_domain['domainName']}/docs",
                    description="Swagger UI on the custom domain",
                )

        # Stable API base URL used by the deployer for smoke checks/outputs.
        CfnOutput(self, "ApiBaseUrl", value=self.rest_api.url,
                  description="IR API base URL (authenticated /api/v1/ir routes)")
        if features["review"]:
            CfnOutput(self, "ReviewPageUrl",
                      value=(review_ui_public_url(config)
                             or f"{self.rest_api.url}review"),
                      description="Review web page URL")

    def _ir_route_tree(self, v1, *, authorizer, catalog_fn, codes_fn,
                       learn_fn, review_fn, read_scope, write_scope,
                       cors_origin=None, admin_authorizer=None):
        """Add the /api/v1/ir routes under `v1`; return the created constructs.

        Used for both the dedicated IR API and the platform API mirror, so the
        two route trees can never drift apart.

        Token type is chosen by API Gateway per method: with OAuth scopes
        declared it validates an access token and its `scope` claim; with no
        scopes it would validate an ID token. These are the platform's
        existing resource-server scopes, so the shared pool and the app's
        sign-in need no change. Matching is "any of", so each method lists
        exactly the one scope it needs.
        """
        auth_kwargs = dict(
            authorization_type=apigw.AuthorizationType.COGNITO,
            authorizer=authorizer,
            authorization_scopes=[read_scope],
        )
        write_kwargs = dict(
            authorization_type=apigw.AuthorizationType.COGNITO,
            authorizer=authorizer,
            authorization_scopes=[write_scope],
        )
        # Review routes use the admin-pool authorizer in split-pool mode; in
        # single-pool mode (Digilux dev) they keep the app-pool authorizer.
        review_authorizer = admin_authorizer or authorizer
        review_auth_kwargs = dict(auth_kwargs, authorizer=review_authorizer)
        review_write_kwargs = dict(write_kwargs, authorizer=review_authorizer)
        created = []

        def resource(parent, name):
            res = parent.add_resource(name)
            created.append(res)
            return res

        def method(res, verb, integration, **kwargs):
            m = res.add_method(verb, integration, **kwargs)
            created.append(m)
            if cors_origin and res.path in CORS_REVIEW_PATHS:
                _cors_preflight(res, cors_origin)
            return m

        ir = resource(v1, "ir")

        # ── catalog reads ──────────────────────────────────────────────────
        catalog_integration = apigw.LambdaIntegration(catalog_fn, proxy=True)
        for name in ("manufacturers", "device-types", "models", "buttons"):
            method(resource(ir, name), "GET", catalog_integration, **auth_kwargs)

        # Admin-only catalog reads for the review page (split-pool mode):
        # the shared /manufacturers and /buttons routes belong to the app pool,
        # so the review page calls these instead.
        if admin_authorizer is not None:
            admin = resource(ir, "admin")
            admin_read_kwargs = dict(auth_kwargs, authorizer=admin_authorizer)
            method(resource(admin, "manufacturers"), "GET", catalog_integration,
                   **admin_read_kwargs)
            method(resource(admin, "buttons"), "GET", catalog_integration,
                   **admin_read_kwargs)

        # ── codes: retrieval for the app (GET) ────────────────────────────
        codes = resource(ir, "codes")
        codes_integration = apigw.LambdaIntegration(codes_fn, proxy=True)
        method(codes, "GET", codes_integration, **auth_kwargs)

        # ── review of learned codes (reviewer group, checked in the Lambda) ─
        review_integration = None
        if review_fn is not None:
            review_integration = apigw.LambdaIntegration(review_fn, proxy=True)
            submissions = resource(ir, "submissions")
            method(submissions, "GET", review_integration, **review_auth_kwargs)
            submission = resource(submissions, "{submission_id}")
            method(submission, "GET", review_integration, **review_auth_kwargs)
            method(resource(submission, "approve"), "POST", review_integration,
                   **review_write_kwargs)
            method(resource(submission, "reject"), "POST", review_integration,
                   **review_write_kwargs)
            # A static segment outranks {submission_id}, so /submissions/bulk
            # never reaches the per-submission routes.
            method(resource(submissions, "bulk"), "POST", review_integration,
                   **review_write_kwargs)

        # ── app learn/download (Cognito access token) ─────────────────────
        # The Flutter app invokes both; the controller role below is retained
        # for device credentials but no longer authorizes these routes.
        download = method(resource(codes, "download"), "POST", codes_integration,
                          **write_kwargs)
        learn = method(resource(codes, "learn"), "POST",
                       apigw.LambdaIntegration(learn_fn, proxy=True), **write_kwargs)
        return {"download": download, "learn": learn, "constructs": created,
                "ir": ir, "review_integration": review_integration}

    def _platform_routes(self, platform, config, *, catalog_fn, codes_fn,
                         learn_fn, review_fn) -> None:
        """Mirror /api/v1/ir onto the live platform REST API (custom domain).

        Only new resources, methods, an authorizer and Lambda permissions are
        added under the existing /api/v1 resource; existing platform routes
        are never touched. CloudFormation then creates a deployment on the
        platform stage: CreateDeployment snapshots the whole API, so all
        platform routes stay live alongside the IR ones. The deployment is
        retained if this stack is deleted.
        """
        rest_api_id = platform["restApiId"]
        platform_api = apigw.RestApi.from_rest_api_attributes(
            self, "PlatformApi",
            rest_api_id=rest_api_id,
            root_resource_id=platform["rootResourceId"],
        )
        v1 = apigw.Resource.from_resource_attributes(
            self, "PlatformApiV1",
            path="/api/v1",
            resource_id=platform["v1ResourceId"],
            rest_api=platform_api,
        )
        authorizer = apigw.CognitoUserPoolsAuthorizer(
            platform_api, "PlatformAuthorizer",
            cognito_user_pools=[
                cognito.UserPool.from_user_pool_id(
                    self, "PlatformUserPool", config["cognitoUserPoolId"]
                )
            ],
            authorizer_name=f"{config['namePrefix']}-platform-authorizer",
            identity_source="method.request.header.Authorization",
        )
        # Split-pool mode: review routes belong to the admin pool's authorizer
        # on the dedicated IR API, so they are not mirrored onto the app-pool
        # platform API.
        routes = self._ir_route_tree(
            v1,
            authorizer=authorizer,
            catalog_fn=catalog_fn,
            codes_fn=codes_fn,
            learn_fn=learn_fn,
            review_fn=None if split_admin_pool(config) else review_fn,
            read_scope=config.get("readScope", "smarthome_server/read"),
            write_scope=config.get("writeScope", "smarthome_server/write"),
        )
        # CloudFormation replaces a Deployment when any property changes, so
        # the route-set digest in Description forces a fresh deployment when
        # routes are added/removed. Bump the version token if a route's
        # configuration changes without any construct being added or removed.
        logical_ids = sorted(
            c.node.default_child.logical_id for c in routes["constructs"]
        )
        digest = hashlib.sha256(
            json.dumps(logical_ids).encode("utf-8")
        ).hexdigest()[:16]
        deployment = apigw.CfnDeployment(
            self, "PlatformApiDeployment",
            rest_api_id=rest_api_id,
            stage_name=platform["stageName"],
            description=f"{config['namePrefix']} routes v1 ({digest})",
        )
        for construct in routes["constructs"]:
            deployment.add_resource_dependency(construct.node.default_child)
        deployment.apply_removal_policy(RemovalPolicy.RETAIN)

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
