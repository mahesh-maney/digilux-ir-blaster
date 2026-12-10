"""Infrastructure guarantees, checked on the synthesized CloudFormation.

Run: ./.venv/bin/python tests/test_stacks.py
No AWS calls and no Docker: the stacks are built in-process from
config/dev.json with dependency bundling switched off.

The table-access rules here are the ones the review design depends on:
  - learn can write submissions and can NOT touch the master (codes) table;
  - catalog and codes read only the master table, never submissions;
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
                      conflicts_table=storage.conflicts,
                      submissions_table=storage.submissions, audit_table=storage.audit,
                      rate_limit_table=storage.rate_limit,
                      idempotency_table=storage.idempotency, data_key=storage.key, **kw)
api = ApiStack(app, "a", catalog_fn=lambdas.catalog_fn, codes_fn=lambdas.codes_fn,
               learn_fn=lambdas.learn_fn, review_fn=lambdas.review_fn, **kw)
alarms = AlarmsStack(app, "m", rest_api=api.rest_api, learn_fn=lambdas.learn_fn,
                     codes_fn=lambdas.codes_fn, catalog_fn=lambdas.catalog_fn,
                     review_fn=lambdas.review_fn,
                     conflict_notifier_fn=lambdas.conflict_notifier_fn,
                     alerts_topic=lambdas.alerts_topic, **kw)

st = Template.from_stack(storage).to_json()["Resources"]
lt = Template.from_stack(lambdas).to_json()["Resources"]
at = Template.from_stack(api).to_json()["Resources"]
mt = Template.from_stack(alarms).to_json()["Resources"]


def of_type(resources, kind):
    return {k: v for k, v in resources.items() if v["Type"] == kind}


# ── storage ────────────────────────────────────────────────────────────────────
tables = {v["Properties"]["TableName"]: v for v in of_type(st, "AWS::DynamoDB::Table").values()}
sub = tables.get("digilux-ir-submissions", {}).get("Properties", {})
check("submissions table exists", sub, sorted(tables))
check("submissions key is submission_id",
      sub.get("KeySchema") == [{"AttributeName": "submission_id", "KeyType": "HASH"}], sub)
gsi = (sub.get("GlobalSecondaryIndexes") or [{}])[0]
check("status-index on review_status + queued_at, all attributes",
      gsi.get("IndexName") == "status-index"
      and gsi.get("KeySchema") == [{"AttributeName": "review_status", "KeyType": "HASH"},
                                   {"AttributeName": "queued_at", "KeyType": "RANGE"}]
      and gsi.get("Projection") == {"ProjectionType": "ALL"}, gsi)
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


# ── IAM: who can reach which table ────────────────────────────────────────────
def table_logical(name):
    return next(k for k, v in st.items() if v["Type"] == "AWS::DynamoDB::Table"
                and v["Properties"]["TableName"] == name)


CODES = table_logical("digilux-ir-codes")
SUBS = table_logical("digilux-ir-submissions")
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
            for table in (CODES, SUBS):
                if table in resource:
                    access.setdefault(table, set()).update(actions)
    return access


learn = role_access("IrWriteRole")
review = role_access("ReviewRole")
catalog = role_access("CatalogRole")
codes = role_access("CodesRole")

check("learn role has NO access to the master table", CODES not in learn, learn)
check("learn role can write submissions", WRITE & learn.get(SUBS, set()), learn)
check("catalog role cannot reach submissions", SUBS not in catalog, catalog)
check("codes role cannot reach submissions", SUBS not in codes, codes)
check("catalog role cannot write the master",
      not (WRITE & catalog.get(CODES, set())), catalog)
check("codes role cannot write the master", not (WRITE & codes.get(CODES, set())), codes)
check("review role can write the master", WRITE & review.get(CODES, set()), review)
check("review role can write submissions", WRITE & review.get(SUBS, set()), review)

writers = {name for name, acc in (("learn", learn), ("review", review),
                                  ("catalog", catalog), ("codes", codes))
           if WRITE & acc.get(CODES, set())}
check("review is the only API Lambda that writes the master", writers == {"review"}, writers)


# ── Lambda configuration ──────────────────────────────────────────────────────
fns = {v["Properties"]["FunctionName"]: v["Properties"]
       for v in of_type(lt, "AWS::Lambda::Function").values()
       if "FunctionName" in v["Properties"]}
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
for logical, method in of_type(at, "AWS::ApiGateway::Method").items():
    props = method["Properties"]
    ref = props["ResourceId"].get("Ref")
    methods[(props["HttpMethod"], path_of(ref))] = (props["AuthorizationType"], logical)

base = "/api/v1/ir/submissions"
expected = {("GET", base), ("GET", base + "/{submission_id}"),
            ("POST", base + "/{submission_id}/approve"),
            ("POST", base + "/{submission_id}/reject")}
check("the four review routes exist", expected <= set(methods), sorted(methods))
check("review routes use the Cognito authorizer",
      all(methods[r][0] == "COGNITO_USER_POOLS" for r in expected if r in methods))
check("learn and download stay AWS_IAM",
      methods.get(("POST", "/api/v1/ir/codes/learn"), ("",))[0] == "AWS_IAM"
      and methods.get(("POST", "/api/v1/ir/codes/download"), ("",))[0] == "AWS_IAM")
check("no other route changed authorizer",
      all(auth == "COGNITO_USER_POOLS" for (verb, path), (auth, _) in methods.items()
          if not path.startswith("/api/v1/ir/codes/") or verb == "GET"))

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

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
