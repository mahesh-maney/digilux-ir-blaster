"""OpenAPI contract vs the synthesized API.

Run: ./.venv/bin/python tests/test_openapi.py

Checks:
  - the document is valid OpenAPI 3.x with unique operationIds and resolvable refs;
  - every path/method in the spec exists on the synthesized API Gateway and
    vice versa (no undocumented route, no ghost route);
  - the auth model matches: Cognito routes carry the same scopes the stack sets,
    and the two static pages are explicitly unauthenticated.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import aws_cdk as cdk  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.api_stack import ApiStack  # noqa: E402
from stacks.lambda_stack import LambdaStack  # noqa: E402
from stacks.review_ui_stack import ReviewUiStack  # noqa: E402
from stacks.storage_stack import StorageStack  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {str(extra)[:400]}")


with open(os.path.join(ROOT, "config", "dev.json")) as fh:
    config = json.load(fh)
with open(os.path.join(ROOT, "openapi", "openapi.json")) as fh:
    spec = json.load(fh)

app = cdk.App()
env = cdk.Environment(account=config["account"], region=config["region"])
kw = dict(config=config, env=env)
storage = StorageStack(app, "s", **kw)
lambdas = LambdaStack(app, "l", codes_table=storage.codes, buttons_table=storage.buttons,
                      manufacturers_table=storage.manufacturers,
                      conflicts_table=storage.conflicts,
                      submissions_table=storage.submissions, audit_table=storage.audit,
                      rate_limit_table=storage.rate_limit,
                      idempotency_table=storage.idempotency, data_key=storage.key, **kw)
ui = ReviewUiStack(app, "u", **kw)
api = ApiStack(app, "a", catalog_fn=lambdas.catalog_fn, codes_fn=lambdas.codes_fn,
               learn_fn=lambdas.learn_fn, review_fn=lambdas.review_fn,
               review_ui_bucket=ui.bucket, review_ui_key=ui.page_key,
               docs_key=ui.docs_key,
               docs_redirect_key=ui.docs_redirect_key, **kw)
at = Template.from_stack(api).to_json()["Resources"]

# ── the document ────────────────────────────────────────────────────────────
check("OpenAPI 3.x document", str(spec.get("openapi", "")).startswith("3."))
check("has info, paths and components",
      all(k in spec for k in ("info", "paths", "components")))

operations = {}
for path, item in spec["paths"].items():
    for method, op in item.items():
        if method.lower() not in ("get", "post", "put", "patch", "delete"):
            continue
        operations[(method.upper(), path)] = op

ids = [op.get("operationId") for op in operations.values()]
check("every operation has an operationId", all(ids), ids)
check("operationIds are unique", len(ids) == len(set(ids)), ids)
check("every operation declares responses",
      all(op.get("responses") for op in operations.values()))


def refs(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                yield value
            else:
                yield from refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from refs(item)


def resolve(ref):
    assert ref.startswith("#/"), ref
    node = spec
    for part in ref[2:].split("/"):
        node = node[part]
    return node


bad = []
for ref in refs(spec):
    try:
        resolve(ref)
    except Exception:  # noqa: BLE001 - any failure is a broken ref
        bad.append(ref)
check("every local $ref resolves", not bad, bad)

# Catalog/code reads take integer ids. Docs drift here is invisible to the
# route comparison below, so pin the parameter types explicitly.
READ_ID_ROUTES = ("/api/v1/ir/manufacturers", "/api/v1/ir/device-types",
                  "/api/v1/ir/models", "/api/v1/ir/buttons", "/api/v1/ir/codes")


def parameters_of(path):
    for par in spec["paths"][path].get("get", {}).get("parameters", []):
        yield resolve(par["$ref"]) if "$ref" in par else par


bad_types = []
for path in READ_ID_ROUTES:
    for par in parameters_of(path):
        if par.get("name") in ("manufacturer", "device_type"):
            if (par.get("schema") or {}).get("type") != "integer":
                bad_types.append((path, par.get("name"), par.get("schema")))
check("catalog/code id parameters are integers", not bad_types, bad_types)

# Learn takes the final mapping's integer ids: manufacturer id, endpoint code,
# and the SA irCodeValue as button_id.
learn_props = spec["components"]["schemas"]["LearnedCode"]["properties"]
check("learn payload manufacturer/device_type/button_id are integers",
      all((learn_props.get(field) or {}).get("type") == "integer"
          for field in ("manufacturer", "device_type", "button_id")),
      {field: learn_props.get(field) for field in
       ("manufacturer", "device_type", "button_id")})

code_props = spec["components"]["schemas"]["Code"]["properties"]
check("code responses expose integer button_id and no legacy_code",
      code_props.get("button_id", {}).get("type") == ["integer", "null"]
      and "legacy_code" not in code_props, code_props)

# The reviewer's submission filters still take names; the shared
# ManufacturerQuery ref is integer and must not leak into them.
submission_params = {par.get("name"): par
                     for par in parameters_of("/api/v1/ir/submissions")
                     if par.get("name")}
check("review submission filters take names, not ids",
      submission_params["manufacturer"]["schema"]["type"] == "string"
      and submission_params["device_type"]["schema"]["type"] == "string",
      submission_params)

# ── spec vs synthesized routes ─────────────────────────────────────────────
resources = {k: v for k, v in at.items() if v["Type"] == "AWS::ApiGateway::Resource"}


def path_of(logical):
    parts = []
    while logical in resources:
        props = resources[logical]["Properties"]
        parts.insert(0, props["PathPart"])
        parent = props["ParentId"]
        logical = parent.get("Ref") if isinstance(parent, dict) else None
    return "/" + "/".join(parts)


methods = {}
platform_methods = {}
for method in (v for v in at.values() if v["Type"] == "AWS::ApiGateway::Method"):
    props = method["Properties"]
    entry = {
        "auth": props["AuthorizationType"],
        "scopes": props.get("AuthorizationScopes") or [],
    }
    key = (props["HttpMethod"], path_of(props["ResourceId"].get("Ref")))
    if isinstance(props.get("RestApiId"), dict):
        methods[key] = entry
    else:
        # Mirrored routes on the platform API; exact contract in
        # tests/test_platform_api.py.
        platform_methods[key] = entry

check("spec paths and API routes are the same set",
      set(operations) == set(methods),
      {"only_in_spec": sorted(set(operations) - set(methods)),
       "only_in_api": sorted(set(methods) - set(operations))})

mismatch = []
for key, op in operations.items():
    route = methods.get(key)
    if not route:
        continue
    if route["auth"] == "COGNITO_USER_POOLS":
        if op.get("x-scopes") != route["scopes"]:
            mismatch.append((key, op.get("x-scopes"), route["scopes"]))
    elif route["auth"] == "NONE":
        if op.get("security") != []:
            mismatch.append((key, "security", op.get("security")))
    else:
        mismatch.append((key, "unexpected auth", route["auth"]))
check("auth and scopes match the stack", not mismatch, mismatch)

print(f"{PASS} passed, {len(FAIL)} failed")
for failure in FAIL:
    print("  FAIL:", failure)
raise SystemExit(1 if FAIL else 0)
