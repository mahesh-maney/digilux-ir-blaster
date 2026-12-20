"""Platform-API mirror of the /api/v1/ir routes, checked on the synthesized stack.

Run: ./.venv/bin/python tests/test_platform_api.py
No AWS calls.

The platform REST API ds6nxf8ac5 is live and unmanaged (not in this repo or
CloudFormation). The custom domain iot.digilux.co.in maps base path
`smarthome` to it, so the SA calls https://iot.digilux.co.in/smarthome/...
This suite pins the additive contract:
  - only new resources/methods/authorizer under the existing /api/v1 resource;
  - every route mirrors the dedicated IR API (same method, scopes, integration);
  - Lambda permissions cover the platform API id;
  - a retained deployment is created on the platform stage and depends on all
    new resources/methods;
  - omitting platformApi from the config adds nothing to the platform API.
"""
import copy
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import aws_cdk as cdk  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.alarms_stack import AlarmsStack  # noqa: E402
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


def build(config):
    app = cdk.App()
    env = cdk.Environment(account=config["account"], region=config["region"])
    kw = dict(config=config, env=env)
    storage = StorageStack(app, "s", **kw)
    lambdas = LambdaStack(app, "l", codes_table=storage.codes,
                          buttons_table=storage.buttons,
                          manufacturers_table=storage.manufacturers,
                          conflicts_table=storage.conflicts,
                          submissions_table=storage.submissions,
                          audit_table=storage.audit,
                          rate_limit_table=storage.rate_limit,
                          idempotency_table=storage.idempotency,
                          data_key=storage.key, **kw)
    ui = ReviewUiStack(app, "u", **kw)
    api = ApiStack(app, "a", catalog_fn=lambdas.catalog_fn,
                   codes_fn=lambdas.codes_fn, learn_fn=lambdas.learn_fn,
                   review_fn=lambdas.review_fn, review_ui_bucket=ui.bucket,
                   review_ui_key=ui.page_key, docs_key=ui.docs_key,
                   docs_redirect_key=ui.docs_redirect_key, **kw)
    AlarmsStack(app, "m", rest_api=api.rest_api, learn_fn=lambdas.learn_fn,
                codes_fn=lambdas.codes_fn, catalog_fn=lambdas.catalog_fn,
                review_fn=lambdas.review_fn,
                conflict_notifier_fn=lambdas.conflict_notifier_fn,
                alerts_topic=lambdas.alerts_topic, **kw)
    return Template.from_stack(api).to_json()


with open(os.path.join(ROOT, "config", "dev.json")) as fh:
    config = json.load(fh)

platform = config["platformApi"]
api_id = platform["restApiId"]
v1_id = platform["v1ResourceId"]

template = build(config)
at = template["Resources"]

resources = {k: v for k, v in at.items() if v["Type"] == "AWS::ApiGateway::Resource"}
methods = {k: v for k, v in at.items() if v["Type"] == "AWS::ApiGateway::Method"}

platform_resources = {k: v for k, v in resources.items()
                      if v["Properties"].get("RestApiId") == api_id}
platform_methods = {k: v for k, v in methods.items()
                    if v["Properties"].get("RestApiId") == api_id}
ir_resources = {k: v for k, v in resources.items()
                if isinstance(v["Properties"].get("RestApiId"), dict)}
ir_methods = {k: v for k, v in methods.items()
              if isinstance(v["Properties"].get("RestApiId"), dict)}


def path_map(resource_items, external_roots=None):
    cache = dict(external_roots or {})

    def full(logical):
        if logical in cache:
            return cache[logical]
        props = resource_items[logical]["Properties"]
        parent = props["ParentId"]
        if isinstance(parent, dict) and "Ref" in parent:
            parent_id = parent["Ref"]
            base = full(parent_id) if parent_id in resource_items else cache.get(parent_id, "")
        elif isinstance(parent, str):
            base = cache.get(parent, "")
        else:
            base = ""  # the RestApi root
        cache[logical] = base.rstrip("/") + "/" + props["PathPart"]
        return cache[logical]

    return {logical: full(logical) for logical in resource_items}


plat_paths = path_map(platform_resources, {v1_id: "/api/v1"})
ir_paths_all = path_map(ir_resources)
# The platform tree hangs off the unmanaged /api/v1 resource; the IR tree
# builds its own /api/v1 from the root.
platform_routes = {}
for logical, v in platform_methods.items():
    props = v["Properties"]
    platform_routes[(props["HttpMethod"], plat_paths[props["ResourceId"]["Ref"]])] = (
        props, logical)
ir_routes = {}
for logical, v in ir_methods.items():
    props = v["Properties"]
    ir_routes[(props["HttpMethod"], ir_paths_all[props["ResourceId"]["Ref"]])] = (
        props, logical)

base = "/api/v1/ir"
expected_routes = {
    ("GET", base + "/manufacturers"),
    ("GET", base + "/device-types"),
    ("GET", base + "/models"),
    ("GET", base + "/buttons"),
    ("GET", base + "/codes"),
    ("POST", base + "/codes/learn"),
    ("POST", base + "/codes/download"),
    ("GET", base + "/submissions"),
    ("GET", base + "/submissions/{submission_id}"),
    ("POST", base + "/submissions/{submission_id}/approve"),
    ("POST", base + "/submissions/{submission_id}/reject"),
    ("POST", base + "/submissions/bulk"),
}
check("platform API mirrors exactly the expected /api/v1/ir routes",
      set(platform_routes) == expected_routes,
      {"missing": sorted(expected_routes - set(platform_routes)),
       "extra": sorted(set(platform_routes) - expected_routes)})
check("the ir resource hangs off the existing /api/v1 resource",
      any(v["Properties"].get("PathPart") == "ir"
          and v["Properties"].get("ParentId") == v1_id
          for v in platform_resources.values()),
      [v["Properties"] for v in platform_resources.values()][:5])

# Same backend, same scopes as the dedicated IR API.
same_integration = [r for r in expected_routes
                    if r in platform_routes and r in ir_routes
                    and platform_routes[r][0]["Integration"]
                    == ir_routes[r][0]["Integration"]]
check("every platform route has the same Lambda integration as the IR API",
      len(same_integration) == len(expected_routes),
      sorted(expected_routes - set(same_integration)))
scope_match = [r for r in expected_routes
               if r in platform_routes and r in ir_routes
               and platform_routes[r][0]["AuthorizationType"] == "COGNITO_USER_POOLS"
               and platform_routes[r][0].get("AuthorizationScopes")
               == ir_routes[r][0].get("AuthorizationScopes")]
check("every platform route keeps COGNITO_USER_POOLS and the same scope",
      len(scope_match) == len(expected_routes),
      sorted(expected_routes - set(scope_match)))
read_routes = [r for r in expected_routes if r[0] == "GET"]
write_routes = [r for r in expected_routes if r[0] == "POST"]
check("platform reads need the read scope and writes the write scope",
      all(platform_routes[r][0].get("AuthorizationScopes") == ["smarthome_server/read"]
          for r in read_routes if r in platform_routes)
      and all(platform_routes[r][0].get("AuthorizationScopes") == ["smarthome_server/write"]
              for r in write_routes if r in platform_routes))

authorizers = {k: v for k, v in at.items()
               if v["Type"] == "AWS::ApiGateway::Authorizer"
               and v["Properties"].get("RestApiId") == api_id}
check("one new Cognito authorizer on the platform API for the shared pool",
      len(authorizers) == 1
      and list(authorizers.values())[0]["Properties"]["Type"] == "COGNITO_USER_POOLS"
      and list(authorizers.values())[0]["Properties"].get("Name")
      == f"{config['namePrefix']}-platform-authorizer"
      and config["cognitoUserPoolId"] in json.dumps(
          list(authorizers.values())[0]["Properties"]["ProviderARNs"]),
      authorizers)
platform_authorizer = next(iter(authorizers), None)
check("every platform method uses the new platform authorizer",
      platform_authorizer is not None
      and all(props["AuthorizerId"] == {"Ref": platform_authorizer}
              for props, _ in platform_routes.values()),
      [props.get("AuthorizerId") for props, _ in platform_routes.values()][:3])

# Lambda permissions for the platform API id.
permissions = [v["Properties"] for v in at.values()
               if v["Type"] == "AWS::Lambda::Permission"
               and api_id in json.dumps(v["Properties"].get("SourceArn"))]
platform_only = [p for p in permissions if "test-invoke-stage" not in json.dumps(p)]
test_invoke = [p for p in permissions if "test-invoke-stage" in json.dumps(p)]
missing_perms = []
for verb, path in expected_routes:
    suffix = f"{api_id}/*/{verb}" + path.replace("{submission_id}", "*")
    if not any(suffix in json.dumps(p.get("SourceArn")) for p in platform_only):
        missing_perms.append((verb, path))
check("every platform route has an API Gateway Lambda invoke permission",
      not missing_perms, missing_perms)
check("only the mirrored routes are granted on the platform API",
      len(platform_only) == len(expected_routes)
      and len(test_invoke) == len(expected_routes),
      (len(platform_only), len(test_invoke)))

# Deployment on the platform stage.
deployments = {k: v for k, v in at.items()
               if v["Type"] == "AWS::ApiGateway::Deployment"
               and v["Properties"].get("RestApiId") == api_id}
check("exactly one platform deployment exists", len(deployments) == 1, deployments)
dep = next(iter(deployments.values()), {})
dep_props = dep.get("Properties", {})
check("platform deployment targets the smarthome stage",
      dep_props.get("StageName") == platform["stageName"]
      and dep_props.get("Description", "").startswith("digilux-ir routes v1 ("),
      dep_props)
check("platform deployment is retained if the stack is deleted",
      dep.get("DeletionPolicy") == "Retain"
      and dep.get("UpdateReplacePolicy") == "Retain",
      (dep.get("DeletionPolicy"), dep.get("UpdateReplacePolicy")))
expected_deps = set(platform_resources) | set(platform_methods)
check("platform deployment depends on every new platform resource and method",
      set(dep.get("DependsOn") or []) == expected_deps,
      {"missing": sorted(expected_deps - set(dep.get("DependsOn") or [])),
       "extra": sorted(set(dep.get("DependsOn") or []) - expected_deps)})

# No new Stage/RestApi is created for the platform API (it is not ours).
check("no platform Stage or RestApi resource is created",
      not any(v["Type"] in ("AWS::ApiGateway::Stage", "AWS::ApiGateway::RestApi")
              and v["Properties"].get("RestApiId") == api_id
              for v in at.values())
      and not any(v["Type"] == "AWS::ApiGateway::RestApi"
                  and api_id in json.dumps(v["Properties"])
                  for v in at.values()))

outputs = template.get("Outputs", {})
check("PlatformApiBaseUrl output is the custom-domain base",
      outputs.get("PlatformApiBaseUrl", {}).get("Value")
      == f"https://{platform['domainName']}/{platform['basePath']}/api/v1/ir",
      outputs.get("PlatformApiBaseUrl"))

# Without the optional config block nothing touches the platform API.
without = copy.deepcopy(config)
without.pop("platformApi", None)
plain = build(without)["Resources"]
check("omitting platformApi leaves the platform API untouched",
      api_id not in json.dumps(plain)
      and "PlatformApiBaseUrl" not in build(without).get("Outputs", {}),
      [k for k, v in plain.items() if api_id in json.dumps(v)][:5])

# ── reviewDomain: custom domain at the root of the dedicated IR API ──────────
cert_arn = "arn:aws:acm:ap-south-1:986906626244:certificate/00000000-0000-0000-0000-000000000000"
with_domain = copy.deepcopy(config)
with_domain["reviewDomain"] = {"domainName": "ir-codes.digilux.co.in",
                               "certificateArn": cert_arn}
domain_template = build(with_domain)
dr = domain_template["Resources"]
domains = {k: v for k, v in dr.items() if v["Type"] == "AWS::ApiGateway::DomainName"}
bpm = {k: v for k, v in dr.items() if v["Type"] == "AWS::ApiGateway::BasePathMapping"}
domain_props = next(iter(domains.values()), {}).get("Properties", {})
check("reviewDomain creates one Regional API Gateway domain with the TLS 1.2 cert",
      len(domains) == 1
      and domain_props.get("DomainName") == "ir-codes.digilux.co.in"
      and domain_props.get("RegionalCertificateArn") == cert_arn
      and domain_props.get("EndpointConfiguration", {}).get("Types") == ["REGIONAL"]
      and domain_props.get("SecurityPolicy") == "TLS_1_2",
      domain_props)
bpm_props = next(iter(bpm.values()), {}).get("Properties", {})
ir_api_logical = next(k for k, v in dr.items()
                      if v["Type"] == "AWS::ApiGateway::RestApi")
ir_stage_logical = next(k for k, v in dr.items()
                        if v["Type"] == "AWS::ApiGateway::Stage")
check("reviewDomain maps the domain root to the dedicated IR API stage",
      len(bpm) == 1
      and "BasePath" not in bpm_props
      and bpm_props.get("RestApiId") == {"Ref": ir_api_logical}
      and bpm_props.get("Stage") == {"Ref": ir_stage_logical},
      bpm_props)
domain_outputs = domain_template.get("Outputs", {})
check("reviewDomain outputs the custom review/docs URLs and DNS target",
      domain_outputs.get("CustomReviewPageUrl", {}).get("Value")
      == "https://ir-codes.digilux.co.in/review"
      and domain_outputs.get("CustomApiDocsUrl", {}).get("Value")
      == "https://ir-codes.digilux.co.in/docs"
      and "ReviewDomainTarget" in domain_outputs,
      sorted(domain_outputs))
no_domain = copy.deepcopy(config)
no_domain.pop("reviewDomain", None)
no_domain_template = build(no_domain)
check("no custom domain is created when reviewDomain is omitted",
      not any(v["Type"] in ("AWS::ApiGateway::DomainName",
                            "AWS::ApiGateway::BasePathMapping")
              for v in no_domain_template["Resources"].values())
      and "CustomReviewPageUrl" not in no_domain_template.get("Outputs", {}))

print(f"{PASS} passed, {len(FAIL)} failed")
for failure in FAIL:
    print("  FAIL:", failure)
raise SystemExit(1 if FAIL else 0)
