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

PAGE_KEY = "review/index.html"
DOCS_KEY = "docs/index.html"
DOCS_REDIRECT_KEY = "docs/oauth2-redirect.html"
SPEC_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "openapi", "openapi.json")


class ReviewUiStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, config: dict, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        client_id = config.get("reviewUiCognitoClientId")
        if not client_id:
            raise ValueError("reviewUiCognitoClientId must be set to deploy the review page")
        html, self.content_security_policy = render({
            "authMode": "cognito",
            "region": config["region"],
            "clientId": client_id,
            "cognitoDomain": config.get("cognitoDomain", "https://auth.digilux.co.in"),
            "reviewerGroup": config.get("reviewerGroup", "admin"),
            "logo": logo_data_uri(config.get("reviewUiLogoFile")),
            "logoAlt": config.get("reviewUiLogoAlt", "Digilux"),
        })
        self.page_key = PAGE_KEY
        docs_html, self.docs_content_security_policy, redirect_html = render_docs(
            SPEC_PATH, client_id)
        self.docs_key = DOCS_KEY
        self.docs_redirect_key = DOCS_REDIRECT_KEY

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
