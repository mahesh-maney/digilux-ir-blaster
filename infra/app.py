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

import aws_cdk as cdk

from stacks.storage_stack import StorageStack
from stacks.lambda_stack import LambdaStack
from stacks.api_stack import ApiStack
from stacks.alarms_stack import AlarmsStack
from stacks.review_ui_stack import ReviewUiStack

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


app = cdk.App()
env_name = app.node.try_get_context("env") or "dev"
config = load_config(env_name)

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
    buttons_table=storage.buttons,
    conflicts_table=storage.conflicts,
    submissions_table=storage.submissions,
    audit_table=storage.audit,
    rate_limit_table=storage.rate_limit,
    idempotency_table=storage.idempotency,
    data_key=storage.key,
    **stack_kwargs,
)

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
    review_ui_bucket=review_ui.bucket,
    review_ui_key=review_ui.page_key,
    **stack_kwargs,
)

AlarmsStack(
    app,
    f"{prefix}-alarms",
    stack_name=f"{prefix}-alarms",
    rest_api=api.rest_api,
    learn_fn=lambdas.learn_fn,
    codes_fn=lambdas.codes_fn,
    catalog_fn=lambdas.catalog_fn,
    review_fn=lambdas.review_fn,
    conflict_notifier_fn=lambdas.conflict_notifier_fn,
    alerts_topic=lambdas.alerts_topic,
    **stack_kwargs,
)

app.synth()
