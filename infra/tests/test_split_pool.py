"""Split reviewer pool (cognitoAdminPoolId) — synth, bundle, deploy, permissions.

Run: ./.venv/bin/python tests/test_split_pool.py
No AWS calls: CDK synthesis runs locally and the deployer/permission checks
use in-memory fakes. Pins the Honeywell QA shape: app users in one Cognito
pool, reviewers/admins in a separate pool (`cognitoAdminPoolId`).
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "deploy"))
sys.path.insert(0, ROOT)

from botocore.exceptions import ClientError  # noqa: E402

import build_release as br  # noqa: E402
import check_permissions as cp  # noqa: E402
import deploy as dp  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {str(extra)[:400]}")


ACCOUNT = "190865905868"
REGION = "us-east-1"
PREFIX = "honeywell-ir"
APP_POOL = "us-east-1_DuegVptxS"
ADMIN_POOL = "us-east-1_qmUdyD7EP"
ADMIN_CLIENT = "admin-client-123"
BUCKET = "hon-nucleus-shared-qa"
ORIGIN = f"https://{BUCKET}.s3.us-east-1.amazonaws.com"
PAGE_URL = f"{ORIGIN}/ir-review/index.html"
API_ROOT = "https://api.nucleusqa.honeywell.com/api/v1/ir"

CONFIG = {
    "account": ACCOUNT, "region": REGION, "namePrefix": PREFIX,
    "apiStageName": "api",
    "features": {"review": True, "docs": False, "alarms": False, "metrics": False},
    "cognitoUserPoolId": APP_POOL,
    "cognitoAdminPoolId": ADMIN_POOL,
    "cognitoDomain": "https://auth.admin.example.com",
    "reviewUiCognitoClientId": ADMIN_CLIENT,
    "reviewerGroup": "admin",
    "reviewUiLogoAlt": "Honeywell",
    "reviewUiPublic": {"bucket": BUCKET, "region": REGION, "prefix": "ir-review"},
    "readScope": "smarthome_server/read",
    "writeScope": "smarthome_server/write",
    "deviceDataTable": "digilux_device_data",
    "deviceInventoryTable": "digilux_device_data",
    "paginationSecret": f"{PREFIX}-pagination",
    "platformApi": {
        "domainName": "api.nucleusqa.honeywell.com",
        "restApiId": "3uch7iu3k5", "rootResourceId": "r7xsfzi60j",
        "v1ResourceId": "kzizx8", "stageName": "api",
    },
    "alertEmails": [],
}
BASE = os.path.join(ROOT, "config", "dev.json")

merged = br.merge_config(CONFIG, BASE)
check("merged config keeps the admin pool id",
      merged.get("cognitoAdminPoolId") == ADMIN_POOL, merged.get("cognitoAdminPoolId"))
check("split-pool profile still deploys three stacks",
      br.stack_order(merged) == ("storage", "lambda", "api"), br.stack_order(merged))

for label, patch in (
        ("bad admin pool id", {"cognitoAdminPoolId": "not-a-pool"}),
        ("wrong admin pool region", {"cognitoAdminPoolId": "ap-south-1_ABC123"}),
        ("admin pool without review/docs",
         {"cognitoAdminPoolId": ADMIN_POOL,
          "features": {"review": False, "docs": False, "alarms": False, "metrics": False}})):
    try:
        br.validate_config({**merged, **patch})
        check(f"validation rejects {label}", False)
    except ValueError:
        check(f"validation rejects {label}", True)

# ── real bundle build (local CDK synth, no AWS) ─────────────────────────────

tmp_obj = tempfile.TemporaryDirectory()
tmp = Path(tmp_obj.name)
config_path = tmp / "client.json"
config_path.write_text(json.dumps(CONFIG))
bundle_dir = tmp / "bundle"
manifest = br.build_bundle(config_path, bundle_dir)
check("bundle records the public review page URL",
      (manifest.get("review_ui_page") or {}).get("url") == PAGE_URL,
      manifest.get("review_ui_page"))

page_text = (bundle_dir / "review" / "index.html").read_text()
check("review page uses the admin catalog prefix in split mode",
      '"adminCatalogPrefix": "/admin"' in page_text and "CATALOG_PREFIX" in page_text
      and "digilux" not in page_text.lower())

api_tpl = json.loads((bundle_dir / "templates" / "api.json").read_text())
api_text = (bundle_dir / "templates" / "api.json").read_text()
check("split-pool API template exceeds CloudFormation's inline TemplateBody "
      "limit (deploy uses TemplateURL)",
      dp.template_body_too_large(api_text), len(api_text))
resources = {k: v["Properties"] for k, v in api_tpl["Resources"].items()
             if v["Type"] == "AWS::ApiGateway::Resource"}
methods = {k: v["Properties"] for k, v in api_tpl["Resources"].items()
           if v["Type"] == "AWS::ApiGateway::Method"}
authorizers = {k: v["Properties"] for k, v in api_tpl["Resources"].items()
               if v["Type"] == "AWS::ApiGateway::Authorizer"}
admin_auth = next((k for k, v in authorizers.items()
                   if str(v.get("Name", "")).endswith("-admin-authorizer")), None)
app_auth = next((k for k, v in authorizers.items()
                 if str(v.get("Name", "")).endswith("-cognito-authorizer")), None)
check("dedicated IR API has app-pool and admin-pool authorizers",
      admin_auth is not None and app_auth is not None
      and ADMIN_POOL in json.dumps(authorizers[admin_auth])
      and APP_POOL in json.dumps(authorizers[app_auth])
      and ADMIN_POOL not in json.dumps(authorizers[app_auth]),
      {k: v.get("ProviderARNs") for k, v in authorizers.items()})


def path_of(logical):
    props = resources[logical]
    parent = props["ParentId"]
    part = props["PathPart"]
    if isinstance(parent, dict) and parent.get("Ref") in resources:
        return path_of(parent["Ref"]).rstrip("/") + "/" + part
    return "/" + part


dedicated = {}
for m in methods.values():
    rid = m.get("ResourceId")
    if isinstance(m.get("RestApiId"), dict) and isinstance(rid, dict) \
            and rid.get("Ref") in resources:
        key = (m["HttpMethod"], path_of(rid["Ref"]))
        dedicated[key] = m.get("AuthorizerId", {}).get("Ref")

admin_paths = {
    ("GET", "/api/v1/ir/submissions"),
    ("GET", "/api/v1/ir/submissions/{submission_id}"),
    ("POST", "/api/v1/ir/submissions/{submission_id}/approve"),
    ("POST", "/api/v1/ir/submissions/{submission_id}/reject"),
    ("POST", "/api/v1/ir/submissions/bulk"),
    ("GET", "/api/v1/ir/stats"),
    ("GET", "/api/v1/ir/admin/manufacturers"),
    ("GET", "/api/v1/ir/admin/buttons"),
}
app_paths = {
    ("GET", "/api/v1/ir/manufacturers"), ("GET", "/api/v1/ir/buttons"),
    ("GET", "/api/v1/ir/device-types"), ("GET", "/api/v1/ir/models"),
    ("GET", "/api/v1/ir/codes"), ("POST", "/api/v1/ir/codes/download"),
    ("POST", "/api/v1/ir/codes/learn"),
}
check("review, stats and admin catalog routes use the admin authorizer",
      all(dedicated.get(p) == admin_auth for p in admin_paths),
      {p: dedicated.get(p) for p in sorted(admin_paths)})
check("app routes keep the app-pool authorizer",
      all(dedicated.get(p) == app_auth for p in app_paths),
      {p: dedicated.get(p) for p in sorted(app_paths)})
options = [k for k in dedicated if k[0] == "OPTIONS"]
check("CORS preflight covers the review + admin catalog routes only "
      "(10 paths, no auth)", len(options) == 10 and all(
          dedicated.get(k) is None for k in options), sorted(k[1] for k in options))

platform_paths = set()
for m in methods.values():
    rid = m.get("ResourceId")
    if m.get("RestApiId") == "3uch7iu3k5" and isinstance(rid, dict) \
            and rid.get("Ref") in resources:
        platform_paths.add((m["HttpMethod"], path_of(rid["Ref"])))
check("platform mirror excludes review/stats/admin routes in split mode",
      not any(p[1].startswith(("/ir/submissions", "/ir/stats", "/ir/admin"))
              for p in platform_paths)
      and ("POST", "/ir/codes/learn") in platform_paths,
      sorted(p[1] for p in platform_paths))

lambda_tpl = json.loads((bundle_dir / "templates" / "lambda.json").read_text())
review_fn = next(v["Properties"] for v in lambda_tpl["Resources"].values()
                 if v["Type"] == "AWS::Lambda::Function"
                 and v["Properties"].get("FunctionName") == f"{PREFIX}-review")
review_env = review_fn["Environment"]["Variables"]
check("review Lambda knows both pools (app for submitters, admin for reviewers)",
      review_env.get("COGNITO_USER_POOL_ID") == APP_POOL
      and review_env.get("COGNITO_ADMIN_USER_POOL_ID") == ADMIN_POOL, review_env)
role_docs = json.dumps(lambda_tpl["Resources"])
check("review role can AdminGetUser in both pools",
      "cognito-idp:AdminGetUser" in role_docs
      and f"userpool/{APP_POOL}" in role_docs
      and f"userpool/{ADMIN_POOL}" in role_docs)

# ── permission manifest: admin-pool entries ──────────────────────────────────

entries = cp.expand_manifest(cp.load_manifest(), merged)
admin_resources = [r for e in entries for r in e["resources"]
                   if ADMIN_POOL in r]
admin_actions = {a for e in entries if any(ADMIN_POOL in r for r in e["resources"])
                 for a in e["actions"]}
check("manifest scopes admin-pool Cognito actions to the admin pool",
      {"cognito-idp:DescribeUserPool", "cognito-idp:DescribeUserPoolClient",
       "cognito-idp:UpdateUserPoolClient"} <= admin_actions
      and all(r.endswith(f"userpool/{ADMIN_POOL}") for r in admin_resources),
      admin_actions)
single = {**merged}
single.pop("cognitoAdminPoolId")
single_entries = cp.expand_manifest(cp.load_manifest(), single)
check("single-pool config carries no admin-pool resources",
      not any(ADMIN_POOL in r for e in single_entries for r in e["resources"]))

# ── deployer + preflight fakes ───────────────────────────────────────────────


def err(code, message="nope", status=None):
    response = {"Error": {"Code": code, "Message": message}}
    if status is not None:
        response["ResponseMetadata"] = {"HTTPStatusCode": status}
    return ClientError(response, "Fake")


class FakeCognito:
    def __init__(self):
        self.callbacks = ["https://app.example.com/callback"]
        self.described = []
        self.updated = []

    def describe_user_pool(self, UserPoolId):
        return {"UserPool": {"Id": UserPoolId}}

    def list_resource_servers(self, UserPoolId, MaxResults=50):
        return {"ResourceServers": [{"Identifier": "smarthome_server",
                                     "Scopes": [{"ScopeName": "read"},
                                                {"ScopeName": "write"}]}]}

    def describe_user_pool_client(self, UserPoolId, ClientId):
        self.described.append((UserPoolId, ClientId))
        return {"UserPoolClient": {"ClientId": ClientId,
                                   "CallbackURLs": list(self.callbacks)}}

    def update_user_pool_client(self, UserPoolId, ClientId, CallbackURLs):
        self.updated.append((UserPoolId, ClientId, list(CallbackURLs)))
        self.callbacks = list(CallbackURLs)
        return {"UserPoolClient": {"ClientId": ClientId,
                                   "CallbackURLs": self.callbacks}}


class FakeDdb:
    def describe_table(self, TableName):
        return {"Table": {"TableName": TableName}}


class FakeSm:
    def describe_secret(self, SecretId):
        raise err("ResourceNotFoundException", "not found")


class FakeCfn:
    def __init__(self):
        self.stacks = {}

    def describe_stacks(self, StackName):
        if StackName not in self.stacks:
            raise err("ValidationError", f"Stack with id {StackName} does not exist")
        return {"Stacks": [self.stacks[StackName]]}


class FakeS3:
    def head_bucket(self, Bucket):
        return {}


cognito = FakeCognito()
clients = {"cognito": cognito, "ddb": FakeDdb(), "sm": FakeSm(),
           "cfn": FakeCfn(), "s3": FakeS3()}
prereq = cp.check_prerequisites(merged, clients, {
    "account": ACCOUNT, "arn": f"arn:aws:iam::{ACCOUNT}:user/engineer"})
rows = {p["name"]: p for p in prereq}
check("preflight checks the admin pool and its scopes",
      rows.get("Admin Cognito user pool", {}).get("status") == "ok"
      and rows.get("Admin Cognito OAuth resource server/scopes", {}).get("status") == "ok",
      sorted(rows))
check("preflight checks the review app client in the admin pool",
      rows.get("Cognito app client", {}).get("status") == "ok"
      and ADMIN_POOL in rows.get("Cognito app client", {}).get("detail", "")
      and (ADMIN_POOL, ADMIN_CLIENT) in cognito.described,
      (rows.get("Cognito app client"), cognito.described))

cog2 = FakeCognito()
dp.update_app_client_callbacks(cog2, merged, PAGE_URL, None)
check("callback update targets the admin pool and its review client",
      len(cog2.updated) == 1
      and cog2.updated[0][0] == ADMIN_POOL and cog2.updated[0][1] == ADMIN_CLIENT
      and PAGE_URL in cog2.updated[0][2], cog2.updated)
single_cfg = {k: v for k, v in merged.items() if k != "cognitoAdminPoolId"}
cog3 = FakeCognito()
dp.update_app_client_callbacks(cog3, single_cfg, PAGE_URL, None)
check("single-pool callback update keeps using the app pool",
      cog3.updated and cog3.updated[0][0] == APP_POOL, cog3.updated)

# ── review page rendering without admin pool ─────────────────────────────────

single_html, _ = br.render_review_page(single_cfg)
check("single-pool page carries no admin catalog prefix",
      '"adminCatalogPrefix": ""' in single_html and "CATALOG_PREFIX" in single_html)

# ── labels resolve in both pools ─────────────────────────────────────────────

sys.path.insert(0, os.path.join(ROOT, "lambda"))
from ir_shared import directory  # noqa: E402


class FakeIdp:
    def admin_get_user(self, UserPoolId, Username):
        if UserPoolId == ADMIN_POOL and Username == "sub-admin":
            return {"Username": Username,
                    "UserAttributes": [{"Name": "email", "Value": "admin@example.com"}]}
        if UserPoolId == APP_POOL and Username == "sub-user":
            return {"Username": Username,
                    "UserAttributes": [{"Name": "email", "Value": "user@example.com"}]}
        raise err("UserNotFoundException")


saved_env = {k: os.environ.get(k) for k in
             ("COGNITO_USER_POOL_ID", "COGNITO_ADMIN_USER_POOL_ID")}
saved_factory = directory._client_instance
try:
    os.environ["COGNITO_USER_POOL_ID"] = APP_POOL
    os.environ["COGNITO_ADMIN_USER_POOL_ID"] = ADMIN_POOL
    directory._client_instance = lambda: FakeIdp()
    directory.reset_cache()
    labels = directory.labels(["sub-admin", "sub-user", "missing"])
    check("labels resolve submitter (app) and reviewer (admin pool) subs",
          labels == {"sub-admin": "admin@example.com",
                     "sub-user": "user@example.com"}, labels)
finally:
    directory._client_instance = saved_factory
    directory.reset_cache()
    for key, value in saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
tmp_obj.cleanup()
sys.exit(1 if FAIL else 0)
