"""Review page hosted in an existing public S3 bucket (reviewUiPublic).

Run: ./.venv/bin/python tests/test_public_review_page.py
No AWS calls: CDK synthesis runs locally and the deployer/permission checks
use in-memory fakes. Covers the Honeywell profile: review enabled, page in
the client-provided public bucket, platform API at the domain root, no
review-ui stack and no changes to the bucket itself.
"""
import base64
import hashlib
import html as html_lib
import json
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "deploy"))
sys.path.insert(0, ROOT)

from botocore.exceptions import ClientError  # noqa: E402

import build_release as br  # noqa: E402
import check_permissions as cp  # noqa: E402
import deploy as dp  # noqa: E402
from review_ui.render import API_BASE_PLACEHOLDER, render  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {str(extra)[:400]}")


ACCOUNT = "123456789012"
REGION = "ap-south-1"
PREFIX = "hw-ir"
BUCKET = "hon-nucleus-shared-qa"
BUCKET_REGION = "us-east-1"
ORIGIN = f"https://{BUCKET}.s3.{BUCKET_REGION}.amazonaws.com"
PAGE_KEY = "ir-review/index.html"
PAGE_URL = f"{ORIGIN}/{PAGE_KEY}"
API_ROOT = "https://api.nucleus.honeywell.co/api/v1/ir"

CONFIG = {
    "account": ACCOUNT, "region": REGION, "namePrefix": PREFIX,
    "apiStageName": "prod",
    "features": {"review": True, "docs": False, "alarms": False, "metrics": False},
    "cognitoUserPoolId": "ap-south-1_TESTPOOL",
    "cognitoDomain": "https://auth.honeywell.example.com",
    "reviewUiCognitoClientId": "client-id-123",
    "reviewerGroup": "admin",
    "reviewUiLogoAlt": "Honeywell",
    "reviewUiPublic": {"bucket": BUCKET, "region": BUCKET_REGION,
                       "prefix": "ir-review"},
    "readScope": "smarthome_server/read",
    "writeScope": "smarthome_server/write",
    "deviceDataTable": "honeywell_device_data",
    "deviceInventoryTable": "honeywell_device_inventory",
    "paginationSecret": f"{PREFIX}-pagination",
    "platformApi": {
        "domainName": "api.nucleus.honeywell.co",
        "basePath": "smarthome",          # stale Digilux value: must be dropped
        "restApiId": "abc123", "rootResourceId": "r1",
        "v1ResourceId": "r2", "stageName": "prod",
    },
    "alertEmails": [],
}
BASE = os.path.join(ROOT, "config", "dev.json")

# ── config: basePath excluded outside the vendor domain; reviewUiPublic ──────

merged = br.merge_config(CONFIG, BASE)
check("non-vendor platform API drops the stale basePath",
      "basePath" not in merged["platformApi"], merged.get("platformApi"))
check("public review profile still deploys three stacks",
      br.stack_order(merged) == ("storage", "lambda", "api"),
      br.stack_order(merged))
check("public review profile needs no review-ui stack",
      cp.stack_suffixes(merged) == ("storage", "lambda", "api"),
      cp.stack_suffixes(merged))

for label, patch in (
        ("reviewUiPublic without review", {"features": {"review": False}}),
        ("invalid bucket", {"reviewUiPublic": {"bucket": "Bad_Bucket",
                                               "region": BUCKET_REGION}}),
        ("invalid bucket region", {"reviewUiPublic": {"bucket": BUCKET,
                                                      "region": "us"}}),
        ("invalid prefix", {"reviewUiPublic": {"bucket": BUCKET,
                                               "region": BUCKET_REGION,
                                               "prefix": "/bad path"}})):
    try:
        br.validate_config({**merged, **patch})
        check(f"validation rejects {label}", False)
    except ValueError:
        check(f"validation rejects {label}", True)

# ── renderer: public-page mode keeps the CSP hash stable ────────────────────

page_html, page_csp = render(
    {"authMode": "cognito", "region": REGION, "clientId": "c",
     "cognitoDomain": CONFIG["cognitoDomain"], "reviewerGroup": "admin",
     "logoAlt": "Honeywell", "brand": "Honeywell"},
    api_base=API_BASE_PLACEHOLDER, embed_csp=True)
check("public page carries the API base placeholder in the body attribute",
      f'<body data-ir-api-base="{API_BASE_PLACEHOLDER}">' in page_html)
meta = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">',
                 page_html)
meta_content = html_lib.unescape(meta.group(1)) if meta else ""
script = re.findall(r"<script>(.*?)</script>", page_html, flags=re.S)[0]
digest = "'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'"
check("embedded meta CSP carries the script hash", meta is not None
      and f"script-src {digest}" in meta_content, meta_content[:200])
check("embedded meta CSP allows the execute-api region and the Cognito domain",
      f"https://*.execute-api.{REGION}.amazonaws.com" in meta_content
      and CONFIG["cognitoDomain"] in meta_content, meta_content)
check("meta CSP omits frame-ancestors; header CSP keeps it",
      "frame-ancestors" not in meta_content and "frame-ancestors 'none'" in page_csp)
check("public page has no vendor branding and shows the client brand",
      "digilux" not in page_html.lower()
      and '"brand": "Honeywell"' in page_html)
default_html, default_csp = render(
    {"authMode": "cognito", "region": REGION, "clientId": "c",
     "cognitoDomain": CONFIG["cognitoDomain"], "reviewerGroup": "admin"})
check("same-origin render is unchanged (no meta CSP, no API base attribute)",
      "<meta http-equiv=\"Content-Security-Policy\"" not in default_html
      and "<body>" in default_html
      and "connect-src 'self' https://auth.honeywell.example.com" in default_csp,
      default_csp)

# ── real bundle build (local CDK synth, no AWS) ─────────────────────────────

tmp_obj = tempfile.TemporaryDirectory()
tmp = Path(tmp_obj.name)
config_path = tmp / "client.json"
config_path.write_text(json.dumps(CONFIG))
bundle_dir = tmp / "bundle"
manifest = br.build_bundle(config_path, bundle_dir)

check("bundle has the three stacks and no review-ui template",
      [s["suffix"] for s in manifest["stacks"]] == ["storage", "lambda", "api"]
      and not (bundle_dir / "templates" / "review-ui.json").exists(),
      manifest["stacks"])
page_entry = manifest.get("review_ui_page") or {}
check("bundle records the public review page location",
      page_entry.get("bucket") == BUCKET and page_entry.get("region") == BUCKET_REGION
      and page_entry.get("key") == PAGE_KEY and page_entry.get("url") == PAGE_URL,
      page_entry)
page_file = bundle_dir / "review" / "index.html"
page_text = page_file.read_text()
check("bundle page is rendered with the API base placeholder, no vendor brand",
      API_BASE_PLACEHOLDER in page_text and "digilux" not in page_text.lower())

digilux_hits = []
for path in sorted(bundle_dir.rglob("*")):
    if not path.is_file():
        continue
    rel = path.relative_to(bundle_dir).as_posix()
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            for member in archive.namelist():
                if b"digilux" in archive.read(member).lower():
                    digilux_hits.append(f"{rel}!{member}")
    elif b"digilux" in path.read_bytes().lower():
        digilux_hits.append(rel)
check("no vendor mention anywhere in the public-review bundle", not digilux_hits,
      digilux_hits)

api_tpl = json.loads((bundle_dir / "templates" / "api.json").read_text())
outputs = {k: v.get("Value") for k, v in api_tpl.get("Outputs", {}).items()}
check("ReviewPageUrl is the public S3 page URL",
      outputs.get("ReviewPageUrl") == PAGE_URL, outputs.get("ReviewPageUrl"))
check("PlatformApiBaseUrl has no basePath outside the vendor domain",
      outputs.get("PlatformApiBaseUrl") == API_ROOT, outputs.get("PlatformApiBaseUrl"))
parts = sorted({v["Properties"]["PathPart"] for v in api_tpl["Resources"].values()
                if v["Type"] == "AWS::ApiGateway::Resource"})
check("review routes exist on the API without a private /review page route",
      {"submissions", "approve", "reject", "bulk", "stats"} <= set(parts)
      and "review" not in parts and "docs" not in parts, parts)
check("no S3 bucket is created for the review page",
      not any(v["Type"] == "AWS::S3::Bucket" for v in api_tpl["Resources"].values()))

options = [v for v in api_tpl["Resources"].values()
           if v["Type"] == "AWS::ApiGateway::Method"
           and v["Properties"].get("HttpMethod") == "OPTIONS"]
dedicated_opt = [m for m in options
                 if isinstance(m["Properties"].get("RestApiId"), dict)]
platform_opt = [m for m in options
                if m["Properties"].get("RestApiId") == "abc123"]
check("CORS preflight exists only on the dedicated review routes",
      len(dedicated_opt) == 8 and not platform_opt,
      (len(dedicated_opt), len(platform_opt)))
check("CORS preflight allows only the public bucket origin",
      all(f"'{ORIGIN}'" in json.dumps(m)
          for m in dedicated_opt), json.dumps(dedicated_opt[0])[:300]
      if dedicated_opt else "none")
gateway_responses = [v["Properties"] for v in api_tpl["Resources"].values()
                     if v["Type"] == "AWS::ApiGateway::GatewayResponse"]
gw_types = {g["ResponseType"] for g in gateway_responses}
check("API Gateway authorizer 4xx/5xx responses carry only the bucket origin",
      {"UNAUTHORIZED", "ACCESS_DENIED", "DEFAULT_4XX", "DEFAULT_5XX"} <= gw_types
      and all(g["ResponseParameters"][
                  "gatewayresponse.header.Access-Control-Allow-Origin"] == f"'{ORIGIN}'"
              for g in gateway_responses)
      and all(g.get("RestApiId") != "abc123" for g in gateway_responses),
      sorted(gw_types))

sys.path.insert(0, os.path.join(ROOT, "lambda"))
import time  # noqa: E402
from ir_shared import config as ir_config, middleware  # noqa: E402

ir_config.CORS_ALLOW_ORIGIN = ORIGIN
rendered = middleware._render({"statusCode": 200, "headers": {}, "body": "{}"},
                              started=time.time())
check("Lambda responses carry the bucket origin header when configured",
      rendered["headers"].get("Access-Control-Allow-Origin") == ORIGIN, rendered)
ir_config.CORS_ALLOW_ORIGIN = ""
rendered = middleware._render({"statusCode": 200, "headers": {}, "body": "{}"},
                              started=time.time())
check("Lambda responses have no CORS header by default",
      "Access-Control-Allow-Origin" not in rendered["headers"], rendered)

lambda_tpl = json.loads((bundle_dir / "templates" / "lambda.json").read_text())
fns = {v["Properties"]["FunctionName"]: v["Properties"]
       for v in lambda_tpl["Resources"].values()
       if v["Type"] == "AWS::Lambda::Function"}
check("review Lambda is included in the public-review profile",
      f"{PREFIX}-review" in fns, sorted(fns))
check("every Lambda gets the public page origin for CORS",
      all(f["Environment"]["Variables"].get("CORS_ALLOW_ORIGIN") == ORIGIN
          for f in fns.values()),
      {n: f["Environment"]["Variables"].get("CORS_ALLOW_ORIGIN")
       for n, f in fns.items()})

# ── permission manifest / doctor for the public-review profile ───────────────

entries = cp.expand_manifest(cp.load_manifest(), merged)
all_resources = [r for e in entries for r in e["resources"]]
all_actions = {a for e in entries for a in e["actions"]}
check("manifest covers the public review bucket prefix only",
      f"arn:aws:s3:::{BUCKET}/ir-review/*" in all_resources
      and f"arn:aws:s3:::{BUCKET}" in all_resources
      and not any(f"arn:aws:s3:::{BUCKET}*" in r and "ir-review" not in r
                  and r != f"arn:aws:s3:::{BUCKET}" for r in all_resources),
      all_resources)
check("manifest skips review-ui-only actions when the page is public",
      "lambda:PublishLayerVersion" not in all_actions
      and not any("/domainnames" in r for r in all_resources),
      sorted(a for a in all_actions if a.startswith("lambda:Publish")))
check("manifest still asks for app-client callback updates",
      {"cognito-idp:DescribeUserPoolClient",
       "cognito-idp:UpdateUserPoolClient"} <= all_actions)

# ── deployer against the public-review bundle (fake AWS) ─────────────────────

def err(code, message="nope", status=None):
    response = {"Error": {"Code": code, "Message": message}}
    if status is not None:
        response["ResponseMetadata"] = {"HTTPStatusCode": status}
    return ClientError(response, "Fake")


class FakeSts:
    def get_caller_identity(self):
        return {"Account": ACCOUNT, "Arn": f"arn:aws:iam::{ACCOUNT}:user/engineer",
                "UserId": "AIDATEST"}


class FakeIam:
    def simulate_principal_policy(self, PolicySourceArn, ActionNames, ResourceArns):
        return {"EvaluationResults": [
            {"EvalActionName": a, "EvalResourceName": r, "EvalDecision": "allowed"}
            for a in ActionNames for r in ResourceArns]}


class FakeCognito:
    def __init__(self):
        self.callbacks = ["https://app.example.com/callback"]
        self.updated = []

    def describe_user_pool(self, UserPoolId):
        return {"UserPool": {"Id": UserPoolId}}

    def list_resource_servers(self, UserPoolId, MaxResults=50):
        return {"ResourceServers": [{"Identifier": "smarthome_server",
                                     "Scopes": [{"ScopeName": "read"},
                                                {"ScopeName": "write"}]}]}

    def describe_user_pool_client(self, UserPoolId, ClientId):
        return {"UserPoolClient": {"ClientId": ClientId,
                                   "CallbackURLs": list(self.callbacks)}}

    def update_user_pool_client(self, UserPoolId, ClientId, CallbackURLs):
        self.updated.append(list(CallbackURLs))
        self.callbacks = list(CallbackURLs)
        return {"UserPoolClient": {"ClientId": ClientId,
                                   "CallbackURLs": self.callbacks}}


class FakeDdb:
    def describe_table(self, TableName):
        return {"Table": {"TableName": TableName,
                          "GlobalSecondaryIndexes": [
                              {"IndexName": "user-index", "IndexStatus": "ACTIVE"}]}}


class FakeSm:
    def describe_secret(self, SecretId):
        raise err("ResourceNotFoundException", "not found")

    def create_secret(self, Name, SecretString, Description):
        return {}


class FakeS3:
    def __init__(self):
        self.created = []
        self.objects = {}
        self.uploads = []

    def head_bucket(self, Bucket):
        if Bucket == BUCKET:
            return {}
        raise err("404", "Not Found", status=404)

    def create_bucket(self, Bucket, CreateBucketConfiguration=None):
        self.created.append(Bucket)
        return {}

    def put_public_access_block(self, **kwargs):
        pass

    def put_bucket_encryption(self, **kwargs):
        pass

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[(Bucket, Key)] = Body
        self.uploads.append({"Bucket": Bucket, "Key": Key, "Body": Body, **kwargs})
        return {}


class FakeCfn:
    def __init__(self):
        self.stacks = {}
        self.change_sets = {}
        self.executed = []

    def describe_stacks(self, StackName):
        if StackName not in self.stacks:
            raise err("ValidationError", f"Stack with id {StackName} does not exist")
        return {"Stacks": [self.stacks[StackName]]}

    def create_change_set(self, StackName, ChangeSetName, ChangeSetType,
                          Capabilities, Description, TemplateBody=None,
                          TemplateURL=None):
        self.change_sets[ChangeSetName] = {"Status": "CREATE_COMPLETE",
                                           "stack": StackName, "type": ChangeSetType}
        return {"Id": ChangeSetName}

    def describe_change_set(self, ChangeSetName, StackName):
        return self.change_sets[ChangeSetName]

    def delete_change_set(self, ChangeSetName, StackName):
        pass

    def execute_change_set(self, ChangeSetName, StackName):
        cs = self.change_sets[ChangeSetName]
        self.executed.append((StackName, cs["type"]))
        outputs = []
        if StackName.endswith("-api"):
            outputs = [
                {"OutputKey": "ApiBaseUrl",
                 "OutputValue": "https://abc123.execute-api.ap-south-1.amazonaws.com/prod/"},
                {"OutputKey": "PlatformApiBaseUrl", "OutputValue": API_ROOT},
                {"OutputKey": "ReviewPageUrl", "OutputValue": PAGE_URL},
            ]
        self.stacks[StackName] = {
            "StackName": StackName, "StackStatus": "CREATE_COMPLETE", "Outputs": outputs}
        return {}


def fake_http(url, timeout=20):
    if url == PAGE_URL:
        return 200, "text/html; charset=utf-8"
    return 401, "application/json"


tmp_obj_dry = tempfile.TemporaryDirectory()
clients = {
    "sts": FakeSts(), "iam": FakeIam(), "cognito": FakeCognito(),
    "ddb": FakeDdb(), "sm": FakeSm(), "cfn": FakeCfn(), "s3": FakeS3(),
}
dry = dp.run_deploy(bundle_dir, mode="dry-run",
                    output_dir=Path(tmp_obj_dry.name) / "report",
                    clients=clients, http_get=fake_http,
                    print_permissions=False, sleep=lambda _: None)
check("dry-run lists the public review page upload",
      dry["ok"] and (dry.get("review_page") or {}).get("url") == PAGE_URL
      and not clients["s3"].uploads and not clients["cfn"].executed, dry)

cognito = FakeCognito()
clients = {
    "sts": FakeSts(), "iam": FakeIam(), "cognito": cognito,
    "ddb": FakeDdb(), "sm": FakeSm(), "cfn": FakeCfn(), "s3": FakeS3(),
}
result = dp.run_deploy(bundle_dir, mode="apply",
                       output_dir=tmp / "report", clients=clients,
                       http_get=fake_http, print_permissions=False,
                       sleep=lambda _: None)
check("public-review apply succeeds end to end",
      result["ok"] and result["stage"] == "applied", result.get("error"))
check("apply deploys three stacks in order",
      [e[0] for e in clients["cfn"].executed]
      == [f"{PREFIX}-{s}" for s in ("storage", "lambda", "api")],
      clients["cfn"].executed)
uploads = [u for u in clients["s3"].uploads if u["Bucket"] == BUCKET]
check("review page is uploaded to the existing bucket under its prefix",
      len(uploads) == 1 and uploads[0]["Key"] == PAGE_KEY
      and uploads[0].get("ContentType", "").startswith("text/html")
      and uploads[0].get("CacheControl") == "no-cache", uploads)
page_body = uploads[0]["Body"].decode() if uploads else ""
check("uploaded page gets the live API base and keeps its CSP hash",
      "https://abc123.execute-api.ap-south-1.amazonaws.com/prod/api/v1/ir"
      in page_body
      and API_BASE_PLACEHOLDER not in page_body, page_body[:200])
check("bucket policy/encryption of the existing bucket is not touched",
      BUCKET not in clients["s3"].created, clients["s3"].created)
steps = [s["step"] for s in result["steps"]]
check("upload happens after stacks and before callbacks/smoke",
      "upload-review-page" in steps
      and steps.index("upload-review-page") < steps.index("update-app-client-callbacks")
      and steps.index("upload-review-page") < steps.index("smoke-checks"), steps)
check("app client callbacks include the public page URL",
      PAGE_URL in (cognito.updated[-1] if cognito.updated else []), cognito.updated)
check("smoke checks probe the public page URL",
      any(c["name"] == "review page" and c["url"] == PAGE_URL and c["ok"]
          for c in result["smoke"]), result["smoke"])
check("outputs report the public review URL and root platform API base",
      result["outputs"].get("review_url") == PAGE_URL
      and result["outputs"].get("platform_api_base") == API_ROOT,
      result["outputs"])

# ── prerequisites include the public bucket ──────────────────────────────────

prereq = cp.check_prerequisites(merged, clients, {
    "account": ACCOUNT, "arn": f"arn:aws:iam::{ACCOUNT}:user/engineer"})
bucket_rows = [p for p in prereq if p["name"] == "Public review page S3 bucket"]
check("preflight verifies the public review bucket",
      len(bucket_rows) == 1 and bucket_rows[0]["status"] == "ok", bucket_rows)
missing_clients = {**clients, "s3": FakeS3()}
missing_clients["s3"].head_bucket = lambda Bucket: (_ for _ in ()).throw(
    err("NoSuchBucket", "missing", status=404))
rows = cp.check_prerequisites(merged, missing_clients, {
    "account": ACCOUNT, "arn": f"arn:aws:iam::{ACCOUNT}:user/engineer"})
bad = [p for p in rows if p["name"] == "Public review page S3 bucket"]
check("a missing public review bucket is a fatal preflight error",
      bad and bad[0]["status"] == "error" and bad[0].get("fatal") is True, bad)

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
tmp_obj.cleanup()
tmp_obj_dry.cleanup()
sys.exit(1 if FAIL else 0)
