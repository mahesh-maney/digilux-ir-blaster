"""Release bundle builder and zero-touch deployer tests.

Run: ./.venv/bin/python tests/test_deploy.py
No AWS calls and no CDK synthesis: fake synth output + in-memory AWS clients.
"""
import json
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "deploy"))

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


def err(code, message="nope", status=None):
    response = {"Error": {"Code": code, "Message": message}}
    if status is not None:
        response["ResponseMetadata"] = {"HTTPStatusCode": status}
    return ClientError(response, "Fake")


ACCOUNT = "123456789012"
PREFIX = "client-ir"
REGION = "ap-south-1"
CLIENT_CONFIG = {
    "account": ACCOUNT, "region": REGION, "namePrefix": PREFIX,
    "apiStageName": "prod",
    "cognitoUserPoolId": "ap-south-1_TESTPOOL",
    "cognitoDomain": "https://auth.example.com",
    "reviewUiCognitoClientId": "client-id-123",
    "paginationSecret": "client-ir-pagination",
    "deviceDataTable": "client_device_data",
    "deviceInventoryTable": "client_device_inventory",
    "alertEmails": [],
}
BASE = ROOT + "/config/dev.json"


# ── build_release config / template / packaging ───────────────────────────────

merged = br.merge_config(CLIENT_CONFIG, BASE)
check("merge overlays client values on base defaults",
      merged["account"] == ACCOUNT and merged["namePrefix"] == PREFIX
      and merged["rateLimits"] and merged["endpointTypes"], merged.keys())
check("alertEmails defaults to empty",
      merged.get("alertEmails") == [], merged.get("alertEmails"))
minimal = br.merge_config({k: v for k, v in CLIENT_CONFIG.items()
                           if k not in ("alertEmails",)}, BASE)
check("omitted alertEmails/reviewViewers never inherit dev values",
      minimal["alertEmails"] == [] and minimal["reviewViewers"] == [],
      (minimal.get("alertEmails"), minimal.get("reviewViewers")))
check("dev platformApi never leaks into a client bundle",
      "platformApi" not in minimal, minimal.get("platformApi"))
check("dev reviewDomain never leaks into a client bundle",
      "reviewDomain" not in minimal, minimal.get("reviewDomain"))
review_domain = {"domainName": "review.example.com",
                 "certificateArn": "arn:aws:acm:ap-south-1:123456789012:certificate/x"}
with_review_domain = br.merge_config(
    {**CLIENT_CONFIG, "reviewDomain": review_domain}, BASE)
check("a client reviewDomain is kept when supplied",
      with_review_domain.get("reviewDomain") == review_domain,
      with_review_domain.get("reviewDomain"))
client_platform = {"domainName": "api.example.com", "restApiId": "abc123",
                   "rootResourceId": "r1", "v1ResourceId": "r2", "stageName": "prod"}
with_platform = br.merge_config({**CLIENT_CONFIG, "platformApi": client_platform}, BASE)
check("a client platformApi is kept when supplied",
      with_platform.get("platformApi") == client_platform,
      with_platform.get("platformApi"))
check("a non-vendor platform domain drops any basePath",
      "basePath" not in br.merge_config(
          {**CLIENT_CONFIG, "platformApi": {**client_platform, "basePath": "smarthome"}},
          BASE)["platformApi"])
digilux_platform = {**client_platform, "domainName": "iot.digilux.co.in",
                    "basePath": "smarthome"}
check("the vendor platform domain keeps its basePath",
      br.merge_config({**CLIENT_CONFIG, "platformApi": digilux_platform}, BASE)
      ["platformApi"].get("basePath") == "smarthome")
check("assets bucket derives from prefix/account/region",
      br.assets_bucket_name(merged)
      == f"{PREFIX}-assets-{ACCOUNT}-{REGION}")

try:
    br.validate_config({"account": ACCOUNT})
    check("merge rejects missing config key", False)
except ValueError as exc:
    check("merge rejects missing config key", "missing required" in str(exc), exc)
for label, bad in (
        ("bad account", {**CLIENT_CONFIG, "account": "123"}),
        ("bad region", {**CLIENT_CONFIG, "region": "not-a-region"}),
        ("bad prefix", {**CLIENT_CONFIG, "namePrefix": "Bad Prefix"}),
        ("bad emails", {**CLIENT_CONFIG, "alertEmails": ["nope"]}),
        ("bad platformApi", {**CLIENT_CONFIG, "platformApi": {"restApiId": "x"}}),
        ("bad reviewDomain", {**CLIENT_CONFIG, "reviewDomain": {"domainName": "x"}}),
        ("private key", {**CLIENT_CONFIG, "_secret": "x"})):
    try:
        br.merge_config(bad, BASE)
        check(f"merge rejects {label}", False)
    except ValueError:
        check(f"merge rejects {label}", True)

old_bucket = f"cdk-hnb659fds-assets-{ACCOUNT}-{REGION}"
new_bucket = br.assets_bucket_name(merged)
raw_template = {
    "Parameters": {"BootstrapVersion": {"Type": "AWS::SSM::Parameter::Value<String>",
                                        "Default": "/cdk-bootstrap/hnb659fds/version"},
                   "KeepMe": {"Type": "String"}},
    "Rules": {"CheckBootstrapVersion": {"Assertions": [{"Assert": {"Ref": "BootstrapVersion"}}]},
              "KeepRule": {"Assertions": []}},
    "Resources": {
        "Fn": {"Type": "AWS::Lambda::Function",
               "Properties": {"Code": {"S3Bucket": old_bucket, "S3Key": "x.zip"},
                              "Env": {"BUCKET": old_bucket}}},
    },
}
rewritten = br.rewrite_template(raw_template, old_bucket, new_bucket)
serialized = json.dumps(rewritten)
check("rewrite drops BootstrapVersion parameter", "BootstrapVersion" not in serialized)
check("rewrite removes BootstrapVersion rule and keeps other parameters/rules",
      "CheckBootstrapVersion" not in serialized
      and "KeepRule" in rewritten["Rules"]
      and "KeepMe" in rewritten["Parameters"])
check("rewrite replaces the CDK asset bucket everywhere",
      old_bucket not in serialized and serialized.count(new_bucket) == 2)
check("rewrite does not mutate the input", raw_template["Parameters"]["BootstrapVersion"])


def make_fake_synth(tmp: Path) -> Path:
    synth = tmp / "synth"
    synth.mkdir()
    for suffix in br.STACK_ORDER:
        stack_name = f"{PREFIX}-{suffix}"
        template = {
            "Parameters": {"BootstrapVersion": {
                "Type": "AWS::SSM::Parameter::Value<String>",
                "Default": "/cdk-bootstrap/hnb659fds/version"}},
            "Rules": {"CheckBootstrapVersion": {"Assertions": [
                {"Assert": {"Fn::Not": [{"Fn::Contains": [
                    ["1", "2", "3", "4", "5"], {"Ref": "BootstrapVersion"}]}]}}]}},
            "Resources": {},
        }
        files = {
            f"template-{suffix}": {
                "displayName": f"{stack_name} Template",
                "source": {"path": f"{stack_name}.template.json", "packaging": "file"},
                "destinations": {"dest": {"objectKey": f"template-{suffix}.json"}},
            }
        }
        if suffix == "lambda":
            template["Resources"]["CatalogFn"] = {
                "Type": "AWS::Lambda::Function",
                "Properties": {"Code": {"S3Bucket": old_bucket, "S3Key": "codehash.zip"}},
            }
            asset_dir = synth / "asset.codehash"
            (asset_dir / "catalog").mkdir(parents=True)
            (asset_dir / "catalog" / "handler.py").write_text("def handler(e, c): pass\n")
            files["codehash"] = {
                "displayName": "CatalogFn/Code",
                "source": {"path": "asset.codehash", "packaging": "zip"},
                "destinations": {"dest": {"objectKey": "codehash.zip"}},
            }
        if suffix == "review-ui":
            layer = synth / "asset.layer.zip"
            layer.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
            files["layerhash"] = {
                "displayName": "ReviewUiPage/AwsCliLayer/Code",
                "source": {"path": "asset.layer.zip", "packaging": "file"},
                "destinations": {"dest": {"objectKey": "layerhash.zip"}},
            }
        (synth / f"{stack_name}.template.json").write_text(json.dumps(template))
        (synth / f"{stack_name}.assets.json").write_text(json.dumps(
            {"version": "38.0.0", "files": files}))
    return synth


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    synth = make_fake_synth(tmp)
    bundle_dir = tmp / "bundle"
    manifest = br.build_bundle_from_synth(merged, synth, bundle_dir, source_commit="abc1234")
    check("bundle manifest has all five stacks in order",
          [s["suffix"] for s in manifest["stacks"]] == list(br.STACK_ORDER)
          and [s["stack_name"] for s in manifest["stacks"]]
          == [f"{PREFIX}-{s}" for s in br.STACK_ORDER], manifest["stacks"])
    check("bundle manifest uses the derived assets bucket",
          manifest["assets_bucket"] == new_bucket)
    check("bundle copies scripts, runbook and merged config",
          all((bundle_dir / name).is_file() for name in (
              "deploy.py", "check_permissions.py", "permissions.json",
              "README.md", "client_config.json", "bundle.json")))
    lambda_tpl = json.loads((bundle_dir / "templates/lambda.json").read_text())
    check("bundle template is rewritten for client deployment",
          "BootstrapVersion" not in json.dumps(lambda_tpl)
          and old_bucket not in json.dumps(lambda_tpl)
          and new_bucket in json.dumps(lambda_tpl))
    zip_asset = bundle_dir / "assets/codehash.zip"
    with zipfile.ZipFile(zip_asset) as zf:
        check("directory asset is zipped with relative paths",
              zf.namelist() == ["catalog/handler.py"], zf.namelist())
    check("file asset is copied unchanged",
          (bundle_dir / "assets/layerhash.zip").read_bytes()
          == (synth / "asset.layer.zip").read_bytes())
    check("template asset files are not uploaded",
          not (bundle_dir / "assets/template-storage.json").exists())
    check("bundle files all have checksums",
          all(len(f["sha256"]) == 64 for f in manifest["files"])
          and len(manifest["files"]) == len(list(bundle_dir.rglob("*")))
          - sum(1 for p in bundle_dir.rglob("*") if p.is_dir()) - 1)
    loaded_bundle, loaded_cfg_path = dp.load_bundle(bundle_dir)
    check("bundle validates and loads its config",
          loaded_bundle["prefix"] == PREFIX and loaded_cfg_path.is_file())
    # tamper detection
    (bundle_dir / "client_config.json").write_text("{}")
    try:
        dp.load_bundle(bundle_dir)
        check("bundle checksum tampering is detected", False)
    except ValueError as exc:
        check("bundle checksum tampering is detected", "checksum" in str(exc), exc)
    # rebuild a clean bundle for deploy tests
    bundle_dir2 = tmp / "bundle2"
    br.build_bundle_from_synth(merged, synth, bundle_dir2, source_commit="abc1234")

# ── deploy fakes ──────────────────────────────────────────────────────────────

class FakeSts:
    def __init__(self, arn=None, account=ACCOUNT):
        self.account = account
        self.arn = arn or f"arn:aws:iam::{account}:user/engineer"

    def get_caller_identity(self):
        return {"Account": self.account, "Arn": self.arn, "UserId": "AIDATEST"}


class FakeIam:
    def __init__(self, decisions=None, simulate_error=None):
        self.decisions = decisions or {}
        self.simulate_error = simulate_error

    def simulate_principal_policy(self, PolicySourceArn, ActionNames, ResourceArns):
        if self.simulate_error:
            raise self.simulate_error
        out = []
        for action in ActionNames:
            decision = self.decisions.get(action, "allowed")
            for resource in ResourceArns:
                out.append({"EvalActionName": action,
                            "EvalResourceName": resource,
                            "EvalDecision": decision})
        return {"EvaluationResults": out}


class FakeCognito:
    def __init__(self, pool_error=None, callbacks=None):
        self.pool_error = pool_error
        self.callbacks = list(callbacks or ["http://localhost:9999/callback"])
        self.updated = []

    def describe_user_pool(self, UserPoolId):
        if self.pool_error:
            raise self.pool_error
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
    def __init__(self, index_statuses=None):
        self.index_statuses = list(index_statuses or ["ACTIVE"])
        self.calls = 0

    def describe_table(self, TableName):
        if TableName.endswith("-submissions"):
            status = self.index_statuses[min(self.calls, len(self.index_statuses) - 1)]
            self.calls += 1
            return {"Table": {"TableName": TableName,
                              "GlobalSecondaryIndexes": [
                                  {"IndexName": "user-index", "IndexStatus": status}]}}
        return {"Table": {"TableName": TableName}}


class FakeSm:
    def __init__(self, exists=False):
        self.exists = exists
        self.created = []

    def describe_secret(self, SecretId):
        if not self.exists:
            raise err("ResourceNotFoundException", "not found")
        return {"ARN": f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{SecretId}-abc"}

    def create_secret(self, Name, SecretString, Description):
        self.created.append((Name, SecretString))
        self.exists = True
        return {"ARN": f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{Name}-abc"}


class FakeS3:
    def __init__(self, exists=False):
        self.exists = exists
        self.created = []
        self.objects = {}
        self.secured = []

    def head_bucket(self, Bucket):
        if not self.exists:
            raise err("404", "Not Found", status=404)
        return {}

    def create_bucket(self, Bucket, CreateBucketConfiguration=None):
        self.created.append((Bucket, CreateBucketConfiguration))
        self.exists = True
        return {}

    def put_public_access_block(self, Bucket, PublicAccessBlockConfiguration):
        self.secured.append(("pab", Bucket))

    def put_bucket_encryption(self, Bucket, ServerSideEncryptionConfiguration):
        self.secured.append(("enc", Bucket))

    def put_object(self, Bucket, Key, Body):
        self.objects[(Bucket, Key)] = Body
        return {"ETag": "x"}


class FakeCfn:
    def __init__(self, fail_on=None):
        self.stacks = {}
        self.change_sets = {}
        self.executed = []
        self.deleted_cs = []
        self.fail_on = fail_on
        self.no_updates = set()
        self.api_outputs = [
            {"OutputKey": "ApiBaseUrl",
             "OutputValue": "https://api123.execute-api.ap-south-1.amazonaws.com/prod/"},
            {"OutputKey": "ReviewPageUrl",
             "OutputValue": "https://api123.execute-api.ap-south-1.amazonaws.com/prod/review"},
            {"OutputKey": "ApiDocsUrl",
             "OutputValue": "https://api123.execute-api.ap-south-1.amazonaws.com/prod/docs"},
        ]

    def describe_stacks(self, StackName):
        if StackName not in self.stacks:
            raise err("ValidationError", f"Stack with id {StackName} does not exist")
        return {"Stacks": [self.stacks[StackName]]}

    def describe_stack_events(self, StackName):
        return {"StackEvents": [{"Timestamp": "t", "ResourceStatus": "CREATE_FAILED",
                                 "LogicalResourceId": "SomeResource",
                                 "ResourceStatusReason": "boom"}]}

    def create_change_set(self, StackName, TemplateBody, ChangeSetName,
                          ChangeSetType, Capabilities, Description):
        assert Capabilities and "CAPABILITY_IAM" in Capabilities
        name = ChangeSetName
        if ChangeSetType == "UPDATE" and StackName in self.no_updates:
            self.change_sets[name] = {"Status": "FAILED",
                                      "StatusReason": "The submitted information didn't contain changes.",
                                      "stack": StackName, "type": ChangeSetType}
        else:
            self.change_sets[name] = {"Status": "CREATE_COMPLETE",
                                      "stack": StackName, "type": ChangeSetType,
                                      "template": TemplateBody}
        return {"Id": name}

    def describe_change_set(self, ChangeSetName, StackName):
        return self.change_sets[ChangeSetName]

    def delete_change_set(self, ChangeSetName, StackName):
        self.deleted_cs.append(ChangeSetName)

    def execute_change_set(self, ChangeSetName, StackName):
        cs = self.change_sets[ChangeSetName]
        self.executed.append((StackName, cs["type"]))
        if StackName == self.fail_on:
            self.stacks[StackName] = {"StackName": StackName,
                                      "StackStatus": "CREATE_FAILED", "Outputs": []}
            return {}
        status = "CREATE_COMPLETE" if cs["type"] == "CREATE" else "UPDATE_COMPLETE"
        self.stacks[StackName] = {
            "StackName": StackName, "StackStatus": status,
            "Outputs": self.api_outputs if StackName.endswith("-api") else [],
        }
        return {}


def fake_clients(iam=None, cognito=None, sm=None, s3=None, cfn=None, ddb=None, sts=None):
    return {
        "sts": sts or FakeSts(),
        "iam": iam or FakeIam(),
        "cognito": cognito or FakeCognito(),
        "ddb": ddb or FakeDdb(),
        "sm": sm or FakeSm(),
        "cfn": cfn or FakeCfn(),
        "s3": s3 or FakeS3(),
    }


def fake_http(url, timeout=20):
    if "manufacturers" in url:
        return 401, "application/json"
    return 200, "text/html; charset=utf-8"


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    synth2 = make_fake_synth(tmp)
    bundle_dir2 = tmp / "bundle2"
    br.build_bundle_from_synth(merged, synth2, bundle_dir2, source_commit="abc1234")
    loaded_bundle, _ = dp.load_bundle(bundle_dir2)
    # ── dry run: permission gate + plan, no writes ────────────────────────
    clients = fake_clients()
    result = dp.run_deploy(bundle_dir2, mode="dry-run",
                           output_dir=tmp / "report-dry", clients=clients,
                           print_permissions=False, sleep=lambda _: None)
    check("dry run succeeds with all permissions",
          result["ok"] and result["stage"] == "dry-run", result)
    check("dry run plan has create for all five stacks",
          [p["action"] for p in result["plan"]] == ["create"] * 5
          and [p["stack"] for p in result["plan"]]
          == [f"{PREFIX}-{s}" for s in br.STACK_ORDER], result.get("plan"))
    check("dry run writes permission report and policy",
          (tmp / "report-dry" / cp.REPORT_NAME).is_file()
          and (tmp / "report-dry" / cp.POLICY_NAME).is_file())
    check("dry run performed no AWS writes",
          not clients["s3"].created and not clients["s3"].objects
          and not clients["sm"].created and not clients["cfn"].executed)

    # ── dry run blocked by a missing permission ───────────────────────────
    blocked = fake_clients(iam=FakeIam({"s3:CreateBucket": "implicitDeny"}))
    result = dp.run_deploy(bundle_dir2, mode="dry-run",
                           output_dir=tmp / "report-blocked", clients=blocked,
                           print_permissions=False, sleep=lambda _: None)
    check("dry run stops when permissions are not READY",
          not result["ok"] and result["stage"] == "permissions", result)
    policy = json.loads((tmp / "report-blocked" / cp.POLICY_NAME).read_text())
    check("blocked dry run generates policy with the missing action",
          any("s3:CreateBucket" in st["Action"] for st in policy["Statement"]))

    # ── apply: full happy path ────────────────────────────────────────────
    clients = fake_clients()
    result = dp.run_deploy(bundle_dir2, mode="apply",
                           output_dir=tmp / "report-apply", clients=clients,
                           http_get=fake_http, print_permissions=False,
                           sleep=lambda _: None)
    check("apply succeeds", result["ok"] and result["stage"] == "applied", result)
    stack_order = [e[0] for e in clients["cfn"].executed]
    check("stacks deployed in dependency order",
          stack_order == [f"{PREFIX}-{s}" for s in br.STACK_ORDER], stack_order)
    check("apply creates and secures the assets bucket",
          clients["s3"].created and clients["s3"].created[0][0]
          == f"{PREFIX}-assets-{ACCOUNT}-{REGION}"
          and any(kind == "pab" for kind, _ in clients["s3"].secured)
          and any(kind == "enc" for kind, _ in clients["s3"].secured),
          clients["s3"].secured)
    check("apply uploads every bundle asset",
          len(clients["s3"].objects) == len(loaded_bundle["assets"])
          and all(key.startswith("arn") is False for _, key in clients["s3"].objects)
          and any(key == "codehash.zip" for _, key in clients["s3"].objects),
          list(clients["s3"].objects))
    check("apply creates the pagination secret with a k1 key",
          len(clients["sm"].created) == 1
          and clients["sm"].created[0][0] == "client-ir-pagination"
          and "k1" in json.loads(clients["sm"].created[0][1]),
          clients["sm"].created)
    check("apply adds review and docs callback URLs",
          clients["cognito"].updated
          and clients["cognito"].updated[-1] == [
              "http://localhost:9999/callback",
              "https://api123.execute-api.ap-south-1.amazonaws.com/prod/review",
              "https://api123.execute-api.ap-south-1.amazonaws.com/prod/docs/oauth2-redirect.html"],
          clients["cognito"].updated)
    check("apply outputs the endpoints",
          result["outputs"]["api_base"]
          == "https://api123.execute-api.ap-south-1.amazonaws.com/prod/"
          and result["outputs"]["review_url"].endswith("/review")
          and result["outputs"]["docs_url"].endswith("/docs"), result["outputs"])
    check("apply writes a deploy report",
          (tmp / "report-apply" / dp.REPORT_NAME).is_file()
          and json.loads((tmp / "report-apply" / dp.REPORT_NAME).read_text())["ok"])
    check("smoke checks all passed",
          len(result["smoke"]) == 3 and all(c["ok"] for c in result["smoke"]),
          result["smoke"])

    # ── apply again: no-op stacks, existing bucket/secret/callbacks ───────
    clients["cfn"].no_updates = {f"{PREFIX}-{s}" for s in br.STACK_ORDER}
    clients["cfn"].executed.clear()
    result = dp.run_deploy(bundle_dir2, mode="apply",
                           output_dir=tmp / "report-apply", clients=clients,
                           http_get=fake_http, print_permissions=False,
                           sleep=lambda _: None)
    check("second apply is idempotent (stacks unchanged, no executes)",
          result["ok"] and not clients["cfn"].executed
          and all(s.get("action") == "unchanged"
                  for s in result["steps"] if s["step"] == "deploy-stack"),
          result.get("steps"))
    check("second apply does not recreate bucket or secret",
          len(clients["sm"].created) == 1)
    check("second apply leaves callbacks unchanged",
          not any(s["step"] == "update-app-client-callbacks" and s["changed"]
                  for s in result["steps"]))

    # ── apply failure stops at the failed stack ───────────────────────────
    failing = fake_clients(cfn=FakeCfn(fail_on=f"{PREFIX}-lambda"))
    result = dp.run_deploy(bundle_dir2, mode="apply",
                           output_dir=tmp / "report-fail", clients=failing,
                           http_get=fake_http, print_permissions=False,
                           sleep=lambda _: None)
    check("apply reports stack failure and stops",
          not result["ok"] and result["stage"] == "apply"
          and f"{PREFIX}-lambda" in result["error"]
          and [e[0] for e in failing["cfn"].executed]
          == [f"{PREFIX}-storage", f"{PREFIX}-lambda"], result)
    check("failure report is written",
          (tmp / "report-fail" / dp.REPORT_NAME).is_file())

    # ── helper edge cases ─────────────────────────────────────────────────
    check("no-updates reasons are recognised",
          dp._is_no_updates("The submitted information didn't contain changes.")
          and dp._is_no_updates("No updates are to be performed."))
    check("index wait polls until ACTIVE",
          dp.wait_for_index(FakeDdb(["CREATING", "ACTIVE"]),
                            f"{PREFIX}-submissions", sleep=lambda _: None) == "ACTIVE")
    # secret creation is skipped when it exists
    existing_sm = FakeSm(exists=True)
    check("existing secret is skipped",
          dp.ensure_pagination_secret(existing_sm, "x") == "exists"
          and not existing_sm.created)

# ── guard: every boto3 client method used by the deploy scripts exists ────────
# An earlier version called `s3.put_bucket_public_access_block` (not a boto3
# method; the real name is `put_public_access_block`) and the fakes hid it
# until a live deploy. This checks the code against botocore's real clients.
import boto3  # noqa: E402

BOTO_CLIENTS = {
    "s3": "s3", "s3_client": "s3",
    "sm": "secretsmanager", "sm_client": "secretsmanager",
    "cfn": "cloudformation", "cfn_client": "cloudformation",
    "cognito": "cognito-idp", "cognito_client": "cognito-idp",
    "ddb": "dynamodb", "ddb_client": "dynamodb",
    "sts": "sts", "sts_client": "sts",
    "iam": "iam", "iam_client": "iam",
}
real_clients = {
    service: boto3.client(service, region_name="us-east-1",
                          aws_access_key_id="x", aws_secret_access_key="x")
    for service in sorted(set(BOTO_CLIENTS.values()))
}
bad_calls, scanned = [], set()
for script in ("deploy.py", "check_permissions.py"):
    source = (Path(ROOT) / "deploy" / script).read_text()
    for var, method in re.findall(
            r"\b([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)\s*\(", source):
        service = BOTO_CLIENTS.get(var)
        if service:
            scanned.add(f"{var}.{method}")
            if not hasattr(real_clients[service], method):
                bad_calls.append(f"{script}: {var}.{method}")
    for service, method in re.findall(
            r"clients\[\s*[\"']([a-z]+)[\"']\s*\]\.([a-z_][a-z0-9_]*)\s*\(", source):
        scanned.add(f"clients[{service}].{method}")
        if service in real_clients and not hasattr(real_clients[service], method):
            bad_calls.append(f"{script}: clients[{service}].{method}")
check("every boto3 client method used by the deploy scripts exists",
      not bad_calls and len(scanned) >= 20, (bad_calls, sorted(scanned)))

# ── oversized CloudFormation templates go through TemplateURL ────────────────
class TemplateUrlCfn:
    """CloudFormation double that rejects TemplateBody over the API limit."""

    def __init__(self):
        self.calls = []
        self.created = False

    def describe_stacks(self, StackName):
        if not self.created:
            raise err("ValidationError", f"Stack with id {StackName} does not exist")
        return {"Stacks": [{"StackName": StackName, "StackStatus": "CREATE_COMPLETE"}]}

    def create_change_set(self, **kwargs):
        self.calls.append(kwargs)
        if "TemplateBody" in kwargs and len(kwargs["TemplateBody"]) > 51200:
            raise err("ValidationError",
                      "Member must have length less than or equal to 51200")
        return {}

    def describe_change_set(self, ChangeSetName, StackName):
        return {"Status": "CREATE_COMPLETE"}

    def execute_change_set(self, ChangeSetName, StackName):
        self.created = True


check("template size threshold is CloudFormation's 51200",
      not dp.template_body_too_large("x" * 51200)
      and dp.template_body_too_large("x" * 51201))
large = "x" * 60000
key = dp.template_upload_key("client-ir-api", large)
check("oversized template helper uploads to the assets bucket and returns a URL",
      key.startswith("cfn-templates/client-ir-api-") and key.endswith(".json")
      and dp.upload_template_if_needed(
          FakeS3(), "client-ir-assets", "ap-south-1", "client-ir-api", "x" * 100) is None,
      key)
s3 = FakeS3()
url = dp.upload_template_if_needed(
    s3, "client-ir-assets", "ap-south-1", "client-ir-api", large)
check("oversized template is uploaded under a content-addressed key",
      url == f"https://client-ir-assets.s3.ap-south-1.amazonaws.com/{key}"
      and ("client-ir-assets", key) in s3.objects
      and s3.objects[("client-ir-assets", key)] == large.encode("utf-8"), url)
cfn = TemplateUrlCfn()
res = dp.deploy_stack(cfn, "client-ir-api", "", template_url=url,
                      sleep=lambda _: None)
check("deploy_stack sends TemplateURL and omits TemplateBody",
      res["action"] == "created" and cfn.calls
      and cfn.calls[0].get("TemplateURL") == url
      and "TemplateBody" not in cfn.calls[0], cfn.calls)

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
