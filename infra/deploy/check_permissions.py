#!/usr/bin/env python3
"""Read-only permission doctor for deploying the IR Blaster bundle.

Checks the current AWS identity (config profile / SSO / assumed role) against
the checked-in permissions manifest (`permissions.json`):

  1. identity via sts:GetCallerIdentity;
  2. platform prerequisites (Cognito pool, app client, OAuth scopes, device
     tables, pagination secret, existing IR stacks);
  3. every required action with iam:SimulatePrincipalPolicy.

It never writes to AWS. It writes two files into --output-dir:
  permission-report.html  - self-contained HTML report
  deployer-policy.json    - least-privilege policy of the MISSING permissions,
                            or the full manifest policy when verification is
                            unavailable (iam:SimulatePrincipalPolicy denied).

Usage:
    python deploy/check_permissions.py --config config/client.json
    python deploy/check_permissions.py --config config/dev.json --output-dir .local/permission-report
"""
import argparse
import datetime
import html
import json
import sys
from collections import defaultdict
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
DEFAULT_MANIFEST = HERE / "permissions.json"
REPORT_NAME = "permission-report.html"
POLICY_NAME = "deployer-policy.json"
MAX_ACTIONS_PER_SIMULATION = 50

REQUIRED_CONFIG_KEYS = (
    "account", "region", "namePrefix", "paginationSecret",
    "cognitoUserPoolId", "deviceDataTable", "deviceInventoryTable",
)
UI_REQUIRED_CONFIG_KEYS = ("reviewUiCognitoClientId",)
FEATURE_NAMES = ("review", "docs", "alarms", "metrics")
PLACEHOLDER_DEFAULTS = {
    "readScope": "smarthome_server/read",
    "writeScope": "smarthome_server/write",
}
STACK_SUFFIXES = ("storage", "lambda", "review-ui", "api", "alarms")


def resolve_features(config: dict) -> dict:
    """Same feature switches as infra/stacks/features.py (self-contained copy:
    this file ships inside the bundle)."""
    raw = config.get("features")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("features must be an object")
    unknown = sorted(set(raw) - set(FEATURE_NAMES))
    if unknown:
        raise ValueError(f"unknown feature(s) in features: {', '.join(unknown)}")
    resolved = {}
    for name in FEATURE_NAMES:
        value = raw.get(name, True)
        if not isinstance(value, bool):
            raise ValueError(f"features.{name} must be true or false, got {value!r}")
        resolved[name] = value
    return resolved


def stack_suffixes(config: dict) -> tuple:
    features = resolve_features(config)
    suffixes = ["storage", "lambda"]
    if (features["review"] and not config.get("reviewUiPublic")) or features["docs"]:
        suffixes.append("review-ui")
    suffixes.append("api")
    if features["alarms"]:
        suffixes.append("alarms")
    return tuple(suffixes)


# ── manifest / config ─────────────────────────────────────────────────────────

def load_manifest(path=DEFAULT_MANIFEST) -> dict:
    with open(path) as fh:
        manifest = json.load(fh)
    groups = manifest.get("groups")
    if not isinstance(groups, list) or not groups:
        raise ValueError("manifest has no permission groups")
    for group in groups:
        for key in ("id", "title", "entries"):
            if key not in group:
                raise ValueError(f"manifest group missing {key}: {group.get('id')}")
        for entry in group["entries"]:
            for key in ("actions", "resources", "why"):
                if key not in entry:
                    raise ValueError(f"manifest entry in {group['id']} missing {key}")
    return manifest


def load_config(path) -> dict:
    with open(path) as fh:
        config = json.load(fh)
    features = resolve_features(config)
    required = list(REQUIRED_CONFIG_KEYS)
    if features["review"] or features["docs"]:
        required += list(UI_REQUIRED_CONFIG_KEYS)
    missing = [k for k in required if not config.get(k)]
    if missing:
        raise ValueError(f"config is missing required key(s): {', '.join(missing)}")
    return config


def config_values(config: dict) -> dict:
    values = {k: str(config[k]) for k in
              ("account", "region", "paginationSecret", "cognitoUserPoolId",
               "deviceDataTable", "deviceInventoryTable")}
    if config.get("reviewUiCognitoClientId"):
        values["reviewUiCognitoClientId"] = str(config["reviewUiCognitoClientId"])
    values["prefix"] = str(config["namePrefix"])
    for key, default in PLACEHOLDER_DEFAULTS.items():
        values[key] = str(config.get(key) or default)
    public = config.get("reviewUiPublic")
    if isinstance(public, dict) and public:
        values["reviewUiBucket"] = str(public.get("bucket", ""))
        values["reviewUiRegion"] = str(public.get("region", ""))
        values["reviewUiPrefix"] = str(public.get("prefix") or "ir-review").strip("/")
    admin_pool = config.get("cognitoAdminPoolId")
    if isinstance(admin_pool, str) and admin_pool.strip():
        values["cognitoAdminPoolId"] = admin_pool.strip()
    return values


def _expand(template: str, values: dict) -> str:
    try:
        return template.format(**values)
    except KeyError as exc:
        raise ValueError(f"unknown placeholder {exc} in {template!r}") from exc


def expand_manifest(manifest: dict, config: dict) -> list[dict]:
    """Flatten the manifest into entries with expanded resource/probe ARNs.

    Groups/entries may declare `requires_any_features`: they apply only when at
    least one of the named features is enabled (e.g. alarms, review UI).
    `review_ui` is the derived feature "the review-ui stack is synthesized"
    (a privately served review page or the docs page).
    Entries may declare `requires_config_key`: they apply only when the config
    has that (truthy) block, e.g. `reviewUiPublic`.
    """
    values = config_values(config)
    features = resolve_features(config)
    features["review_ui"] = ((features["review"] and not config.get("reviewUiPublic"))
                             or features["docs"])
    entries = []
    for group in manifest["groups"]:
        required_group = group.get("requires_any_features")
        if required_group and not any(features.get(name) for name in required_group):
            continue
        for index, entry in enumerate(group["entries"]):
            required_entry = entry.get("requires_any_features")
            if required_entry and not any(features.get(name) for name in required_entry):
                continue
            required_key = entry.get("requires_config_key")
            if required_key and not config.get(required_key):
                continue
            resources = [_expand(r, values) for r in entry["resources"]]
            probes = entry.get("probes") or [
                r.replace("*", "probe") for r in entry["resources"]]
            entries.append({
                "id": f"{group['id']}:{index}",
                "group_id": group["id"],
                "group_title": group["title"],
                "group_stage": group.get("stage", "deploy"),
                "actions": list(entry["actions"]),
                "resources": resources,
                "probes": [_expand(p, values) for p in probes],
                "why": entry["why"],
            })
    return entries


# ── AWS clients & identity ────────────────────────────────────────────────────

def build_clients(region: str) -> dict:
    return {
        "sts": boto3.client("sts", region_name=region),
        "iam": boto3.client("iam", region_name=region),
        "cognito": boto3.client("cognito-idp", region_name=region),
        "ddb": boto3.client("dynamodb", region_name=region),
        "sm": boto3.client("secretsmanager", region_name=region),
        "cfn": boto3.client("cloudformation", region_name=region),
        "s3": boto3.client("s3", region_name=region),
    }


def get_identity(sts_client) -> dict:
    ident = sts_client.get_caller_identity()
    return {"account": str(ident["Account"]), "arn": ident["Arn"],
            "user_id": ident.get("UserId")}


def simulation_source_arn(identity: dict, iam_client):
    """The IAM user/role ARN that SimulatePrincipalPolicy expects.

    Assumed-role session ARNs must be converted to the role ARN; GetRole
    recovers the path for roles such as SSO roles. If GetRole is not allowed
    the role ARN is reconstructed from the session ARN.
    """
    arn = identity["arn"]
    if ":assumed-role/" in arn:
        role_name = arn.split(":assumed-role/", 1)[1].split("/", 1)[0]
        try:
            role = iam_client.get_role(RoleName=role_name)["Role"]["Arn"]
            return role, None
        except ClientError:
            partition = arn.split(":")[1]
            return (f"arn:{partition}:iam::{identity['account']}:role/{role_name}",
                    "role ARN reconstructed from the session ARN (iam:GetRole not permitted)")
    return arn, None


# ── prerequisites ─────────────────────────────────────────────────────────────

def _error_code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "Unknown")


def _is_access_denied(code: str) -> bool:
    return code in ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation",
                    "UnauthorizedException", "NotAuthorized", "AuthFailure")


def check_prerequisites(config: dict, clients: dict, identity: dict) -> list[dict]:
    rows = []

    def add(name, status, detail, impact="", fatal=False):
        rows.append({"name": name, "status": status, "detail": detail,
                     "impact": impact, "fatal": fatal})

    values = config_values(config)
    if str(config["account"]) != identity["account"]:
        add("AWS account matches config", "error",
            f"config account {config['account']} but caller is in {identity['account']}",
            "Deploy would target a different account; stop.", fatal=True)
    else:
        add("AWS account matches config", "ok",
            f"account {identity['account']}, region {config['region']}")

    pool = values["cognitoUserPoolId"]
    admin_pool = values.get("cognitoAdminPoolId")
    read_scope = values["readScope"]
    write_scope = values["writeScope"]
    identifier = read_scope.split("/", 1)[0]
    wanted = {read_scope, write_scope}

    def pool_rows(label, pool_id):
        prefix = f"{label} " if label else ""
        try:
            clients["cognito"].describe_user_pool(UserPoolId=pool_id)
            add(f"{prefix}Cognito user pool", "ok", f"pool {pool_id} found")
        except ClientError as exc:
            code = _error_code(exc)
            if _is_access_denied(code):
                add(f"{prefix}Cognito user pool", "error",
                    f"cannot describe pool {pool_id} ({code})",
                    "The engineer needs cognito-idp:DescribeUserPool on this pool.", fatal=True)
            else:
                add(f"{prefix}Cognito user pool", "error", f"pool {pool_id} not found ({code})",
                    "The IR API authorizer and review login need this pool.", fatal=True)
        try:
            servers = clients["cognito"].list_resource_servers(
                UserPoolId=pool_id, MaxResults=50).get("ResourceServers", [])
            found = next((s for s in servers if s.get("Identifier") == identifier), None)
            scopes = {sc.get("ScopeName") for sc in (found or {}).get("Scopes", [])}
            if found and wanted <= {f"{identifier}/{s}" for s in scopes}:
                add(f"{prefix}Cognito OAuth resource server/scopes", "ok",
                    f"{identifier} has scopes {', '.join(sorted(scopes))}")
            else:
                add(f"{prefix}Cognito OAuth resource server/scopes", "error",
                    f"resource server {identifier!r} with scopes read/write was not found",
                    "The IR API validates smarthome_server/read|write access tokens.", fatal=True)
        except ClientError as exc:
            code = _error_code(exc)
            add(f"{prefix}Cognito OAuth resource server/scopes", "error",
                f"cannot list resource servers on pool {pool_id} ({code})",
                "Needs cognito-idp:ListResourceServers.", fatal=True)

    pool_rows("", pool)
    if admin_pool:
        pool_rows("Admin", admin_pool)
    client_pool = admin_pool or pool

    features = resolve_features(config)
    if features["review"] or features["docs"]:
        client_id = config.get("reviewUiCognitoClientId")
        try:
            data = clients["cognito"].describe_user_pool_client(
                UserPoolId=client_pool, ClientId=client_id).get("UserPoolClient", {})
            callbacks = data.get("CallbackURLs") or []
            add("Cognito app client", "ok",
                f"client {client_id} found in pool {client_pool}; "
                f"callback URLs: {', '.join(callbacks) or 'none'}",
                "Review/docs callback URLs are added after the API URL is known.")
        except ClientError as exc:
            code = _error_code(exc)
            if _is_access_denied(code):
                add("Cognito app client", "error",
                    f"cannot describe client {client_id} on pool {client_pool} ({code})",
                    "Needs cognito-idp:DescribeUserPoolClient; review UI OAuth login depends on it.",
                    fatal=True)
            else:
                add("Cognito app client", "error",
                    f"client {client_id} not found on pool {client_pool} ({code})",
                    "Set reviewUiCognitoClientId in the config to the existing app client.",
                    fatal=True)

    for label, name_key in (
            ("Platform device-data table", "deviceDataTable"),
            ("Platform device-inventory table", "deviceInventoryTable")):
        name = values[name_key]
        try:
            clients["ddb"].describe_table(TableName=name)
            add(label, "ok", f"table {name} found")
        except ClientError as exc:
            code = _error_code(exc)
            if _is_access_denied(code):
                add(label, "warn", f"cannot describe table {name} ({code})",
                    "Preflight could not verify it; the runtime lookup fails open.")
            else:
                add(label, "warn", f"table {name} not found ({code})",
                    "App learns still succeed but device_verified will be false.")

    secret = values["paginationSecret"]
    try:
        clients["sm"].describe_secret(SecretId=secret)
        add("Pagination signing secret", "ok", f"secret {secret} exists")
    except ClientError as exc:
        code = _error_code(exc)
        if _is_access_denied(code):
            add("Pagination signing secret", "warn",
                f"cannot describe secret {secret} ({code})",
                "The deploy script creates it if missing; needs secretsmanager:CreateSecret.")
        else:
            add("Pagination signing secret", "info",
                f"secret {secret} not found",
                "The deploy script will create it (random key) during deployment.")

    public = config.get("reviewUiPublic")
    if isinstance(public, dict) and public:
        bucket = str(public.get("bucket", ""))
        public_region = public.get("region", "")
        try:
            s3_client = clients.get("s3")
            if s3_client is None:
                s3_client = boto3.client("s3", region_name=public_region or config["region"])
            s3_client.head_bucket(Bucket=bucket)
            add("Public review page S3 bucket", "ok",
                f"bucket {bucket} ({public_region}) reachable; the review page is "
                f"uploaded under {values['reviewUiPrefix']}/")
        except ClientError as exc:
            code = _error_code(exc)
            if _is_access_denied(code):
                add("Public review page S3 bucket", "error",
                    f"cannot access bucket {bucket} ({code})",
                    "Needs s3:ListBucket on the bucket and s3:PutObject on the page prefix.",
                    fatal=True)
            else:
                add("Public review page S3 bucket", "error",
                    f"bucket {bucket} not reachable ({code})",
                    "Check reviewUiPublic.bucket/region or the bucket's existence.",
                    fatal=True)

    for suffix in stack_suffixes(config):
        stack_name = f"{values['prefix']}-{suffix}"
        try:
            clients["cfn"].describe_stacks(StackName=stack_name)
            add(f"Stack {stack_name}", "info", "exists - deployment will update it")
        except ClientError as exc:
            code = _error_code(exc)
            if _is_access_denied(code):
                add(f"Stack {stack_name}", "warn",
                    f"cannot describe stack ({code})",
                    "Needs cloudformation:DescribeStacks.")
            else:
                add(f"Stack {stack_name}", "info", "not deployed yet - deployment will create it")
    return rows


# ── permission simulation ─────────────────────────────────────────────────────

def _chunks(items, size):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def _simulate_batch(iam_client, source_arn, actions, probes):
    """Simulate actions for one entry; return parsed results and error.

    The simulator refuses a batch in which actions need different
    authorization context (InvalidInput, e.g. S3 bucket-level vs object
    actions). In that case split the batch recursively; an action that still
    cannot be simulated alone is reported as unknown rather than aborting.
    """
    try:
        response = iam_client.simulate_principal_policy(
            PolicySourceArn=source_arn, ActionNames=actions, ResourceArns=probes)
    except ClientError as exc:
        code = _error_code(exc)
        message = exc.response.get("Error", {}).get("Message", "")
        if code == "InvalidInput" and len(actions) > 1:
            half = len(actions) // 2
            left, error = _simulate_batch(iam_client, source_arn,
                                          actions[:half], probes)
            if error:
                return {}, error
            right, error = _simulate_batch(iam_client, source_arn,
                                           actions[half:], probes)
            if error:
                return {}, error
            return {**left, **right}, None
        if code == "InvalidInput":
            return {action: "unknown" for action in actions}, None
        if _is_access_denied(code) or code in ("NoSuchEntity", "NoSuchEntityException"):
            return {}, (f"iam:SimulatePrincipalPolicy could not be used "
                         f"({code}{': ' + message if message else ''})")
        return {}, f"simulation failed ({code}: {message})"
    parsed = {}
    grouped = defaultdict(list)
    for row in response.get("EvaluationResults", []):
        grouped[row.get("EvalActionName")].append(row)
    for action in actions:
        rows = grouped.get(action, [])
        decisions = [row.get("EvalDecision") for row in rows]
        if not rows:
            status = "unknown"
        elif "explicitDeny" in decisions:
            status = "explicit_deny"
        elif any(d in ("implicitDeny", "notAuthorized") for d in decisions):
            status = "denied"
        elif all(d == "allowed" for d in decisions):
            status = "allowed"
        else:
            status = "denied"
        parsed[action] = status
    return parsed, None


def simulate_permissions(iam_client, source_arn: str, entries: list[dict]):
    """Return ({(entry_id, action): status}, cannot_verify_reason).

    status: allowed | denied | explicit_deny | unknown. When the simulator
    cannot be used the reason is returned and results is empty.
    """
    results = {}
    for entry in entries:
        for actions in _chunks(entry["actions"], MAX_ACTIONS_PER_SIMULATION):
            parsed, error = _simulate_batch(
                iam_client, source_arn, actions, entry["probes"])
            if error:
                return {}, error
            for action, status in parsed.items():
                results[(entry["id"], action)] = status
    return results, None


def action_status(entry_id: str, action: str, results: dict,
                  cannot_verify) -> str:
    if cannot_verify:
        return "cannot_verify"
    return results.get((entry_id, action), "unknown")


def build_policy(entries: list[dict], results: dict, cannot_verify) -> dict:
    """Least-privilege policy of missing actions; full policy if unverified."""
    statements = []
    for index, entry in enumerate(entries):
        if cannot_verify:
            actions = list(entry["actions"])
        else:
            actions = [a for a in entry["actions"]
                       if action_status(entry["id"], a, results, None) != "allowed"]
        if not actions:
            continue
        safe_sid = "".join(ch for ch in entry["group_id"].title() if ch.isalnum())
        statements.append({
            "Sid": f"{safe_sid}{index}",
            "Effect": "Allow",
            "Action": actions,
            "Resource": list(entry["resources"]),
        })
    return {"Version": "2012-10-17", "Statement": statements}


# ── reporting ─────────────────────────────────────────────────────────────────

STATUS_LABELS = {
    "allowed": "Allowed",
    "denied": "Denied (implicit)",
    "explicit_deny": "Explicit deny",
    "unknown": "Unknown",
    "cannot_verify": "Cannot verify",
    "ok": "OK",
    "warn": "Warning",
    "error": "Error",
    "info": "Info",
}
STATUS_CLASSES = {
    "allowed": "ok", "ok": "ok",
    "denied": "bad", "explicit_deny": "bad", "error": "bad",
    "warn": "warn", "cannot_verify": "warn", "unknown": "warn",
    "info": "info",
}


def summarize(entries, results, cannot_verify, prerequisites):
    if cannot_verify:
        return {"verdict": "CANNOT VERIFY", "reason": cannot_verify,
                "allowed": 0, "denied": 0, "explicit_deny": 0,
                "unknown": 0, "total": sum(len(e["actions"]) for e in entries),
                "missing": [], "policy_statements": None}
    counts = {"allowed": 0, "denied": 0, "explicit_deny": 0, "unknown": 0}
    missing = []
    for entry in entries:
        for action in entry["actions"]:
            status = action_status(entry["id"], action, results, None)
            counts[status] = counts.get(status, 0) + 1
            if status != "allowed":
                missing.append({"entry_id": entry["id"], "action": action,
                                "status": status,
                                "group": entry["group_title"]})
    fatal_prereq = [p for p in prerequisites if p.get("fatal") and p["status"] != "ok"]
    if missing or fatal_prereq:
        verdict = "NOT READY"
    else:
        verdict = "READY"
    return {"verdict": verdict, "reason": None,
            "allowed": counts["allowed"], "denied": counts["denied"],
            "explicit_deny": counts["explicit_deny"], "unknown": counts["unknown"],
            "total": sum(counts.values()), "missing": missing,
            "fatal_prereq": fatal_prereq}


def remediation_commands(identity: dict, policy_path: Path, prefix: str,
                         has_statements: bool) -> list[str]:
    if not has_statements:
        return []
    policy_name = f"{prefix}-deploy-policy"
    policy_arn = (f"arn:{identity['arn'].split(':')[1]}:iam::{identity['account']}:policy/"
                  f"{policy_name}")
    commands = [
        f"aws iam create-policy --policy-name {policy_name} "
        f"--policy-document file://{policy_path}",
    ]
    arn = identity["arn"]
    if ":assumed-role/" in arn:
        role_name = arn.split(":assumed-role/", 1)[1].split("/", 1)[0]
        commands.append(
            f"aws iam attach-role-policy --role-name {role_name} --policy-arn {policy_arn}")
    elif ":user/" in arn:
        user_name = arn.split(":user/", 1)[1]
        commands.append(
            f"aws iam attach-user-policy --user-name {user_name} --policy-arn {policy_arn}")
    return commands


CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1d232b;--muted:#5c6672;--line:#e3e7ec;
--ok:#137333;--okbg:#e6f4ea;--bad:#b3261e;--badbg:#fdecea;--warn:#8a5a00;
--warnbg:#fef3d6;--info:#1a4a8a;--infobg:#e8f0fb;}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 -apple-system,BlinkMacSystemFont,
"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:var(--ink);background:var(--bg)}
.wrap{max-width:1180px;margin:0 auto;padding:28px 20px 60px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 10px}
.muted{color:var(--muted)}.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:12px 0}
.verdict{font-size:20px;font-weight:650;border-radius:10px;padding:16px 18px;margin:14px 0;border:1px solid}
.verdict.ready{background:var(--okbg);color:var(--ok);border-color:#b7dfc2}
.verdict.notready{background:var(--badbg);color:var(--bad);border-color:#efb8b3}
.verdict.unknown{background:var(--warnbg);color:var(--warn);border-color:#eed49a}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px;margin:12px 0}
.kv{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.kv .k{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
.kv .v{font-weight:600;word-break:break-all;margin-top:2px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{padding:8px 10px;text-align:left;vertical-align:top;border-bottom:1px solid var(--line)}
th{font-size:12px;text-transform:uppercase;letter-spacing:.03em;color:var(--muted);background:#fafbfc}
tr:last-child td{border-bottom:0}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap}
.badge.ok{background:var(--okbg);color:var(--ok)}.badge.bad{background:var(--badbg);color:var(--bad)}
.badge.warn{background:var(--warnbg);color:var(--warn)}.badge.info{background:var(--infobg);color:var(--info)}
.group{margin-top:28px}.group h2{margin-bottom:2px}
.entry{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:10px 0}
.entry h3{font-size:14px;margin:0 0 4px}.entry .why{color:var(--muted);margin:0 0 6px}
code{background:#f1f3f6;border-radius:4px;padding:1px 5px}
pre{background:#11161c;color:#e8edf2;border-radius:8px;padding:12px 14px;overflow:auto;font-size:12.5px}
ul{margin:8px 0 0 18px;padding:0}li{margin:4px 0}
.stage{font-size:11px;background:#eef1f5;color:var(--muted);border-radius:999px;padding:2px 8px;margin-left:8px}
"""


def _badge(status: str) -> str:
    return (f'<span class="badge {STATUS_CLASSES.get(status, "info")}">'
            f'{html.escape(STATUS_LABELS.get(status, status))}</span>')


def render_html(*, config, identity, entries, results, cannot_verify,
                prerequisites, summary, policy, policy_path, report_path,
                source_arn, source_note, checked_at) -> str:
    esc = html.escape
    verdict = summary["verdict"]
    verdict_class = {"READY": "ready", "NOT READY": "notready"}.get(verdict, "unknown")

    def pr_table():
        rows = []
        for p in prerequisites:
            rows.append(
                "<tr>"
                f"<td>{esc(p['name'])}</td>"
                f"<td>{_badge(p['status'])}</td>"
                f"<td>{esc(p['detail'])}</td>"
                f"<td>{esc(p['impact'])}</td>"
                "</tr>")
        return ("<table><thead><tr><th>Check</th><th>Status</th>"
                "<th>Detail</th><th>Impact / fix</th></tr></thead><tbody>"
                + "".join(rows) + "</tbody></table>")

    def perm_sections():
        parts = []
        groups = {}
        for entry in entries:
            groups.setdefault(entry["group_id"], []).append(entry)
        for group_id, group_entries in groups.items():
            title = group_entries[0]["group_title"]
            stage = group_entries[0]["group_stage"]
            parts.append(f'<div class="group"><h2>{esc(title)} '
                         f'<span class="stage">{esc(stage)}</span></h2>')
            for entry in group_entries:
                rows = []
                for action in entry["actions"]:
                    status = action_status(entry["id"], action, results, cannot_verify)
                    rows.append(
                        "<tr>"
                        f'<td class="mono">{esc(action)}</td>'
                        f"<td>{_badge(status)}</td>"
                        "</tr>")
                resources = "".join(f"<div class=\"mono\">{esc(r)}</div>"
                                    for r in entry["resources"])
                parts.append(
                    '<div class="entry">'
                    f"<h3>{esc(entry['group_title'])}</h3>"
                    f"<p class=\"why\">{esc(entry['why'])}</p>"
                    f"{resources}"
                    "<table style=\"margin-top:10px\"><thead><tr>"
                    "<th>Action</th><th>Simulation result</th></tr></thead><tbody>"
                    + "".join(rows) + "</tbody></table></div>")
            parts.append("</div>")
        return "".join(parts)

    if cannot_verify:
        cards = [
            ("Allowed", "not verified", "warn"),
            ("Denied", "not verified", "warn"),
            ("Explicit deny", "not verified", "warn"),
            ("Total required", str(summary["total"]), "info"),
        ]
    else:
        cards = [
            ("Allowed", str(summary["allowed"]), "ok"),
            ("Denied (implicit)", str(summary["denied"]), "bad" if summary["denied"] else "ok"),
            ("Explicit deny", str(summary["explicit_deny"]),
             "bad" if summary["explicit_deny"] else "ok"),
            ("Unknown", str(summary["unknown"]), "warn" if summary["unknown"] else "ok"),
            ("Total required", str(summary["total"]), "info"),
        ]
    card_html = "".join(
        f'<div class="kv"><div class="k">{esc(k)}</div>'
        f'<div class="v"><span class="badge {cls}">{esc(v)}</span></div></div>'
        for k, v, cls in cards)

    if cannot_verify:
        banner = (
            '<div class="verdict unknown">CANNOT VERIFY<br>'
            f'<span style="font-weight:400">{esc(cannot_verify)}. '
            "Ask the client admin to run this check with an identity that has "
            "<code>iam:SimulatePrincipalPolicy</code> (read-only), or grant that "
            "single read permission and rerun. The generated policy file contains the "
            "full manifest policy so an admin can grant everything in one review.</span></div>")
    elif verdict == "READY":
        banner = ('<div class="verdict ready">READY - this identity has every required '
                  "permission and the prerequisites are in place.</div>")
    else:
        missing_count = len(summary["missing"])
        fatal = len(summary.get("fatal_prereq") or [])
        bits = []
        if missing_count:
            bits.append(f"{missing_count} required permission(s) missing")
        if fatal:
            bits.append(f"{fatal} blocking prerequisite(s)")
        banner = (f'<div class="verdict notready">NOT READY - {esc("; ".join(bits))}.</div>')

    if summary["missing"]:
        rows = "".join(
            f"<tr><td class=\"mono\">{esc(m['action'])}</td>"
            f"<td>{esc(m['group'])}</td><td>{_badge(m['status'])}</td></tr>"
            for m in summary["missing"])
        missing_html = (
            "<h2>Missing permissions</h2><table><thead><tr><th>Action</th>"
            "<th>Area</th><th>Status</th></tr></thead><tbody>"
            + rows + "</tbody></table>")
    elif not cannot_verify:
        missing_html = "<h2>Missing permissions</h2><div class=\"card\">None - nothing to add.</div>"
    else:
        missing_html = ""

    has_statements = bool(policy.get("Statement"))
    commands = remediation_commands(identity, policy_path, config["namePrefix"],
                                    has_statements)
    if commands:
        command_block = (
            '<h2>How the client admin grants the policy</h2>'
            '<div class="card"><p class="muted">Review the generated policy first. '
            "These commands are printed for the client admin to run; this tool never "
            "grants anything and never runs them. Replace nothing except scope if paths differ.</p>"
            f'<pre>{"".join(esc(c) + chr(10) for c in commands)}</pre>'
            f'<p class="muted">Policy file: <code>{esc(str(policy_path))}</code> '
            f'({len(policy.get("Statement", []))} statement(s)).</p></div>')
    else:
        command_block = ("<h2>How the client admin grants the policy</h2>"
                         '<div class="card">No policy additions are needed.</div>')

    note_html = (f'<div class="card muted">Simulation principal: '
                 f'<span class="mono">{esc(source_arn)}</span>'
                 + (f"<br>{esc(source_note)}" if source_note else "") + "</div>")

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IR deploy permission report</title><style>{CSS}</style></head>
<body><div class="wrap">
<h1>IR Blaster deployment - permission report</h1>
<div class="muted">Generated {esc(checked_at)} - read-only check; nothing was written to AWS.</div>
{banner}
<div class="cards">
<div class="kv"><div class="k">Identity</div><div class="v mono">{esc(identity['arn'])}</div></div>
<div class="kv"><div class="k">Account</div><div class="v mono">{esc(identity['account'])}</div></div>
<div class="kv"><div class="k">Region</div><div class="v mono">{esc(config['region'])}</div></div>
<div class="kv"><div class="k">Prefix</div><div class="v mono">{esc(config['namePrefix'])}</div></div>
</div>
{note_html}
<div class="cards">{card_html}</div>
<h2>Prerequisites</h2>
{pr_table()}
{missing_html}
<h2>Permission matrix</h2>
{perm_sections()}
{command_block}
<h2>Output files</h2>
<div class="card">
<p>HTML report: <code>{esc(str(report_path))}</code></p>
<p>Generated policy: <code>{esc(str(policy_path))}</code> - {len(policy.get('Statement', []))} statement(s).</p>
</div>
<h2>Limitations</h2>
<div class="card"><ul>
<li>Simulation evaluates identity-based policies and (usually) permission boundaries,
    but not SCPs, resource policies, session policies, conditions (tags/MFA/region)
    or service-linked-role rules. A simulated "Allowed" can still fail at deploy time;
    "Denied" and "Explicit deny" are reliable.</li>
<li>Resources that do not exist yet are probed with representative ARNs (for example
    a role ARN matching <code>prefix-*</code>). Policies scoped to exact generated
    names may show a false negative.</li>
<li>When <code>iam:SimulatePrincipalPolicy</code> is not permitted this report says
    "Cannot verify" for every action; it never falls back to guessing from policies.</li>
<li>The generated policy is a starting point for the client admin; apply their
    permission boundary and review before granting.</li>
</ul></div>
</div></body></html>
"""


# ── run ───────────────────────────────────────────────────────────────────────

def run(config_path, output_dir, manifest_path=DEFAULT_MANIFEST, clients=None) -> dict:
    config = load_config(config_path)
    manifest = load_manifest(manifest_path)
    entries = expand_manifest(manifest, config)
    if clients is None:
        clients = build_clients(config["region"])

    identity = get_identity(clients["sts"])
    prerequisites = check_prerequisites(config, clients, identity)
    source_arn, source_note = simulation_source_arn(identity, clients["iam"])
    results, cannot_verify = simulate_permissions(
        clients["iam"], source_arn, entries)
    summary = summarize(entries, results, cannot_verify, prerequisites)
    policy = build_policy(entries, results, cannot_verify)
    summary["policy_statements"] = len(policy.get("Statement", []))

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / REPORT_NAME
    policy_path = out_dir / POLICY_NAME
    checked_at = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC")
    policy_path.write_text(json.dumps(policy, indent=2) + "\n")
    report_path.write_text(render_html(
        config=config, identity=identity, entries=entries, results=results,
        cannot_verify=cannot_verify, prerequisites=prerequisites, summary=summary,
        policy=policy, policy_path=policy_path, report_path=report_path,
        source_arn=source_arn, source_note=source_note, checked_at=checked_at))

    return {
        "identity": identity, "config": config, "summary": summary,
        "cannot_verify": cannot_verify, "prerequisites": prerequisites,
        "policy": policy, "policy_path": str(policy_path),
        "report_path": str(report_path), "source_arn": source_arn,
        "source_note": source_note, "entries": entries, "results": results,
        "commands": remediation_commands(identity, policy_path,
                                         config["namePrefix"],
                                         bool(policy.get("Statement"))),
    }


def print_summary(result) -> None:
    summary = result["summary"]
    identity = result["identity"]
    print("IR Blaster deployment - permission check (read-only)")
    print(f"Identity: {identity['arn']} (account {identity['account']})")
    print(f"Verdict: {summary['verdict']}")
    if result["cannot_verify"]:
        print(f"  Cannot verify: {result['cannot_verify']}")
    else:
        print(f"  Permissions: {summary['allowed']} allowed, {summary['denied']} denied, "
              f"{summary['explicit_deny']} explicit deny, {summary['unknown']} unknown "
              f"of {summary['total']}")
    failed = [p for p in result["prerequisites"] if p["status"] in ("error",)]
    warned = [p for p in result["prerequisites"] if p["status"] == "warn"]
    print(f"Prerequisites: {len(result['prerequisites']) - len(failed) - len(warned)} ok/info, "
          f"{len(warned)} warning, {len(failed)} error")
    for p in failed:
        print(f"  ERROR: {p['name']} - {p['detail']}")
    for p in warned:
        print(f"  WARN:  {p['name']} - {p['detail']}")
    print(f"Report: {result['report_path']}")
    print(f"Policy: {result['policy_path']}")
    if result["commands"]:
        print("Remediation commands (for the client admin; not executed):")
        for command in result["commands"]:
            print("  " + command)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only preflight: check the current AWS identity's "
                    "permissions and prerequisites for deploying the IR Blaster bundle.")
    parser.add_argument("--config", required=True,
                        help="environment config JSON (e.g. config/client.json)")
    parser.add_argument("--output-dir", default=".",
                        help="folder for permission-report.html and deployer-policy.json")
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    args = parser.parse_args(argv)
    try:
        result = run(args.config, args.output_dir, manifest_path=args.manifest)
    except (OSError, ValueError, ClientError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print_summary(result)
    return 0 if result["summary"]["verdict"] == "READY" else 2


if __name__ == "__main__":
    raise SystemExit(main())
