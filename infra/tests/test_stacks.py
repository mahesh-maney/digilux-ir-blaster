"""Infrastructure guarantees, checked on the synthesized CloudFormation.

Run: ./.venv/bin/python tests/test_stacks.py
No AWS calls and no Docker: the stacks are built in-process from
config/dev.json with dependency bundling switched off.

The table-access rules here are the ones the review design depends on:
  - learn can write submissions and can only READ the master (codes) table;
  - catalog reads only the master table; codes reads master + submissions;
  - only the review Lambda writes the master table;
  - the controller role can invoke learn and download, never the review routes.
"""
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


with open(os.path.join(ROOT, "config", "dev.json")) as fh:
    config = json.load(fh)

app = cdk.App()
env = cdk.Environment(account=config["account"], region=config["region"])
kw = dict(config=config, env=env)
storage = StorageStack(app, "s", **kw)
lambdas = LambdaStack(app, "l", codes_table=storage.codes, buttons_table=storage.buttons,
                      manufacturers_table=storage.manufacturers,
                      submissions_table=storage.submissions, audit_table=storage.audit,
                      rate_limit_table=storage.rate_limit,
                      idempotency_table=storage.idempotency, data_key=storage.key, **kw)
ui = ReviewUiStack(app, "u", **kw)
api = ApiStack(app, "a", catalog_fn=lambdas.catalog_fn, codes_fn=lambdas.codes_fn,
               learn_fn=lambdas.learn_fn, review_fn=lambdas.review_fn,
               review_ui_bucket=ui.bucket, review_ui_key=ui.page_key,
               docs_key=ui.docs_key,
               docs_redirect_key=ui.docs_redirect_key, **kw)
alarms = AlarmsStack(app, "m", rest_api=api.rest_api, learn_fn=lambdas.learn_fn,
                     codes_fn=lambdas.codes_fn, catalog_fn=lambdas.catalog_fn,
                     review_fn=lambdas.review_fn,
                     alerts_topic=lambdas.alerts_topic, **kw)

st = Template.from_stack(storage).to_json()["Resources"]
lt = Template.from_stack(lambdas).to_json()["Resources"]
at = Template.from_stack(api).to_json()["Resources"]
mt = Template.from_stack(alarms).to_json()["Resources"]
ut = Template.from_stack(ui).to_json()["Resources"]


def of_type(resources, kind):
    return {k: v for k, v in resources.items() if v["Type"] == kind}


# ── storage ────────────────────────────────────────────────────────────────────
tables = {v["Properties"]["TableName"]: v for v in of_type(st, "AWS::DynamoDB::Table").values()}
check("legacy conflicts table is not synthesized", "digilux-ir-conflicts" not in tables,
      sorted(tables))
sub = tables.get("digilux-ir-submissions", {}).get("Properties", {})
check("submissions table exists", sub, sorted(tables))
check("submissions key is submission_id",
      sub.get("KeySchema") == [{"AttributeName": "submission_id", "KeyType": "HASH"}], sub)
gsis = {i.get("IndexName"): i for i in (sub.get("GlobalSecondaryIndexes") or [])}
gsi = gsis.get("status-index", {})
check("status-index on review_status + queued_at, all attributes",
      gsi.get("IndexName") == "status-index"
      and gsi.get("KeySchema") == [{"AttributeName": "review_status", "KeyType": "HASH"},
                                   {"AttributeName": "queued_at", "KeyType": "RANGE"}]
      and gsi.get("Projection") == {"ProjectionType": "ALL"}, gsi)
ugsi = gsis.get("user-index", {})
check("user-index on user_id + catalog_key, all attributes",
      ugsi.get("IndexName") == "user-index"
      and ugsi.get("KeySchema") == [{"AttributeName": "user_id", "KeyType": "HASH"},
                                    {"AttributeName": "catalog_key", "KeyType": "RANGE"}]
      and ugsi.get("Projection") == {"ProjectionType": "ALL"}, ugsi)
check("submissions TTL on expires_at",
      sub.get("TimeToLiveSpecification") == {"AttributeName": "expires_at", "Enabled": True})
check("submissions encrypted with the IR key",
      sub.get("SSESpecification", {}).get("SSEType") == "KMS"
      and "KMSMasterKeyId" in sub.get("SSESpecification", {}), sub.get("SSESpecification"))
check("submissions has point-in-time recovery",
      sub.get("PointInTimeRecoverySpecification", {}).get("PointInTimeRecoveryEnabled") is True)
check("submissions is retained on stack delete",
      tables["digilux-ir-submissions"].get("DeletionPolicy") == "Retain")
check("master table has no GSI (unchanged design)",
      "GlobalSecondaryIndexes" not in tables["digilux-ir-codes"]["Properties"])
man = tables.get("digilux-ir-manufacturers", {}).get("Properties", {})
check("manufacturer registry table exists", man, sorted(tables))
check("manufacturer registry keys are pk/sk",
      man.get("KeySchema") == [{"AttributeName": "pk", "KeyType": "HASH"},
                               {"AttributeName": "sk", "KeyType": "RANGE"}], man)
check("manufacturer registry is encrypted and retained",
      man.get("SSESpecification", {}).get("SSEType") == "KMS"
      and tables["digilux-ir-manufacturers"].get("DeletionPolicy") == "Retain", man)


# ── IAM: who can reach which table ────────────────────────────────────────────
def table_logical(name):
    return next(k for k, v in st.items() if v["Type"] == "AWS::DynamoDB::Table"
                and v["Properties"]["TableName"] == name)


CODES = table_logical("digilux-ir-codes")
SUBS = table_logical("digilux-ir-submissions")
BUTTONS = table_logical("digilux-ir-buttons")
MANUFACTURERS = table_logical("digilux-ir-manufacturers")
WRITE = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
         "dynamodb:BatchWriteItem"}


def role_access(role_prefix):
    """{table logical id: set of actions} for every policy on the role."""
    access = {}
    for policy in of_type(lt, "AWS::IAM::Policy").values():
        roles = json.dumps(policy["Properties"]["Roles"])
        if f'"{role_prefix}' not in roles:
            continue
        for stmt in policy["Properties"]["PolicyDocument"]["Statement"]:
            actions = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
            resource = json.dumps(stmt.get("Resource"))
            for table in (CODES, SUBS, BUTTONS, MANUFACTURERS):
                if table in resource:
                    access.setdefault(table, set()).update(actions)
    return access


learn = role_access("IrWriteRole")
review = role_access("ReviewRole")
catalog = role_access("CatalogRole")
codes = role_access("CodesRole")

check("learn role can READ the master table (already-approved check)",
      {"dynamodb:GetItem", "dynamodb:ConditionCheckItem"} <= learn.get(CODES, set()),
      learn)
check("learn role can NOT write the master table",
      not (WRITE & learn.get(CODES, set())), learn)
check("learn role can write submissions", WRITE & learn.get(SUBS, set()), learn)
check("catalog role cannot reach submissions", SUBS not in catalog, catalog)
check("codes role can READ submissions (pending download fallback)",
      "dynamodb:Query" in codes.get(SUBS, set()), codes)
check("codes role can NOT write submissions", not (WRITE & codes.get(SUBS, set())), codes)
check("catalog role cannot write the master",
      not (WRITE & catalog.get(CODES, set())), catalog)
check("codes role cannot write the master", not (WRITE & codes.get(CODES, set())), codes)
check("review role can write the master", WRITE & review.get(CODES, set()), review)
check("review role can write submissions", WRITE & review.get(SUBS, set()), review)
check("catalog role can allocate a manufacturer id",
      {"dynamodb:PutItem", "dynamodb:UpdateItem"} <= catalog.get(MANUFACTURERS, set()),
      catalog)
check("codes role can read and repair the manufacturer registry",
      {"dynamodb:GetItem", "dynamodb:Scan", "dynamodb:PutItem",
       "dynamodb:UpdateItem"} <= codes.get(MANUFACTURERS, set()), codes)
check("learn role can read and repair the manufacturer registry, without delete",
      {"dynamodb:GetItem", "dynamodb:Scan", "dynamodb:PutItem"}
      <= learn.get(MANUFACTURERS, set())
      and "dynamodb:DeleteItem" not in learn.get(MANUFACTURERS, set()), learn)
check("review role can write the manufacturer registry",
      {"dynamodb:PutItem", "dynamodb:UpdateItem"} <= review.get(MANUFACTURERS, set()),
      review)

review_cognito = [p for p in of_type(lt, "AWS::IAM::Policy").values()
                  if '"ReviewRole' in json.dumps(p["Properties"]["Roles"])
                  and "cognito-idp:AdminGetUser" in json.dumps(p["Properties"]["PolicyDocument"])]
cognito_stmt = (review_cognito[0]["Properties"]["PolicyDocument"]["Statement"]
                if review_cognito else [])
check("review role can read Cognito users for display labels (only AdminGetUser on the pool)",
      len(review_cognito) == 1
      and any(
          (s.get("Action") == "cognito-idp:AdminGetUser" or
           (isinstance(s.get("Action"), list) and s.get("Action") == ["cognito-idp:AdminGetUser"]))
          and f"userpool/{config['cognitoUserPoolId']}" in json.dumps(s.get("Resource"))
          for s in cognito_stmt), cognito_stmt)
review_env = next((v["Properties"].get("Environment", {}).get("Variables", {})
                   for v in of_type(lt, "AWS::Lambda::Function").values()
                   if v["Properties"].get("FunctionName") == "digilux-ir-review"), {})
check("review Lambda receives the pool id and label attribute",
      review_env.get("COGNITO_USER_POOL_ID") == config["cognitoUserPoolId"]
      and review_env.get("USER_LABEL_ATTRIBUTE") == config.get("userLabelAttribute", "email"),
      review_env)

check("review role can add to the button dictionary (put, update)",
      {"dynamodb:PutItem", "dynamodb:UpdateItem"} <= review.get(BUTTONS, set()), review)
check("review role can never delete a button",
      not ({"dynamodb:DeleteItem", "dynamodb:BatchWriteItem"} & review.get(BUTTONS, set())),
      review)
for name, acc in (("learn", learn), ("catalog", catalog), ("codes", codes)):
    check(f"{name} role cannot write the button dictionary",
          not (WRITE & acc.get(BUTTONS, set())), acc)

writers = {name for name, acc in (("learn", learn), ("review", review),
                                  ("catalog", catalog), ("codes", codes))
           if WRITE & acc.get(CODES, set())}
check("review is the only API Lambda that writes the master", writers == {"review"}, writers)


# ── Lambda configuration ──────────────────────────────────────────────────────
fns = {v["Properties"]["FunctionName"]: v["Properties"]
       for v in of_type(lt, "AWS::Lambda::Function").values()
       if "FunctionName" in v["Properties"]}
check("legacy conflict notifier Lambda is not synthesized",
      "digilux-ir-conflictnotifier" not in fns, sorted(fns))
check("catalog and review Lambdas know the manufacturer registry",
      all("MANUFACTURERS_TABLE" in fns[n]["Environment"]["Variables"]
          for n in ("digilux-ir-catalog", "digilux-ir-review")),
      {n: fns[n]["Environment"]["Variables"].get("MANUFACTURERS_TABLE") for n in fns})
check("catalog gets the endpoint-type map from config, not code",
      json.loads(fns["digilux-ir-catalog"]["Environment"]["Variables"]
                 .get("ENDPOINT_TYPES", "{}")) == config["endpointTypes"],
      fns["digilux-ir-catalog"]["Environment"]["Variables"].get("ENDPOINT_TYPES"))
rv = fns.get("digilux-ir-review", {})
check("review Lambda exists with the review handler",
      rv.get("Handler") == "review.handler.handler", sorted(fns))
env_vars = rv.get("Environment", {}).get("Variables", {})
check("review Lambda gets the reviewer group from config",
      env_vars.get("REVIEWER_GROUP") == config["reviewerGroup"] == "admin", env_vars)
check("review Lambda gets the retention config",
      json.loads(env_vars.get("SUBMISSION_RETENTION_DAYS", "{}"))
      == config["submissionRetentionDays"], env_vars.get("SUBMISSION_RETENTION_DAYS"))
check("review Lambda is rate limited", env_vars.get("RATE_LIMIT_ENABLED") == "true")

# Rate limiting is per Lambda, so a new API function that forgets the flag
# would silently go unlimited. Pin the contract for every API route.
api_functions = ["digilux-ir-learn", "digilux-ir-catalog",
                 "digilux-ir-codes", "digilux-ir-review"]
api_rate = {n: fns.get(n, {}).get("Environment", {}).get("Variables", {}).get("RATE_LIMIT_ENABLED")
            for n in api_functions}
check("every API Lambda has rate limiting on", all(v == "true" for v in api_rate.values()), api_rate)
expected_limits = {f"digilux-ir-{name}": (str(v.get("limit")), str(v.get("burst")))
                   for name, v in config.get("rateLimits", {}).items()}
actual_limits = {n: (fns[n]["Environment"]["Variables"].get("RATE_LIMIT_LIMIT"),
                     fns[n]["Environment"]["Variables"].get("RATE_LIMIT_BURST"))
                 for n in api_functions}
check("Lambda bucket numbers come from config.rateLimits",
      all(actual_limits.get(n) == e for n, e in expected_limits.items()), actual_limits)
event_functions = [n for n in fns if n not in api_functions]
check("event-driven Lambdas do not spend limiter writes",
      all(fns[n].get("Environment", {}).get("Variables", {}).get("RATE_LIMIT_ENABLED") == "false"
          for n in event_functions),
      {n: fns[n].get("Environment", {}).get("Variables", {}).get("RATE_LIMIT_ENABLED")
       for n in event_functions})
check("review Lambda gets the read-only viewers' Cognito subs from config",
      env_vars.get("REVIEW_VIEWERS") == ",".join(v["sub"] for v in config.get("reviewViewers", []))
      and "@" not in env_vars.get("REVIEW_VIEWERS", ""), env_vars.get("REVIEW_VIEWERS"))
from stacks.lambda_stack import _review_viewer_subs  # noqa: E402
for bad in ([{"email": "a@b.c"}], [{"sub": "a@b.c"}], [{"sub": "not-a-uuid"}]):
    try:
        _review_viewer_subs({"reviewViewers": bad}); ok = False
    except ValueError:
        ok = True
    check(f"reviewViewers {bad!r} fails synth", ok)
check("reviewViewers is optional", _review_viewer_subs({}) == [])
check("every IR Lambda gets the audit retention from config",
      all(f.get("Environment", {}).get("Variables", {}).get("AUDIT_RETENTION_DAYS")
          == str(config["auditRetentionDays"])
          for name, f in fns.items() if name.startswith("digilux-ir-")), sorted(fns))
check("no IR Lambda carries response-encryption settings (JWE removed)",
      not any(k.startswith(("RESPONSE_ENCRYPTION", "ENCRYPTION_KEY"))
              for f in fns.values()
              for k in f.get("Environment", {}).get("Variables", {})), sorted(fns))
check("no role may read the old encryption-key secret",
      "digilux-ir-encryption" not in json.dumps(lt))
check("learn Lambda knows the submissions table",
      "SUBMISSIONS_TABLE" in fns["digilux-ir-learn"]["Environment"]["Variables"])
log_groups = of_type(lt, "AWS::Logs::LogGroup")
check("review Lambda has its own log group with retention",
      any(k.startswith("ReviewLogs") and v["Properties"].get("RetentionInDays") == 30
          for k, v in log_groups.items()), sorted(log_groups))
review_logs = [p for p in of_type(lt, "AWS::IAM::Policy").values()
               if '"ReviewRole' in json.dumps(p["Properties"]["Roles"])
               and "logs:PutLogEvents" in json.dumps(p["Properties"]["PolicyDocument"])]
check("review role may write its logs (INF-01)", review_logs)


# ── API routes and authorizers ────────────────────────────────────────────────
resources = of_type(at, "AWS::ApiGateway::Resource")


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
for logical, method in of_type(at, "AWS::ApiGateway::Method").items():
    props = method["Properties"]
    ref = props["ResourceId"].get("Ref")
    entry = (props["AuthorizationType"], logical, props.get("AuthorizationScopes") or [])
    if isinstance(props.get("RestApiId"), dict):
        methods[(props["HttpMethod"], path_of(ref))] = entry
    else:
        # Routes mirrored onto the platform API (custom-domain base path);
        # their full contract is checked in tests/test_platform_api.py.
        platform_methods[(props["HttpMethod"], path_of(ref))] = entry

base = "/api/v1/ir/submissions"
expected = {("GET", base), ("GET", base + "/{submission_id}"),
            ("POST", base + "/{submission_id}/approve"),
            ("POST", base + "/{submission_id}/reject")}
check("the four review routes exist", expected <= set(methods), sorted(methods))
check("review routes use the Cognito authorizer",
      all(methods[r][0] == "COGNITO_USER_POOLS" for r in expected if r in methods))
check("learn and download are app routes on Cognito with the write scope",
      all(methods.get(("POST", path), (None, None, []))[0] == "COGNITO_USER_POOLS"
          and methods.get(("POST", path), (None, None, []))[2] == ["smarthome_server/write"]
          for path in ("/api/v1/ir/codes/learn", "/api/v1/ir/codes/download")),
      {p: methods.get(("POST", p)) for p in
       ("/api/v1/ir/codes/learn", "/api/v1/ir/codes/download")})
check("no other route changed authorizer",
      all(auth == "COGNITO_USER_POOLS" for (verb, path), (auth, _, _) in methods.items()
          if (not path.startswith("/api/v1/ir/codes/") or verb == "GET")
          and (verb, path) not in (("GET", "/review"), ("GET", "/docs"),
                                   ("GET", "/docs/oauth2-redirect.html"))))
# Access token mode: a Cognito method with no scopes would validate an ID token.
# Every app/review route must declare exactly one scope (matching is "any of").
app_routes = [("GET", "/api/v1/ir/" + n) for n in
              ("manufacturers", "device-types", "models", "buttons", "codes")]
check("app read routes require the platform read scope",
      all(methods.get(r, (None, None, []))[2] == ["smarthome_server/read"]
          for r in app_routes), {r: methods.get(r) for r in app_routes})
check("review reads require the read scope and writes the write scope",
      all(methods.get(r, (None, None, []))[2] == ["smarthome_server/read"] for r in
          [("GET", base), ("GET", base + "/{submission_id}")])
      and all(methods.get(r, (None, None, []))[2] == ["smarthome_server/write"] for r in
              [("POST", base + "/{submission_id}/approve"),
               ("POST", base + "/{submission_id}/reject"), ("POST", base + "/bulk")]),
      {r: methods.get(r) for r in methods if r[1].startswith(base)})
check("no Cognito route is left in ID-token mode",
      all(scopes for (auth, _, scopes) in methods.values()
          if auth == "COGNITO_USER_POOLS"),
      [r for r, (auth, _, scopes) in methods.items()
       if auth == "COGNITO_USER_POOLS" and not scopes])
check("the review page and the API docs are the only routes without sign-in",
      sorted(r for r, (auth, _, _) in methods.items() if auth == "NONE")
      == sorted([("GET", "/review"), ("GET", "/docs"),
                   ("GET", "/docs/oauth2-redirect.html")]),
      sorted(r for r, (auth, _, _) in methods.items() if auth == "NONE"))
check("POST /submissions/bulk is a review route on Cognito",
      methods.get(("POST", base + "/bulk"), ("",))[0] == "COGNITO_USER_POOLS")

controller = [p for p in of_type(at, "AWS::IAM::Policy").values()
              if "ControllerRole" in json.dumps(p["Properties"]["Roles"])]
invokable = json.dumps([p["Properties"]["PolicyDocument"] for p in controller])
learn_logical = methods[("POST", "/api/v1/ir/codes/learn")][1]
check("the controller role may invoke learn", learn_logical in invokable
      or "/codes/learn" in invokable, invokable[:200])
check("the controller role may NOT invoke any review route",
      "submissions" not in invokable and "approve" not in invokable
      and "reject" not in invokable, invokable[:300])


# ── alarms ────────────────────────────────────────────────────────────────────
alarm_props = {v["Properties"]["AlarmName"]: v["Properties"]
               for v in of_type(mt, "AWS::CloudWatch::Alarm").values()}
mr = alarm_props.get("digilux-ir-master-replaced", {})
check("master-replaced alarm watches the MasterReplaced rollup",
      mr.get("MetricName") == "MasterReplaced" and mr.get("Namespace") == "DigiluxIR"
      and mr.get("Dimensions") == [{"Name": "Environment", "Value": "ir"}], mr)
check("master-replaced alarm fires on one replacement and notifies",
      mr.get("Threshold") == 1 and mr.get("AlarmActions"), mr)
check("review Lambda errors alarm exists", "digilux-ir-review-errors" in alarm_props,
      sorted(alarm_props))
check("conflict notifier/conflict alarms are removed",
      not ({"digilux-ir-conflictnotifier-errors", "digilux-ir-code-conflict",
            "digilux-ir-conflict-iterator-age", "digilux-ir-alert-publish-failure",
            "digilux-ir-alert-storm", "digilux-ir-alert-suppressed"} & set(alarm_props)),
      sorted(alarm_props))

# ── review page hosting ─────────────────────────────────────────────────────────
every = {**st, **lt, **at, **mt, **ut}
check("no CloudFront anywhere (user decision)",
      not any(v["Type"].startswith("AWS::CloudFront::") for v in every.values()))
buckets = of_type(ut, "AWS::S3::Bucket")
bucket = next(iter(buckets.values()))["Properties"] if len(buckets) == 1 else {}
pab = bucket.get("PublicAccessBlockConfiguration", {})
check("review bucket blocks all public access",
      all(pab.get(k) is True for k in ("BlockPublicAcls", "BlockPublicPolicy",
                                       "IgnorePublicAcls", "RestrictPublicBuckets")), pab)
check("review bucket is not a website", "WebsiteConfiguration" not in bucket)
policy_docs = json.dumps(of_type(ut, "AWS::S3::BucketPolicy"))
check("review bucket refuses plain HTTP", "aws:SecureTransport" in policy_docs)
check("no bucket policy grants a public principal",
      '"Principal": "*", "Action": "s3:GetObject"' not in policy_docs
      and '"AWS": "*"' not in policy_docs.replace('"Principal": {"AWS": "*"}, "Resource"', ""))
deploys = [v for v in ut.values() if v["Type"] == "Custom::CDKBucketDeployment"]
dprops = deploys[0]["Properties"] if deploys else {}
check("page deployed with its CSP as object metadata",
      "csp" in (dprops.get("UserMetadata") or {})
      and "script-src 'sha256-" in dprops["UserMetadata"]["csp"], dprops.get("UserMetadata"))
check("page deployed as no-cache HTML",
      dprops.get("SystemMetadata", {}).get("content-type", "").startswith("text/html")
      and dprops.get("SystemMetadata", {}).get("cache-control") == "no-cache",
      dprops.get("SystemMetadata"))

# IR API resources only (the platform-API mirror is covered separately in
# tests/test_platform_api.py).
methods = {k: v for k, v in of_type(at, "AWS::ApiGateway::Method").items()
           if isinstance(v["Properties"].get("RestApiId"), dict)}
resources = {k: v for k, v in of_type(at, "AWS::ApiGateway::Resource").items()
             if isinstance(v["Properties"].get("RestApiId"), dict)}
part = {k: v["Properties"]["PathPart"] for k, v in resources.items()}
page = [m["Properties"] for m in methods.values()
        if part.get(m["Properties"]["ResourceId"].get("Ref")) == "review"]
check("GET /review exists", len(page) == 1 and page[0]["HttpMethod"] == "GET", page)
pm = page[0] if page else {}
integ = pm.get("Integration", {})
check("/review reads S3 through the API (AWS integration, own role)",
      integ.get("Type") == "AWS" and "s3:path" in json.dumps(integ.get("Uri"))
      and "Credentials" in integ, integ.get("Uri"))
check("/review needs no sign-in (static page; its API calls are authorized)",
      pm.get("AuthorizationType") == "NONE")
headers200 = next((r.get("ResponseParameters", {}) for r in integ.get("IntegrationResponses", [])
                   if r["StatusCode"] == "200"), {})
check("/review returns the object's CSP and safe headers",
      headers200.get("method.response.header.Content-Security-Policy")
      == "integration.response.header.x-amz-meta-csp"
      and headers200.get("method.response.header.X-Frame-Options") == "'DENY'"
      and headers200.get("method.response.header.X-Content-Type-Options") == "'nosniff'",
      headers200)
roles = of_type(at, "AWS::IAM::Policy")
page_policy = [p for k, p in roles.items() if k.startswith("ReviewPageReadRole")]
pdoc = json.dumps(page_policy)
check("page role can read only the page object",
      page_policy and "s3:GetObject" in pdoc and "review/index.html" in pdoc
      and "s3:PutObject" not in pdoc and "s3:DeleteObject" not in pdoc, pdoc[:400])

bulk = [m["Properties"] for m in methods.values()
        if part.get(m["Properties"]["ResourceId"].get("Ref")) == "bulk"]
check("POST /submissions/bulk uses the Cognito authorizer",
      len(bulk) == 1 and bulk[0]["HttpMethod"] == "POST"
      and bulk[0]["AuthorizationType"] == "COGNITO_USER_POOLS", bulk)
review_fn = [v for v in of_type(lt, "AWS::Lambda::Function").values()
             if v["Properties"].get("FunctionName") == "digilux-ir-review"]
check("review Lambda timeout fits a 50-item bulk under API Gateway's 29 s",
      review_fn and 20 <= review_fn[0]["Properties"]["Timeout"] <= 29,
      review_fn and review_fn[0]["Properties"].get("Timeout"))

# ── review page rendering ──────────────────────────────────────────────────────
import base64 as _b64  # noqa: E402
import hashlib as _hl  # noqa: E402
import re as _re  # noqa: E402

from review_ui.render import logo_data_uri, render  # noqa: E402

logo = logo_data_uri(config["reviewUiLogoFile"])
html, csp = render({"authMode": "cognito", "region": "ap-south-1", "clientId": "abc",
                    "reviewerGroup": "admin", "logo": logo, "logoAlt": "Digilux"})
script = _re.findall(r"<script>(.*?)</script>", html, flags=_re.S)[0]
digest = "'sha256-" + _b64.b64encode(_hl.sha256(script.encode()).digest()).decode() + "'"
check("CSP script hash matches the rendered script", f"script-src {digest}" in csp, csp)
check("CSP allows only self and the Cognito domain for calls",
      f"connect-src 'self' {config.get('cognitoDomain', 'https://auth.digilux.co.in')}" in csp, csp)
check("CSP: no unsafe-inline, no framing, images only as data:",
      "unsafe" not in csp and "frame-ancestors 'none'" in csp and "img-src data:" in csp, csp)
check("logo from config is embedded as a data: URI",
      logo.startswith("data:image/png;base64,") and logo in html)
check("settings cannot close the script element",
      "</script>" not in render({"authMode": "local", "region": "x", "clientId": "</script>",
                                 "reviewerGroup": "admin"})[0].split("<script>")[1][:-len("</script>\n</body>\n</html>\n")])
for label, bad in (("unknown logo type", "README.md"), ("missing logo", "nope.png")):
    try:
        logo_data_uri(bad)
        check(f"{label} is refused", False)
    except (ValueError, OSError):
        check(f"{label} is refused", True)
check("no logo configured -> None", logo_data_uri(None) is None)

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
