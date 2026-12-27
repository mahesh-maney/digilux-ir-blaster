"""App-only client profile (features disabled) — synth, bundle, deploy, permissions.

Run: ./.venv/bin/python tests/test_client_profile.py
No AWS calls: CDK synthesis runs locally and the deployer/permission audit use
in-memory fakes. This suite pins the Honeywell-style build: only the
app-facing IR blaster API and its storage/deploy surface, with review, docs,
alarms and custom metrics switched off.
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


ACCOUNT = "123456789012"
REGION = "ap-south-1"
PREFIX = "hw-ir"

HONEYWELL_CONFIG = {
    "account": ACCOUNT, "region": REGION, "namePrefix": PREFIX,
    "apiStageName": "prod",
    "features": {"review": False, "docs": False, "alarms": False, "metrics": False},
    "cognitoUserPoolId": "ap-south-1_TESTPOOL",
    "readScope": "smarthome_server/read",
    "writeScope": "smarthome_server/write",
    "deviceDataTable": "honeywell_device_data",
    "deviceInventoryTable": "honeywell_device_inventory",
    "paginationSecret": f"{PREFIX}-pagination",
    "platformApi": {
        "domainName": "api.honeywell.example.com", "basePath": "smarthome",
        "restApiId": "abc123", "rootResourceId": "r1",
        "v1ResourceId": "r2", "stageName": "smarthome",
    },
    "alertEmails": [],
}

# ── feature switches ─────────────────────────────────────────────────────────

merged = br.merge_config(HONEYWELL_CONFIG, os.path.join(ROOT, "config", "dev.json"))
check("honeywell features resolve off",
      br.resolve_features(merged) == {"review": False, "docs": False, "alarms": False, "metrics": False},
      br.resolve_features(merged))
check("honeywell bundle stack order has three stacks",
      br.stack_order(merged) == ("storage", "lambda", "api"),
      br.stack_order(merged))
check("omitted features default to enabled",
      br.resolve_features({"namePrefix": "x"}) ==
      {"review": True, "docs": True, "alarms": True, "metrics": True})
for label, bad in (
        ("unknown feature", {"features": {"nope": False}}),
        ("non-boolean feature", {"features": {"review": "no"}}),
        ("non-object features", {"features": []})):
    try:
        br.resolve_features(bad)
        check(f"features reject {label}", False)
    except ValueError:
        check(f"features reject {label}", True)

check("honeywell merge drops dev-only UI settings",
      all(k not in merged for k in ("reviewUiCognitoClientId", "cognitoDomain",
                                    "reviewUiLogoFile", "reviewUiLogoAlt")),
      merged.keys())
check("honeywell merge keeps the client platformApi",
      merged.get("platformApi") == HONEYWELL_CONFIG["platformApi"])
check("honeywell merge clears dev recipient/viewer lists",
      merged.get("alertEmails") == [] and merged.get("reviewViewers") == [])
try:
    br.validate_config({"account": ACCOUNT})
    check("honeywell config validation still requires base keys", False)
except ValueError as exc:
    check("honeywell config validation still requires base keys",
          "missing required" in str(exc), exc)
try:
    br.validate_config({**HONEYWELL_CONFIG, "deviceDataTable": None})
    check("client bundles must name the device tables", False)
except ValueError as exc:
    check("client bundles must name the device tables",
          "deviceDataTable" in str(exc), exc)
full_cfg = {**HONEYWELL_CONFIG,
            "features": {"review": True, "docs": True, "alarms": True, "metrics": True}}
try:
    br.validate_config(full_cfg)
    check("full profile still requires the review UI client/domain", False)
except ValueError as exc:
    check("full profile still requires the review UI client/domain",
          "reviewUiCognitoClientId" in str(exc), exc)

# ── real bundle build (local CDK synth, no AWS) ───────────────────────────────

tmp_obj = tempfile.TemporaryDirectory()
tmp = Path(tmp_obj.name)
config_path = tmp / "client.json"
config_path.write_text(json.dumps(HONEYWELL_CONFIG))
bundle_dir = tmp / "bundle"
manifest = br.build_bundle(config_path, bundle_dir)

check("bundle contains only the three app-only stacks",
      [s["suffix"] for s in manifest["stacks"]] == ["storage", "lambda", "api"]
      and [s["stack_name"] for s in manifest["stacks"]]
      == [f"{PREFIX}-{s}" for s in ("storage", "lambda", "api")],
      manifest["stacks"])
check("bundle records the disabled feature profile",
      manifest.get("features") == HONEYWELL_CONFIG["features"], manifest.get("features"))
client_cfg = json.loads((bundle_dir / "client_config.json").read_text())
check("bundle client config carries no Digilux dev-only settings",
      all(k not in client_cfg for k in ("reviewUiCognitoClientId", "cognitoDomain",
                                        "reviewUiLogoFile", "reviewUiLogoAlt"))
      and client_cfg.get("alertEmails") == [], client_cfg.keys())
import zipfile  # noqa: E402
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
check("no Digilux mention anywhere in the client bundle (files or Lambda zip)",
      not digilux_hits, digilux_hits)

lambda_tpl = json.loads((bundle_dir / "templates" / "lambda.json").read_text())
fn_resources = {k: v for k, v in lambda_tpl["Resources"].items()
                if v["Type"] == "AWS::Lambda::Function"}
fn_names = sorted(v["Properties"]["FunctionName"] for v in fn_resources.values())
check("only catalog, codes and learn Lambdas are synthesized",
      fn_names == [f"{PREFIX}-catalog", f"{PREFIX}-codes", f"{PREFIX}-learn"], fn_names)
check("no review role or SNS topic in the app-only lambda stack",
      not any(v["Type"] == "AWS::SNS::Topic" for v in lambda_tpl["Resources"].values())
      and not any("ReviewRole" in k for k in lambda_tpl["Resources"]), fn_names)
for name, resource in fn_resources.items():
    props = resource["Properties"]
    env = props["Environment"]["Variables"]
    check(f"{name} has metrics disabled and no tracing",
          env.get("METRICS_ENABLED") == "false" and props.get("Tracing") in (None, "PassThrough"),
          (env.get("METRICS_ENABLED"), props.get("Tracing")))
    check(f"{name} points at the client device tables",
          env.get("DEVICE_DATA_TABLE") == "honeywell_device_data"
          and env.get("DEVICE_INVENTORY_TABLE") == "honeywell_device_inventory",
          env.get("DEVICE_DATA_TABLE"))

api_tpl = json.loads((bundle_dir / "templates" / "api.json").read_text())
resource_parts = [v["Properties"]["PathPart"] for v in api_tpl["Resources"].values()
                  if v["Type"] == "AWS::ApiGateway::Resource"]
for banned in ("submissions", "approve", "reject", "bulk", "stats",
               "review", "docs", "oauth2-redirect.html"):
    check(f"api template has no {banned} resource",
          banned not in resource_parts, sorted(set(resource_parts)))
for required in ("manufacturers", "device-types", "models", "buttons",
                 "codes", "download", "learn"):
    check(f"api template has {required}", required in resource_parts,
          sorted(set(resource_parts)))
check("api template has no S3 bucket, alarms or SNS",
      not any(v["Type"] in ("AWS::S3::Bucket", "AWS::CloudWatch::Alarm", "AWS::SNS::Topic")
              for v in api_tpl["Resources"].values()))
output_keys = sorted(api_tpl.get("Outputs", {}).keys())
check("api outputs expose ApiBaseUrl and PlatformApiBaseUrl only for pages",
      any(k.startswith("ApiBaseUrl") for k in output_keys)
      and any(k.startswith("PlatformApiBaseUrl") for k in output_keys)
      and not any(k.startswith(("ReviewPageUrl", "ApiDocsUrl",
                                "CustomReviewPageUrl", "CustomApiDocsUrl"))
                  for k in output_keys), output_keys)
stage = next(v for v in api_tpl["Resources"].values()
             if v["Type"] == "AWS::ApiGateway::Stage")
check("stage metrics and tracing are off with the metrics feature",
      stage["Properties"].get("TracingEnabled") in (None, False)
      and all(ms.get("MetricsEnabled") is not True
              for ms in stage["Properties"].get("MethodSettings", [])),
      stage["Properties"].get("MethodSettings"))
check("platform API mirror resources are present",
      any(v["Type"] == "AWS::ApiGateway::Deployment" for v in api_tpl["Resources"].values())
      and sum(1 for v in api_tpl["Resources"].values()
              if v["Type"] == "AWS::ApiGateway::Resource"
              and v["Properties"].get("RestApiId") == "abc123") == 8,
      [v["Properties"]["PathPart"] for v in api_tpl["Resources"].values()
       if v["Type"] == "AWS::ApiGateway::Resource"
       and v["Properties"].get("RestApiId") == "abc123"])

# ── deployer against the app-only bundle (fake AWS) ───────────────────────────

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
    """The app-only profile must never touch the review UI client."""

    def __init__(self):
        self.client_calls = 0
        self.updated = []

    def describe_user_pool(self, UserPoolId):
        return {"UserPool": {"Id": UserPoolId}}

    def list_resource_servers(self, UserPoolId, MaxResults=50):
        return {"ResourceServers": [{"Identifier": "smarthome_server",
                                     "Scopes": [{"ScopeName": "read"},
                                                {"ScopeName": "write"}]}]}

    def describe_user_pool_client(self, **kwargs):
        self.client_calls += 1
        raise AssertionError("app-only deploy must not describe the review UI client")

    def update_user_pool_client(self, **kwargs):
        self.updated.append(kwargs)
        raise AssertionError("app-only deploy must not change callbacks")


class FakeDdb:
    def describe_table(self, TableName):
        return {"Table": {"TableName": TableName,
                          "GlobalSecondaryIndexes": [
                              {"IndexName": "user-index", "IndexStatus": "ACTIVE"}]}}


class FakeSm:
    def __init__(self):
        self.created = []

    def describe_secret(self, SecretId):
        raise err("ResourceNotFoundException", "not found")

    def create_secret(self, Name, SecretString, Description):
        self.created.append(Name)
        return {}


class FakeS3:
    def __init__(self):
        self.created = []
        self.objects = {}

    def head_bucket(self, Bucket):
        raise err("404", "Not Found", status=404)

    def create_bucket(self, Bucket, CreateBucketConfiguration=None):
        self.created.append(Bucket)
        return {}

    def put_bucket_public_access_block(self, **kwargs):
        pass

    def put_bucket_encryption(self, **kwargs):
        pass

    def put_object(self, Bucket, Key, Body):
        self.objects[(Bucket, Key)] = Body
        return {}


class FakeCfn:
    def __init__(self):
        self.stacks = {}
        self.executed = []

    def describe_stacks(self, StackName):
        if StackName not in self.stacks:
            raise err("ValidationError", f"Stack with id {StackName} does not exist")
        return {"Stacks": [self.stacks[StackName]]}

    def create_change_set(self, StackName, TemplateBody, ChangeSetName,
                          ChangeSetType, Capabilities, Description):
        if not hasattr(self, "change_sets"):
            self.change_sets = {}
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
                {"OutputKey": "PlatformApiBaseUrl",
                 "OutputValue": "https://api.honeywell.example.com/smarthome/api/v1/ir"},
            ]
        self.stacks[StackName] = {
            "StackName": StackName, "StackStatus": "CREATE_COMPLETE", "Outputs": outputs}
        return {}


def fake_http(url, timeout=20):
    return 401, "application/json"


cognito = FakeCognito()
clients = {
    "sts": FakeSts(), "iam": FakeIam(), "cognito": cognito,
    "ddb": FakeDdb(), "sm": FakeSm(), "cfn": FakeCfn(), "s3": FakeS3(),
}
result = dp.run_deploy(bundle_dir, mode="apply",
                       output_dir=tmp / "report", clients=clients,
                       http_get=fake_http, print_permissions=False,
                       sleep=lambda _: None)
check("app-only apply succeeds end to end", result["ok"] and result["stage"] == "applied",
      result)
check("app-only apply deploys three stacks in order",
      [e[0] for e in clients["cfn"].executed]
      == [f"{PREFIX}-{s}" for s in ("storage", "lambda", "api")],
      clients["cfn"].executed)
check("app-only apply never touches the review UI app client",
      cognito.client_calls == 0 and not cognito.updated)
callback_step = next((s for s in result["steps"]
                      if s["step"] == "update-app-client-callbacks"), {})
check("app-only apply records the callback step as skipped",
      callback_step.get("status") == "skipped", callback_step)
check("app-only smoke check only probes the protected API",
      len(result["smoke"]) == 1 and result["smoke"][0]["ok"]
      and result["smoke"][0]["url"].endswith("/api/v1/ir/manufacturers"),
      result["smoke"])
check("app-only outputs carry api_base and platform_api_base only",
      result["outputs"].get("api_base")
      == "https://abc123.execute-api.ap-south-1.amazonaws.com/prod/"
      and result["outputs"].get("platform_api_base")
      == "https://api.honeywell.example.com/smarthome/api/v1/ir"
      and "review_url" not in result["outputs"] and "docs_url" not in result["outputs"],
      result["outputs"])

# ── permission manifest / doctor filtered for the app-only profile ────────────

manifest_doc = cp.load_manifest()
entries = cp.expand_manifest(manifest_doc, merged)
group_ids = {e["group_id"] for e in entries}
check("app-only manifest drops cloudwatch and sns groups",
      "cloudwatch" not in group_ids and "sns" not in group_ids, sorted(group_ids))
all_actions = {a for e in entries for a in e["actions"]}
check("app-only manifest drops callback and review-ui layer/domain actions",
      not ({"cognito-idp:UpdateUserPoolClient", "cognito-idp:DescribeUserPoolClient",
            "lambda:PublishLayerVersion", "cloudwatch:PutMetricAlarm",
            "sns:CreateTopic"} & all_actions), sorted(all_actions))
check("app-only manifest still has core deploy actions",
      {"cloudformation:CreateChangeSet", "lambda:CreateFunction",
       "dynamodb:CreateTable", "s3:CreateBucket",
       "cognito-idp:ListResourceServers", "secretsmanager:CreateSecret"} <= all_actions)
check("app-only manifest resources use the client device tables",
      any("honeywell_device_data" in r for e in entries for r in e["resources"])
      and not any("digilux_device_data" in r for e in entries for r in e["resources"]))
check("honeywell config loads without a review UI client id",
      cp.load_config(config_path)["namePrefix"] == PREFIX)
full_missing = tmp / "full_missing.json"
full_missing.write_text(json.dumps({**HONEYWELL_CONFIG, "features": {}}))
try:
    cp.load_config(full_missing)
    check("full config still requires reviewUiCognitoClientId", False)
except ValueError as exc:
    check("full config still requires reviewUiCognitoClientId",
          "reviewUiCognitoClientId" in str(exc), exc)

prereq = cp.check_prerequisites(merged, clients, {"account": ACCOUNT,
                                                  "arn": f"arn:aws:iam::{ACCOUNT}:user/engineer"})
check("app-only prerequisites never ask for the review UI app client",
      not any(p["name"] == "Cognito app client" for p in prereq),
      [p["name"] for p in prereq])
stack_rows = [p["name"] for p in prereq if p["name"].startswith("Stack ")]
check("app-only prerequisites list only the three app-only stacks",
      stack_rows == [f"Stack {PREFIX}-storage", f"Stack {PREFIX}-lambda",
                     f"Stack {PREFIX}-api"], stack_rows)

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
tmp_obj.cleanup()
sys.exit(1 if FAIL else 0)
