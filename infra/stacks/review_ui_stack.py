"""Review page hosting: a private S3 bucket holding the single-file review UI.

No CloudFront (a deliberate choice). The bucket is never public: the IR REST
API serves the page at /review over HTTPS, reading the object with its own
role (see ApiStack). Page and API therefore share one origin, so no
cross-origin (CORS) access is opened on the API.

The page is rendered at synth time with its settings (Cognito client and
reviewer group) and a Content-Security-Policy that admits only its own inline
script and style. The policy travels as object metadata (x-amz-meta-csp) and
ApiStack returns it as the Content-Security-Policy header.
"""
import os
import sys

from aws_cdk import (
    RemovalPolicy,
    Stack,
    aws_s3 as s3,
    aws_s3_deployment as s3deploy,
)
from constructs import Construct

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from review_ui.render import logo_data_uri, render, render_docs  # noqa: E402
from stacks.features import resolve_features, review_ui_public  # noqa: E402

PAGE_KEY = "review/index.html"
DOCS_KEY = "docs/index.html"
DOCS_REDIRECT_KEY = "docs/oauth2-redirect.html"
SPEC_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "openapi", "openapi.json")


class ReviewUiStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, config: dict, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        features = resolve_features(config)
        # With `reviewUiPublic` the review page is served from an external
        # public S3 bucket, so this stack only hosts docs (if enabled).
        external_review_page = bool(review_ui_public(config))
        if not ((features["review"] and not external_review_page) or features["docs"]):
            raise ValueError(
                "ReviewUiStack is not needed when review and docs are disabled")
        if features["docs"] and not config.get("reviewUiCognitoClientId"):
            raise ValueError("reviewUiCognitoClientId must be set to deploy the docs page")

        client_id = config.get("reviewUiCognitoClientId")
        self.page_key = PAGE_KEY
        self.docs_key = DOCS_KEY
        self.docs_redirect_key = DOCS_REDIRECT_KEY
        html = docs_html = redirect_html = None
        self.content_security_policy = None
        self.docs_content_security_policy = None
        if features["review"] and not external_review_page:
            if not client_id:
                raise ValueError("reviewUiCognitoClientId must be set to deploy the review page")
            html, self.content_security_policy = render({
                "authMode": "cognito",
                "region": config["region"],
                "clientId": client_id,
                "cognitoDomain": config.get("cognitoDomain", ""),
                "reviewerGroup": config.get("reviewerGroup", "admin"),
                "logo": logo_data_uri(config.get("reviewUiLogoFile")),
                "logoAlt": config.get("reviewUiLogoAlt", config["namePrefix"]),
                "brand": (config.get("reviewUiBrand")
                          or config.get("reviewUiLogoAlt")
                          or config["namePrefix"]),
                "adminCatalogPrefix": ("/admin"
                                       if config.get("cognitoAdminPoolId") else ""),
            })
        if features["docs"]:
            docs_html, self.docs_content_security_policy, redirect_html = render_docs(
                SPEC_PATH, client_id)

        self.bucket = s3.Bucket(
            self, "ReviewUiBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            versioned=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            # The page is rebuilt from source on every deploy; nothing in the
            # bucket needs to outlive the stack.
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        if features["review"]:
            s3deploy.BucketDeployment(
                self, "ReviewUiPage",
                destination_bucket=self.bucket,
                sources=[s3deploy.Source.data(PAGE_KEY, html)],
                content_type="text/html; charset=utf-8",
                cache_control=[s3deploy.CacheControl.from_string("no-cache")],
                # Served by the API as the Content-Security-Policy header.
                metadata={"csp": self.content_security_policy},
                prune=False,
            )

        # Swagger UI for the API contract. Same private bucket, served at /docs.
        if features["docs"]:
            s3deploy.BucketDeployment(
                self, "ApiDocsPage",
                destination_bucket=self.bucket,
                sources=[s3deploy.Source.data(DOCS_KEY, docs_html),
                         s3deploy.Source.data(DOCS_REDIRECT_KEY, redirect_html)],
                content_type="text/html; charset=utf-8",
                cache_control=[s3deploy.CacheControl.from_string("no-cache")],
                metadata={"csp": self.docs_content_security_policy},
                prune=False,
            )
