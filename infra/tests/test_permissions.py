"""Permission-check manifest and report generation tests.

Run: ./.venv/bin/python tests/test_permissions.py
No AWS calls: the AWS clients are small in-memory fakes.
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

import check_permissions as cp  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {str(extra)[:400]}")


def err(code, message="nope"):
    return ClientError({"Error": {"Code": code, "Message": message}}, "Fake")


# ── manifest / synthesized-stack coverage ────────────────────────────────────

import aws_cdk as cdk  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.alarms_stack import AlarmsStack  # noqa: E402
from stacks.api_stack import ApiStack  # noqa: E402
from stacks.lambda_stack import LambdaStack  # noqa: E402
from stacks.review_ui_stack import ReviewUiStack  # noqa: E402
from stacks.storage_stack import StorageStack  # noqa: E402

with open(os.path.join(ROOT, "config", "dev.json")) as fh:
    DEV_CONFIG = json.load(fh)

manifest = cp.load_manifest()
check("manifest groups have ids and entries",
      all(g.get("id") and g.get("entries") for g in manifest["groups"]))
covered_types = set()
for group in manifest["groups"]:
    covered_types.update(group.get("cfn_types") or [])
check("manifest covers the Custom/CDK resource types",
      {"AWS::CDK::Metadata", "AWS::CloudFormation::CustomResource"} <= covered_types,
      covered_types)

app = cdk.App()
env = cdk.Environment(account=DEV_CONFIG["account"], region=DEV_CONFIG["region"])
kw = dict(config=DEV_CONFIG, env=env)
storage = StorageStack(app, "p-storage", **kw)
lambdas = LambdaStack(app, "p-lambda",
                      codes_table=storage.codes, buttons_table=storage.buttons,
                      manufacturers_table=storage.manufacturers,
                      conflicts_table=storage.conflicts,
                      submissions_table=storage.submissions, audit_table=storage.audit,
                      rate_limit_table=storage.rate_limit,
                      idempotency_table=storage.idempotency, data_key=storage.key, **kw)
ui = ReviewUiStack(app, "p-ui", **kw)
api = ApiStack(app, "p-api",
               catalog_fn=lambdas.catalog_fn, codes_fn=lambdas.codes_fn,
               learn_fn=lambdas.learn_fn, review_fn=lambdas.review_fn,
               review_ui_bucket=ui.bucket, review_ui_key=ui.page_key,
               docs_key=ui.docs_key, docs_redirect_key=ui.docs_redirect_key, **kw)
alarms = AlarmsStack(app, "p-alarms", rest_api=api.rest_api, learn_fn=lambdas.learn_fn,
                     codes_fn=lambdas.codes_fn, catalog_fn=lambdas.catalog_fn,
                     review_fn=lambdas.review_fn,
                     conflict_notifier_fn=lambdas.conflict_notifier_fn,
                     alerts_topic=lambdas.alerts_topic, **kw)
synth_types = set()
for stack in (storage, lambdas, ui, api, alarms):
    resources = Template.from_stack(stack).to_json()["Resources"]
    synth_types.update(v["Type"] for v in resources.values())
uncovered = sorted(synth_types - covered_types)
check("manifest covers every synthesized CloudFormation resource type",
      not uncovered, uncovered)
check("manifest cfn_types names are real/known",
      all(t.startswith(("AWS::", "Custom::")) for t in covered_types), covered_types)

entries = cp.expand_manifest(manifest, DEV_CONFIG)
check("placeholders are expanded in every resource",
      all("{" not in r and "}" not in r
          for e in entries for r in e["resources"] + e["probes"]))
check("every entry has actions, resources and probes",
      all(e["actions"] and e["resources"] and e["probes"] for e in entries))
action_total = sum(len(e["actions"]) for e in entries)
check("action total is non-trivial", action_total > 100, action_total)

# ── fakes ─────────────────────────────────────────────────────────────────────

class FakeSts:
    def __init__(self, arn=None, account="123456789012"):
        self.account = account
        self.arn = arn or f"arn:aws:iam::{account}:user/engineer"

    def get_caller_identity(self):
        return {"Account": self.account, "Arn": self.arn, "UserId": "AIDATEST"}


class FakeIam:
    def __init__(self, decisions=None, simulate_error=None, role_arn=None,
                 role_error=None):
        self.decisions = decisions or {}
        self.simulate_error = simulate_error
        self.role_arn = role_arn
        self.role_error = role_error
        self.calls = []

    def get_role(self, RoleName):
        if self.role_error:
            raise self.role_error
        return {"Role": {"Arn": self.role_arn or
                         f"arn:aws:iam::123456789012:role/{RoleName}"}}

    def simulate_principal_policy(self, PolicySourceArn, ActionNames, ResourceArns):
        self.calls.append({"source": PolicySourceArn, "actions": list(ActionNames),
                           "resources": list(ResourceArns)})
        if self.simulate_error:
            raise self.simulate_error
        results = []
        for action in ActionNames:
            decision = self.decisions.get(action, "allowed")
            for resource in ResourceArns:
                results.append({"EvalActionName": action,
                                "EvalResourceName": resource,
                                "EvalDecision": decision})
        return {"EvaluationResults": results}


class FakeCognito:
    def __init__(self, pool_error=None):
        self.pool_error = pool_error

    def describe_user_pool(self, UserPoolId):
        if self.pool_error:
            raise self.pool_error
        return {"UserPool": {"Id": UserPoolId}}

    def list_resource_servers(self, UserPoolId, MaxResults=50):
        return {"ResourceServers": [{
            "Identifier": "smarthome_server",
            "Scopes": [{"ScopeName": "read"}, {"ScopeName": "write"}],
        }]}

    def describe_user_pool_client(self, UserPoolId, ClientId):
        return {"UserPoolClient": {
            "ClientId": ClientId,
            "CallbackURLs": ["http://localhost:9999/callback"],
        }}


class FakeDdb:
    def describe_table(self, TableName):
        return {"Table": {"TableName": TableName}}


class FakeSm:
    def __init__(self, missing=False):
        self.missing = missing

    def describe_secret(self, SecretId):
        if self.missing:
            raise err("ResourceNotFoundException", "Secrets Manager can't find the secret")
        return {"ARN": f"arn:aws:secretsmanager:ap-south-1:123456789012:secret:{SecretId}-abc"}


class FakeCfn:
    def __init__(self, existing=()):
        self.existing = set(existing)

    def describe_stacks(self, StackName):
        if StackName not in self.existing:
            raise err("ValidationError", f"Stack with id {StackName} does not exist")
        return {"Stacks": [{"StackName": StackName, "StackStatus": "CREATE_COMPLETE"}]}


def make_config(tmp, account="123456789012"):
    config = dict(DEV_CONFIG)
    config["account"] = account
    path = Path(tmp) / "config.json"
    path.write_text(json.dumps(config))
    return path, config


def clients_for(iam=None, sts=None, cognito=None, sm=None, cfn=None):
    return {
        "sts": sts or FakeSts(),
        "iam": iam or FakeIam(),
        "cognito": cognito or FakeCognito(),
        "ddb": FakeDdb(),
        "sm": sm or FakeSm(),
        "cfn": cfn or FakeCfn(),
    }


with tempfile.TemporaryDirectory() as tmp:
    # ── all allowed -> READY, no policy additions ─────────────────────────
    config_path, config = make_config(tmp)
    result = cp.run(config_path, Path(tmp) / "ready", clients=clients_for(
        cfn=FakeCfn([f"{config['namePrefix']}-storage"])))
    summary = result["summary"]
    check("all-allowed verdict is READY", summary["verdict"] == "READY", summary)
    check("all-allowed counts", summary["allowed"] == summary["total"]
          and summary["denied"] == summary["explicit_deny"] == 0, summary)
    check("all-allowed generated policy is empty",
          result["policy"]["Statement"] == [], result["policy"])
    html_text = Path(result["report_path"]).read_text()
    check("report says READY", "READY" in html_text)
    check("report embeds the identity and config",
          result["identity"]["arn"] in html_text and config["namePrefix"] in html_text)
    check("report has no admin commands when nothing is missing",
          result["commands"] == [], result["commands"])
    check("policy file exists and is valid JSON",
          json.loads(Path(result["policy_path"]).read_text())["Statement"] == [])
    check("existing stack is reported as update",
          any(p["name"].endswith("-storage") and p["status"] == "info"
              and "update" in p["detail"] for p in result["prerequisites"]),
          result["prerequisites"])
    check("new stack is reported as create",
          any(p["name"].endswith("-api") and "create" in p["detail"]
              for p in result["prerequisites"]), result["prerequisites"])
    check("simulation principal is the user ARN",
          result["source_arn"] == "arn:aws:iam::123456789012:user/engineer",
          result["source_arn"])

    # ── missing permissions -> NOT READY + least-privilege policy ────────
    iam = FakeIam({"lambda:CreateFunction": "implicitDeny",
                   "iam:CreateRole": "explicitDeny"})
    result = cp.run(config_path, Path(tmp) / "missing", clients=clients_for(iam=iam))
    summary = result["summary"]
    check("missing permissions verdict is NOT READY",
          summary["verdict"] == "NOT READY", summary)
    check("missing counts split implicit and explicit deny",
          summary["denied"] == 1 and summary["explicit_deny"] == 1, summary)
    missing_actions = {m["action"] for m in summary["missing"]}
    check("missing actions are listed",
          missing_actions == {"lambda:CreateFunction", "iam:CreateRole"},
          missing_actions)
    policy_actions = [a for st in result["policy"]["Statement"]
                      for a in st["Action"]]
    check("generated policy contains exactly the missing actions",
          sorted(policy_actions) == ["iam:CreateRole", "lambda:CreateFunction"],
          policy_actions)
    check("generated policy resources are expanded (no placeholders)",
          all("{" not in r and "}" not in r
              for st in result["policy"]["Statement"] for r in st["Resource"]),
          result["policy"])
    check("generated policy statements have unique Sids",
          len({st["Sid"] for st in result["policy"]["Statement"]})
          == len(result["policy"]["Statement"]))
    check("remediation commands are generated",
          result["commands"] and "aws iam create-policy" in result["commands"][0]
          and any("attach-user-policy" in c for c in result["commands"]),
          result["commands"])
    html_text = Path(result["report_path"]).read_text()
    check("report lists the missing actions and commands",
          "lambda:CreateFunction" in html_text and "iam:CreateRole" in html_text
          and "attach-user-policy" in html_text and "NOT READY" in html_text)
    policy_on_disk = json.loads(Path(result["policy_path"]).read_text())
    check("policy file mirrors the missing policy",
          policy_on_disk == result["policy"])

    # ── simulator denied -> CANNOT VERIFY, full manifest policy ──────────
    iam_denied = FakeIam(simulate_error=err("AccessDenied", "not authorized to perform: iam:SimulatePrincipalPolicy"))
    result = cp.run(config_path, Path(tmp) / "unverified",
                    clients=clients_for(iam=iam_denied))
    summary = result["summary"]
    check("access denied on simulation -> CANNOT VERIFY",
          summary["verdict"] == "CANNOT VERIFY"
          and "SimulatePrincipalPolicy" in result["cannot_verify"], result["cannot_verify"])
    check("cannot verify total is the whole manifest",
          summary["total"] == action_total, summary)
    full_actions = sum(len(st["Action"]) for st in result["policy"]["Statement"])
    check("unverified policy contains the full manifest action set",
          full_actions == action_total, full_actions)
    html_text = Path(result["report_path"]).read_text()
    check("report explains verification is unavailable",
          "CANNOT VERIFY" in html_text and "iam:SimulatePrincipalPolicy" in html_text
          and "Cannot verify" in html_text)
    check("unverified policy produces admin commands",
          "aws iam create-policy" in result["commands"][0], result["commands"])

    # ── assumed role ARN conversion ───────────────────────────────────────
    role_arn = "arn:aws:iam::123456789012:role/aws-reserved/sso.amazonaws.com/AWSReservedSSO_Engineer"
    iam_role = FakeIam(role_arn=role_arn)
    sts_role = FakeSts(arn="arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_Engineer/alice")
    result = cp.run(config_path, Path(tmp) / "role",
                    clients=clients_for(iam=iam_role, sts=sts_role))
    check("assumed-role session simulates the role ARN",
          result["source_arn"] == role_arn
          and all(c["source"] == role_arn for c in iam_role.calls),
          [result["source_arn"], iam_role.calls[:1]])
    check("role remediation uses attach-role-policy when something is missing",
          cp.remediation_commands(
              {"arn": "arn:aws:sts::123456789012:assumed-role/MyRole/alice",
               "account": "123456789012"},
              Path("/tmp/p.json"), "digilux-ir", True)[-1].startswith(
                  "aws iam attach-role-policy --role-name MyRole"))
    source, note = cp.simulation_source_arn(
        {"arn": "arn:aws:sts::123456789012:assumed-role/R/u", "account": "123456789012"},
        FakeIam(role_error=err("AccessDenied")))
    check("role ARN is reconstructed if GetRole is denied",
          source == "arn:aws:iam::123456789012:role/R" and note, (source, note))

    # ── prerequisite failures ─────────────────────────────────────────────
    result = cp.run(config_path, Path(tmp) / "prereq",
                    clients=clients_for(cognito=FakeCognito(pool_error=err("ResourceNotFoundException"))))
    check("missing cognito pool -> NOT READY with fatal prerequisite",
          result["summary"]["verdict"] == "NOT READY"
          and any(p["name"] == "Cognito user pool" and p["status"] == "error"
                  and p["fatal"] for p in result["prerequisites"]),
          result["prerequisites"])
    check("missing cognito pool report explains the fix",
          "DescribeUserPool" in Path(result["report_path"]).read_text())

    result = cp.run(config_path, Path(tmp) / "account",
                    clients=clients_for(sts=FakeSts(account="999999999999")))
    check("account mismatch is a fatal prerequisite",
          any(p["name"] == "AWS account matches config" and p["fatal"]
              and p["status"] == "error" for p in result["prerequisites"])
          and result["summary"]["verdict"] == "NOT READY", result["prerequisites"])

    result = cp.run(config_path, Path(tmp) / "secret",
                    clients=clients_for(sm=FakeSm(missing=True)))
    check("missing pagination secret is informational (script creates it)",
          result["summary"]["verdict"] == "READY"
          and any(p["name"] == "Pagination signing secret" and p["status"] == "info"
                  and "create" in (p["impact"] + p["detail"]).lower()
                  for p in result["prerequisites"]),
          result["prerequisites"])

    # ── CLI missing config key ────────────────────────────────────────────
    bad = Path(tmp) / "bad.json"
    bad.write_text(json.dumps({"account": "1"}))
    try:
        cp.load_config(bad)
        check("config validation rejects missing keys", False)
    except ValueError as exc:
        check("config validation rejects missing keys", "missing required" in str(exc), exc)

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
