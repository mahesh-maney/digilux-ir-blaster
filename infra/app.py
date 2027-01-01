#!/usr/bin/env python3
"""
Digilux IR Blaster — AWS CDK App (Python)

Usage:
  cdk synth -c env=dev        # render templates locally (no AWS writes)
  cdk diff  -c env=dev        # compare against the deployed stacks
  cdk deploy --all -c env=dev # DEPLOY — requires explicit user consent first

Policy: this project is never auto-deployed. Review `cdk diff` output, obtain
human approval, then run deploy manually.
"""
import json
import os
import re

import aws_cdk as cdk

from stacks.storage_stack import StorageStack
from stacks.lambda_stack import LambdaStack
from stacks.api_stack import ApiStack
from stacks.alarms_stack import AlarmsStack
from stacks.review_ui_stack import ReviewUiStack
from stacks.features import COGNITO_POOL_ID, resolve_features, ui_stack_needed

CONFIG_DIR = os.path.join(os.path.dirname(__file__), "config")


def load_config(env_name: str) -> dict:
    path = os.path.join(CONFIG_DIR, f"{env_name}.json")
    if not os.path.exists(path):
        available = sorted(
            f[: -len(".json")] for f in os.listdir(CONFIG_DIR) if f.endswith(".json")
        )
        raise FileNotFoundError(
            f"Config not found: {path}. Available environments: {', '.join(available)}"
        )
    with open(path) as fh:
        return json.load(fh)


API_LAMBDAS = ("learn", "catalog", "codes", "review")


def validate_rate_limits(config: dict) -> None:
    """`rateLimits` feeds both the gateway throttle and the Lambda bucket.
    Every API function must declare it, and the values must be usable, or the
    deploy is refused at synth instead of failing in production."""
    limits = config.get("rateLimits") or {}
    missing = [name for name in API_LAMBDAS if name not in limits]
    if missing:
        raise ValueError(f"rateLimits is missing an API function: {', '.join(missing)}")
    for name, values in limits.items():
        if not isinstance(values, dict):
            raise ValueError(f"rateLimits.{name} must be an object")
        for key in ("limit", "burst"):
            value = values.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(
                    f"rateLimits.{name}.{key} must be a positive integer, got {value!r}")


PLATFORM_API_KEYS = ("domainName", "restApiId", "rootResourceId",
                     "v1ResourceId", "stageName")


def validate_platform_api(config: dict) -> None:
    """`platformApi` (optional) mirrors the /api/v1/ir routes onto the live
    platform REST API served under the custom domain. All keys except
    `basePath` are required when the block is present, so a typo fails at
    synth, not mid-deploy. `basePath` is only honoured for Digilux domains;
    client domains expose the platform API at the root."""
    platform = config.get("platformApi")
    if platform is None:
        return
    if not isinstance(platform, dict):
        raise ValueError("platformApi must be an object")
    for key in PLATFORM_API_KEYS:
        value = platform.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"platformApi.{key} must be a non-empty string")
    if "basePath" in platform and not isinstance(platform["basePath"], str):
        raise ValueError("platformApi.basePath must be a string")


S3_BUCKET_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
S3_PREFIX = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")


def validate_review_ui_public(config: dict, features: dict) -> None:
    """`reviewUiPublic` (optional) hosts the review page in an existing public
    S3 bucket: {bucket, region, prefix?}. Requires the review feature."""
    block = config.get("reviewUiPublic")
    if block is None:
        return
    if not isinstance(block, dict):
        raise ValueError("reviewUiPublic must be an object")
    if not features.get("review"):
        raise ValueError("reviewUiPublic requires the review feature to be enabled")
    bucket = block.get("bucket")
    if not isinstance(bucket, str) or not S3_BUCKET_NAME.match(bucket):
        raise ValueError("reviewUiPublic.bucket must be a valid S3 bucket name")
    region = block.get("region")
    if not isinstance(region, str) or not re.match(r"^[a-z]{2}(-[a-z]+)+-\d$", region):
        raise ValueError("reviewUiPublic.region must be an AWS region (e.g. us-east-1)")
    prefix = block.get("prefix", "ir-review")
    if not isinstance(prefix, str) or not S3_PREFIX.match(prefix.strip("/")):
        raise ValueError("reviewUiPublic.prefix must be a simple object key prefix")


def validate_cognito_admin_pool(config: dict) -> None:
    """`cognitoAdminPoolId` (optional) is the separate reviewer/admin Cognito
    pool used by the review page; when set it must be a pool id in this
    deployment's region (a REST Cognito authorizer only accepts its own region)."""
    value = config.get("cognitoAdminPoolId")
    if value is None:
        return
    if not isinstance(value, str) or not COGNITO_POOL_ID.match(value.strip()):
        raise ValueError(
            "cognitoAdminPoolId must be a Cognito user pool id (e.g. us-east-1_ABC123)")
    pool_region = value.strip().split("_", 1)[0]
    if pool_region != config.get("region"):
        raise ValueError(
            f"cognitoAdminPoolId region {pool_region} does not match config region "
            f"{config.get('region')}")


def validate_review_domain(config: dict) -> None:
    """`reviewDomain` (optional) attaches a custom domain to the dedicated IR
    API at the root, e.g. https://ir-codes.digilux.co.in/review."""
    review = config.get("reviewDomain")
    if review is None:
        return
    if not isinstance(review, dict):
        raise ValueError("reviewDomain must be an object")
    for key in ("domainName", "certificateArn"):
        value = review.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"reviewDomain.{key} must be a non-empty string")


app = cdk.App(outdir=os.environ.get("IR_SYNTH_OUTDIR") or None)
env_name = app.node.try_get_context("env") or "dev"
config_path = os.environ.get("IR_CONFIG_PATH")
if config_path:
    with open(config_path) as fh:
        config = json.load(fh)
else:
    config = load_config(env_name)
validate_rate_limits(config)
validate_platform_api(config)
validate_cognito_admin_pool(config)
validate_review_domain(config)
features = resolve_features(config)
validate_review_ui_public(config, features)
if config.get("reviewDomain") and not (features["review"] or features["docs"]):
    raise ValueError(
        "reviewDomain is only meaningful when the review or docs feature is enabled")

prefix = config["namePrefix"]
cdk_env = cdk.Environment(account=config["account"], region=config["region"])
stack_kwargs = dict(config=config, env=cdk_env)

storage = StorageStack(
    app, f"{prefix}-storage", stack_name=f"{prefix}-storage", **stack_kwargs
)

lambdas = LambdaStack(
    app,
    f"{prefix}-lambda",
    stack_name=f"{prefix}-lambda",
    codes_table=storage.codes,
    manufacturers_table=storage.manufacturers,
    audit_table=storage.audit,
    rate_limit_table=storage.rate_limit,
    idempotency_table=storage.idempotency,
    data_key=storage.key,
    **stack_kwargs,
)

review_ui = None
if ui_stack_needed(config, features):
    review_ui = ReviewUiStack(
        app, f"{prefix}-review-ui", stack_name=f"{prefix}-review-ui", **stack_kwargs
    )

api = ApiStack(
    app,
    f"{prefix}-api",
    stack_name=f"{prefix}-api",
    catalog_fn=lambdas.catalog_fn,
    codes_fn=lambdas.codes_fn,
    learn_fn=lambdas.learn_fn,
    review_fn=lambdas.review_fn,
    review_ui_bucket=review_ui.bucket if review_ui is not None else None,
    review_ui_key=review_ui.page_key if review_ui is not None else "review/index.html",
    docs_key=review_ui.docs_key if review_ui is not None else "docs/index.html",
    docs_redirect_key=(review_ui.docs_redirect_key if review_ui is not None
                       else "docs/oauth2-redirect.html"),
    **stack_kwargs,
)

if features["alarms"]:
    AlarmsStack(
        app,
        f"{prefix}-alarms",
        stack_name=f"{prefix}-alarms",
        rest_api=api.rest_api,
        learn_fn=lambdas.learn_fn,
        codes_fn=lambdas.codes_fn,
        catalog_fn=lambdas.catalog_fn,
        review_fn=lambdas.review_fn,
        alerts_topic=lambdas.alerts_topic,
        **stack_kwargs,
    )

app.synth()
