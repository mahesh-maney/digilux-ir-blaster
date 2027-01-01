#!/usr/bin/env python3
"""Zero-touch deployer for an IR Blaster release bundle.

The bundle (built by build_release.py) contains the rewritten CloudFormation
templates, packaged Lambda/UI assets, the permission manifest, check script
and the merged client config. This script needs only Python + boto3 (+ AWS
CLI-equivalent credentials); no Node/CDK/bootstrap stack.

    python deploy.py --dry-run     # permission check + plan, no AWS writes
    python deploy.py --apply       # deploy stacks + post-deploy + smoke checks

Exit codes: 0 success, 2 preflight/permission/bundle problem, 3 apply failure.
"""
import argparse
import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import check_permissions as cp  # noqa: E402

REPORT_NAME = "deploy-report.json"
CAPABILITIES = ["CAPABILITY_IAM", "CAPABILITY_NAMED_IAM", "CAPABILITY_AUTO_EXPAND"]
STACK_CREATE_TIMEOUT = 1800
CHANGE_SET_TIMEOUT = 300
INDEX_TIMEOUT = 600
# CloudFormation CreateChangeSet accepts TemplateBody only up to 51200
# characters; larger templates (e.g. the review API with CORS + admin routes)
# are uploaded to the assets bucket and passed as TemplateURL instead.
TEMPLATE_BODY_LIMIT = 51200
# Left in the rendered review page by build_release.py; replaced with the live
# API base (ApiBaseUrl + api/v1/ir) when the page is uploaded to S3.
REVIEW_API_BASE_MARKER = "__IR_API_BASE__"


def template_body_too_large(template_body: str) -> bool:
    return len(template_body.encode("utf-8")) > TEMPLATE_BODY_LIMIT


def template_upload_key(stack_name: str, template_body: str) -> str:
    digest = hashlib.sha256(template_body.encode("utf-8")).hexdigest()[:16]
    return f"cfn-templates/{stack_name}-{digest}.json"


def upload_template_if_needed(s3_client, bucket: str, region: str,
                              stack_name: str, template_body: str) -> str | None:
    """Return a TemplateURL for an oversized template; None means use TemplateBody.

    Oversized templates are uploaded to the assets bucket (the deploy identity
    already has PutObject there) under a content-addressed key.
    """
    if not template_body_too_large(template_body):
        return None
    key = template_upload_key(stack_name, template_body)
    try:
        s3_client.put_object(Bucket=bucket, Key=key,
                             Body=template_body.encode("utf-8"))
    except ClientError as exc:
        raise DeployError(
            f"could not upload template for {stack_name} to {bucket}/{key}: "
            f"{_error_code(exc)} {_error_message(exc)}")
    return f"https://{bucket}.s3.{region}.amazonaws.com/{key}"


class DeployError(RuntimeError):
    pass


def _error_code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "Unknown")


def _error_message(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Message", str(exc))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ── bundle validation ─────────────────────────────────────────────────────────

def load_bundle(bundle_dir) -> tuple[dict, dict]:
    bundle_dir = Path(bundle_dir)
    manifest_path = bundle_dir / "bundle.json"
    if not manifest_path.exists():
        raise ValueError(f"no bundle.json in {bundle_dir}")
    try:
        bundle = json.loads(manifest_path.read_text())
    except ValueError as exc:
        raise ValueError(f"bundle.json is not valid JSON: {exc}") from exc
    if bundle.get("bundle_version") != 1:
        raise ValueError(f"unsupported bundle_version: {bundle.get('bundle_version')}")
    for key in ("prefix", "account", "region", "assets_bucket", "stacks", "files"):
        if key not in bundle:
            raise ValueError(f"bundle.json missing {key}")
    for entry in bundle.get("files", []):
        rel = entry.get("path")
        expected = entry.get("sha256")
        if not rel or not expected:
            raise ValueError(f"invalid bundle file entry: {entry}")
        path = bundle_dir / rel
        if not path.is_file():
            raise ValueError(f"bundle file missing: {rel}")
        actual = _sha256(path)
        if actual != expected:
            raise ValueError(f"bundle checksum mismatch: {rel}")
    config_name = bundle.get("client_config") or "client_config.json"
    config_path = bundle_dir / config_name
    config = cp.load_config(config_path)
    if (str(config["account"]) != str(bundle["account"])
            or str(config["region"]) != str(bundle["region"])
            or str(config["namePrefix"]) != str(bundle["prefix"])):
        raise ValueError("client config does not match the bundle (account/region/prefix)")
    for stack in bundle["stacks"]:
        tpl = bundle_dir / stack["template"]
        if not tpl.is_file():
            raise ValueError(f"stack template missing: {stack['template']}")
    for asset in bundle.get("assets", []):
        if not (bundle_dir / asset["file"]).is_file():
            raise ValueError(f"asset file missing: {asset['file']}")
    page = bundle.get("review_ui_page")
    if page:
        for key in ("file", "bucket", "region", "key", "url"):
            if not page.get(key):
                raise ValueError(f"bundle review_ui_page missing {key}")
        if not (bundle_dir / page["file"]).is_file():
            raise ValueError(f"review page file missing: {page['file']}")
    return bundle, config_path


# ── AWS steps ─────────────────────────────────────────────────────────────────

def ensure_assets_bucket(s3_client, bucket: str, region: str) -> bool:
    """Create the staging bucket if absent and lock it down. True if created."""
    created = False
    try:
        s3_client.head_bucket(Bucket=bucket)
    except ClientError as exc:
        code = _error_code(exc)
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in ("404", "NoSuchBucket", "NotFound") or status == 404:
            params = {"Bucket": bucket}
            if region != "us-east-1":
                params["CreateBucketConfiguration"] = {"LocationConstraint": region}
            try:
                s3_client.create_bucket(**params)
            except ClientError as create_exc:
                if _error_code(create_exc) not in ("BucketAlreadyOwnedByYou",
                                                   "BucketAlreadyExists"):
                    raise DeployError(
                        f"could not create assets bucket {bucket}: "
                        f"{_error_code(create_exc)} {_error_message(create_exc)}")
            created = True
        else:
            raise DeployError(
                f"cannot access assets bucket {bucket}: "
                f"{code} {_error_message(exc)}")
    try:
        s3_client.put_public_access_block(
            Bucket=bucket,
            PublicAccessBlockConfiguration={
                "BlockPublicAcls": True, "IgnorePublicAcls": True,
                "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
        s3_client.put_bucket_encryption(
            Bucket=bucket,
            ServerSideEncryptionConfiguration={"Rules": [
                {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
    except ClientError as exc:
        raise DeployError(
            f"could not secure assets bucket {bucket}: "
            f"{_error_code(exc)} {_error_message(exc)}")
    return created


def upload_assets(s3_client, bucket: str, bundle_dir: Path, assets: list[dict]) -> int:
    uploaded = 0
    for asset in assets:
        path = bundle_dir / asset["file"]
        try:
            s3_client.put_object(Bucket=bucket, Key=asset["key"], Body=path.read_bytes())
        except ClientError as exc:
            raise DeployError(
                f"upload failed for {asset['key']}: {_error_code(exc)} "
                f"{_error_message(exc)}")
        uploaded += 1
    return uploaded


def upload_review_page(s3_client, page: dict, html_text: str) -> None:
    """Put the rendered review page into the client's existing public bucket.

    Only the page object under the configured prefix is written; the bucket
    itself (policy, attributes, other objects) is never modified.
    """
    try:
        s3_client.put_object(
            Bucket=page["bucket"], Key=page["key"],
            Body=html_text.encode("utf-8"),
            ContentType="text/html; charset=utf-8",
            CacheControl="no-cache")
    except ClientError as exc:
        raise DeployError(
            f"upload failed for review page {page['key']} in {page['bucket']}: "
            f"{_error_code(exc)} {_error_message(exc)}")


def ensure_pagination_secret(sm_client, secret_name: str) -> str:
    """Return 'exists' or 'created' for the pagination signing secret."""
    try:
        sm_client.describe_secret(SecretId=secret_name)
        return "exists"
    except ClientError as exc:
        code = _error_code(exc)
        if code not in ("ResourceNotFoundException", "ResourceNotFound"):
            raise DeployError(
                f"cannot describe secret {secret_name}: {code} {_error_message(exc)}")
    key = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    try:
        sm_client.create_secret(
            Name=secret_name,
            SecretString=json.dumps({"k1": key}),
            Description="IR pagination token signing key")
    except ClientError as exc:
        if _error_code(exc) in ("ResourceExistsException", "ResourceExists"):
            return "exists"
        raise DeployError(
            f"could not create secret {secret_name}: {_error_code(exc)} "
            f"{_error_message(exc)}")
    return "created"


def stack_exists(cfn_client, stack_name: str) -> bool:
    try:
        cfn_client.describe_stacks(StackName=stack_name)
        return True
    except ClientError as exc:
        code = _error_code(exc)
        message = _error_message(exc).lower()
        if code == "ValidationError" and ("does not exist" in message or "not exist" in message):
            return False
        if code in ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation"):
            raise DeployError(f"cannot describe stack {stack_name}: {code}")
        if code == "ValidationError":
            return False
        raise DeployError(f"cannot describe stack {stack_name}: {code} {message}")


def _is_no_updates(reason: str) -> bool:
    text = (reason or "").lower()
    return any(marker in text for marker in (
        "didn't contain changes", "did not contain changes",
        "no updates are to be performed", "no updates"))


def wait_for_change_set(cfn_client, stack_name: str, change_set_name: str,
                        timeout: int = CHANGE_SET_TIMEOUT, sleep=time.sleep) -> dict:
    deadline = time.time() + timeout
    while True:
        try:
            response = cfn_client.describe_change_set(
                ChangeSetName=change_set_name, StackName=stack_name)
        except ClientError as exc:
            raise DeployError(
                f"describing change set for {stack_name} failed: "
                f"{_error_code(exc)} {_error_message(exc)}")
        status = response.get("Status")
        if status in ("CREATE_COMPLETE", "FAILED"):
            return response
        if time.time() >= deadline:
            raise DeployError(
                f"change set {change_set_name} for {stack_name} timed out (status {status})")
        sleep(2)


def _stack_events(cfn_client, stack_name: str, limit: int = 12) -> list[str]:
    try:
        events = cfn_client.describe_stack_events(StackName=stack_name).get(
            "StackEvents", [])
    except Exception:  # noqa: BLE001 - diagnostic only
        return []
    lines = []
    for event in events[:limit]:
        reason = event.get("ResourceStatusReason")
        lines.append(
            f"{event.get('Timestamp', '')} {event.get('ResourceStatus', '')} "
            f"{event.get('LogicalResourceId', '')}"
            + (f" - {reason}" if reason else ""))
    return lines


def wait_for_stack(cfn_client, stack_name: str, action: str,
                   timeout: int = STACK_CREATE_TIMEOUT, sleep=time.sleep) -> dict:
    ok_status = "CREATE_COMPLETE" if action == "CREATE" else "UPDATE_COMPLETE"
    failure_statuses = {
        "CREATE_FAILED", "ROLLBACK_COMPLETE", "ROLLBACK_FAILED",
        "UPDATE_FAILED", "UPDATE_ROLLBACK_COMPLETE", "UPDATE_ROLLBACK_FAILED",
        "DELETE_COMPLETE", "DELETE_FAILED",
    }
    deadline = time.time() + timeout
    last_status = None
    while True:
        try:
            stacks = cfn_client.describe_stacks(StackName=stack_name).get("Stacks", [])
        except ClientError as exc:
            raise DeployError(
                f"describing stack {stack_name} failed: "
                f"{_error_code(exc)} {_error_message(exc)}")
        if not stacks:
            raise DeployError(f"stack {stack_name} disappeared during {action}")
        stack = stacks[0]
        status = stack.get("StackStatus")
        last_status = status
        if status == ok_status:
            return stack
        if status in failure_statuses or (status and status.endswith("_FAILED")):
            events = "\n".join("  " + line for line in _stack_events(cfn_client, stack_name))
            raise DeployError(
                f"stack {stack_name} failed with {status}"
                + (f"\n{events}" if events else ""))
        if time.time() >= deadline:
            raise DeployError(
                f"stack {stack_name} timed out waiting for {ok_status} (last {last_status})")
        sleep(5)


def deploy_stack(cfn_client, stack_name: str, template_body: str, *,
                 template_url: str | None = None,
                 sleep=time.sleep, timeout: int = STACK_CREATE_TIMEOUT) -> dict:
    exists = stack_exists(cfn_client, stack_name)
    change_set_name = f"ir-{uuid.uuid4().hex[:8]}-{int(time.time())}"[:60]
    params = {
        "StackName": stack_name,
        "ChangeSetName": change_set_name,
        "ChangeSetType": "UPDATE" if exists else "CREATE",
        "Capabilities": CAPABILITIES,
        "Description": "IR Blaster deployment",
    }
    if template_url:
        params["TemplateURL"] = template_url
    else:
        params["TemplateBody"] = template_body
    try:
        cfn_client.create_change_set(**params)
    except ClientError as exc:
        raise DeployError(
            f"could not create change set for {stack_name}: "
            f"{_error_code(exc)} {_error_message(exc)}")
    response = wait_for_change_set(cfn_client, stack_name, change_set_name,
                                   timeout=CHANGE_SET_TIMEOUT, sleep=sleep)
    status = response.get("Status")
    reason = response.get("StatusReason", "")
    if status == "FAILED":
        if exists and _is_no_updates(reason):
            try:
                cfn_client.delete_change_set(ChangeSetName=change_set_name,
                                             StackName=stack_name)
            except ClientError:
                pass
            return {"stack": stack_name, "action": "unchanged"}
        try:
            cfn_client.delete_change_set(ChangeSetName=change_set_name,
                                         StackName=stack_name)
        except ClientError:
            pass
        raise DeployError(
            f"change set for {stack_name} failed: {reason or status}")
    try:
        cfn_client.execute_change_set(ChangeSetName=change_set_name,
                                      StackName=stack_name)
    except ClientError as exc:
        raise DeployError(
            f"could not execute change set for {stack_name}: "
            f"{_error_code(exc)} {_error_message(exc)}")
    stack = wait_for_stack(cfn_client, stack_name,
                           "UPDATE" if exists else "CREATE",
                           timeout=timeout, sleep=sleep)
    return {"stack": stack_name,
            "action": "updated" if exists else "created",
            "status": stack.get("StackStatus")}


def stack_outputs(cfn_client, stack_name: str) -> dict:
    try:
        stacks = cfn_client.describe_stacks(StackName=stack_name).get("Stacks", [])
    except ClientError as exc:
        raise DeployError(
            f"could not read outputs of {stack_name}: "
            f"{_error_code(exc)} {_error_message(exc)}")
    if not stacks:
        raise DeployError(f"stack {stack_name} not found when reading outputs")
    return {o.get("OutputKey"): o.get("OutputValue")
            for o in stacks[0].get("Outputs", [])}


def update_app_client_callbacks(cognito_client, config: dict,
                                review_url: str | None, docs_url: str | None) -> dict:
    # In split-pool mode (`cognitoAdminPoolId`) the review/docs app client
    # lives in the reviewer pool; otherwise it is in the app pool.
    pool = (config.get("cognitoAdminPoolId") or config["cognitoUserPoolId"]).strip()
    client_id = config["reviewUiCognitoClientId"]
    docs_redirect = docs_url.rstrip("/") + "/oauth2-redirect.html" if docs_url else None
    try:
        data = cognito_client.describe_user_pool_client(
            UserPoolId=pool, ClientId=client_id).get("UserPoolClient", {})
    except ClientError as exc:
        raise DeployError(
            f"could not describe app client {client_id}: "
            f"{_error_code(exc)} {_error_message(exc)}")
    existing = list(data.get("CallbackURLs") or [])
    wanted = [url for url in (review_url, docs_redirect) if url]
    missing = [url for url in wanted if url not in existing]
    if not missing:
        return {"changed": False, "callbacks": existing,
                "docs_redirect": docs_redirect}
    merged = existing + missing
    try:
        cognito_client.update_user_pool_client(
            UserPoolId=pool, ClientId=client_id, CallbackURLs=merged)
    except ClientError as exc:
        raise DeployError(
            f"could not add callback URLs to app client {client_id}: "
            f"{_error_code(exc)} {_error_message(exc)}. Add manually: "
            f"aws cognito-idp update-user-pool-client --user-pool-id {pool} "
            f"--client-id {client_id} --callback-urls {' '.join(merged)}")
    return {"changed": True, "callbacks": merged, "docs_redirect": docs_redirect}


def wait_for_index(ddb_client, table_name: str, index_name: str = "user-index",
                   timeout: int = INDEX_TIMEOUT, interval: float = 5,
                   sleep=time.sleep) -> str:
    deadline = time.time() + timeout
    while True:
        try:
            table = ddb_client.describe_table(TableName=table_name).get("Table", {})
        except ClientError as exc:
            raise DeployError(
                f"could not describe table {table_name}: "
                f"{_error_code(exc)} {_error_message(exc)}")
        indexes = {i.get("IndexName"): i.get("IndexStatus")
                   for i in table.get("GlobalSecondaryIndexes", [])}
        if indexes.get(index_name) == "ACTIVE":
            return "ACTIVE"
        if time.time() >= deadline:
            raise DeployError(
                f"index {index_name} on {table_name} not ACTIVE within {timeout}s "
                f"(status {indexes.get(index_name)})")
        sleep(interval)


def default_http_get(url: str, timeout: float = 20):
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        return exc.code, content_type


def run_smoke_checks(api_base: str, review_url: str | None = None,
                     docs_url: str | None = None, *,
                     http_get=default_http_get, sleep=time.sleep,
                     attempts: int = 5, retry_delay: float = 2) -> list[dict]:
    checks = [
        ("unauthenticated API is protected", api_base + "api/v1/ir/manufacturers",
         lambda status, ctype: status == 401),
    ]
    if review_url:
        checks.append(("review page", review_url,
                       lambda status, ctype: status == 200
                       and "text/html" in (ctype or "").lower()))
    if docs_url:
        checks.append(("docs page", docs_url,
                       lambda status, ctype: status == 200
                       and "text/html" in (ctype or "").lower()))
    results = []
    for name, url, predicate in checks:
        last = None
        ok = False
        for attempt in range(attempts):
            try:
                status, ctype = http_get(url)
                last = (status, ctype)
                if predicate(status, ctype):
                    ok = True
                    break
            except Exception as exc:  # noqa: BLE001 - retry network errors
                last = f"{type(exc).__name__}: {exc}"
            if attempt < attempts - 1:
                sleep(retry_delay)
        results.append({"name": name, "url": url, "ok": ok, "result": last})
    failed = [r for r in results if not r["ok"]]
    if failed:
        details = "; ".join(f"{r['name']}: {r['result']}" for r in failed)
        raise DeployError(f"post-deploy smoke checks failed: {details}")
    return results


# ── orchestration ─────────────────────────────────────────────────────────────

def build_clients(region: str) -> dict:
    clients = cp.build_clients(region)
    clients["s3"] = boto3.client("s3", region_name=region)
    return clients


def default_output_dir() -> Path:
    return Path.cwd() / "ir-deploy-report"


def run_deploy(bundle_dir, *, mode="dry-run", config_path=None,
               output_dir=None, clients=None, http_get=default_http_get,
               sleep=time.sleep, wait_timeout: int = STACK_CREATE_TIMEOUT,
               index_timeout: int = INDEX_TIMEOUT, print_permissions=True) -> dict:
    bundle_dir = Path(bundle_dir)
    output_dir = Path(output_dir) if output_dir else default_output_dir()
    bundle, default_config_path = load_bundle(bundle_dir)
    config_path = Path(config_path) if config_path else default_config_path
    config = cp.load_config(config_path)
    if (str(config["account"]) != str(bundle["account"])
            or str(config["region"]) != str(bundle["region"])
            or str(config["namePrefix"]) != str(bundle["prefix"])):
        raise ValueError("client config does not match the bundle (account/region/prefix)")
    if clients is None:
        clients = build_clients(config["region"])
        page = bundle.get("review_ui_page")
        if page and page.get("region") and page["region"] != config["region"]:
            clients["s3_review"] = boto3.client("s3", region_name=page["region"])

    permission_result = cp.run(
        config_path, output_dir,
        manifest_path=bundle_dir / "permissions.json",
        clients=clients)
    if print_permissions:
        cp.print_summary(permission_result)
    if permission_result["summary"]["verdict"] != "READY":
        return {"ok": False, "stage": "permissions",
                "error": "permission check is not READY; nothing was deployed",
                "permission_result": permission_result,
                "report_path": permission_result["report_path"]}

    if mode == "dry-run":
        plan = []
        for stack in bundle["stacks"]:
            try:
                exists = stack_exists(clients["cfn"], stack["stack_name"])
            except DeployError as exc:
                return {"ok": False, "stage": "dry-run", "error": str(exc),
                        "permission_result": permission_result}
            plan.append({"stack": stack["stack_name"],
                         "action": "update" if exists else "create",
                         "template": stack["template"],
                         "assets": stack["assets"]})
        return {"ok": True, "stage": "dry-run", "plan": plan,
                "assets_bucket": bundle["assets_bucket"],
                "asset_count": len(bundle.get("assets", [])),
                "pagination_secret": config["paginationSecret"],
                "review_page": bundle.get("review_ui_page"),
                "permission_result": permission_result,
                "report_path": permission_result["report_path"]}

    steps = []
    logs = []

    def log(message: str) -> None:
        logs.append(message)
        if print_permissions:
            print(f"[ok] {message}")

    try:
        created = ensure_assets_bucket(
            clients["s3"], bundle["assets_bucket"], config["region"])
        steps.append({"step": "ensure-assets-bucket", "status": "ok",
                      "created": created, "bucket": bundle["assets_bucket"]})
        log(f"assets bucket {bundle['assets_bucket']} "
            f"{'created' if created else 'already exists'}")

        uploaded = upload_assets(clients["s3"], bundle["assets_bucket"],
                                 bundle_dir, bundle.get("assets", []))
        steps.append({"step": "upload-assets", "status": "ok", "count": uploaded})
        log(f"uploaded {uploaded} asset(s) to {bundle['assets_bucket']}")

        secret_state = ensure_pagination_secret(
            clients["sm"], config["paginationSecret"])
        steps.append({"step": "ensure-pagination-secret", "status": "ok",
                      "state": secret_state, "secret": config["paginationSecret"]})
        log(f"pagination secret {config['paginationSecret']} {secret_state}")

        for stack in bundle["stacks"]:
            template_body = (bundle_dir / stack["template"]).read_text()
            template_url = upload_template_if_needed(
                clients["s3"], bundle["assets_bucket"], config["region"],
                stack["stack_name"], template_body)
            if template_url:
                log(f"template {stack['stack_name']} exceeds "
                    f"{TEMPLATE_BODY_LIMIT} chars; uploaded as TemplateURL "
                    f"{template_url}")
            result = deploy_stack(
                clients["cfn"], stack["stack_name"], template_body,
                template_url=template_url, sleep=sleep, timeout=wait_timeout)
            steps.append({"step": "deploy-stack", "status": "ok", **result})
            log(f"stack {result['stack']} {result['action']}"
                + (f" ({result['status']})" if result.get("status") else ""))

        api_stack = f"{config['namePrefix']}-api"
        stack_outputs_map = stack_outputs(clients["cfn"], api_stack)
        review_url = stack_outputs_map.get("ReviewPageUrl")
        docs_url = stack_outputs_map.get("ApiDocsUrl")
        api_base = stack_outputs_map.get("ApiBaseUrl")
        if not api_base:
            # Older bundles derive the base from the page URLs.
            for candidate in (review_url, docs_url):
                if candidate:
                    api_base = candidate.rsplit("/", 1)[0].rstrip("/") + "/"
                    break
        if not api_base:
            raise DeployError(
                f"API stack outputs missing ApiBaseUrl: {sorted(stack_outputs_map)}")
        steps.append({"step": "stack-outputs", "status": "ok",
                      "api_base": api_base, "review_url": review_url,
                      "docs_url": docs_url})
        log(f"API base {api_base}")

        review_page = bundle.get("review_ui_page")
        if review_page:
            page_text = (bundle_dir / review_page["file"]).read_text(encoding="utf-8")
            if REVIEW_API_BASE_MARKER not in page_text:
                raise DeployError(
                    f"review page {review_page['file']} has no API base placeholder")
            api_ir = api_base.rstrip("/") + "/api/v1/ir"
            upload_review_page(
                clients.get("s3_review") or clients["s3"], review_page,
                page_text.replace(REVIEW_API_BASE_MARKER, api_ir))
            steps.append({"step": "upload-review-page", "status": "ok",
                          "bucket": review_page["bucket"],
                          "key": review_page["key"], "url": review_page["url"]})
            log(f"review page uploaded to s3://{review_page['bucket']}/"
                f"{review_page['key']} ({review_page['url']})")

        if review_url or docs_url:
            callback_result = update_app_client_callbacks(
                clients["cognito"], config, review_url, docs_url)
            steps.append({"step": "update-app-client-callbacks", "status": "ok",
                          **callback_result})
            log("app client callbacks " + ("updated" if callback_result["changed"]
                                          else "already current"))
        else:
            callback_result = {"changed": False, "callbacks": [], "skipped": True}
            steps.append({"step": "update-app-client-callbacks", "status": "skipped",
                          "reason": "review and docs are disabled"})
            log("app client callbacks not needed (review and docs disabled)")

        index_status = wait_for_index(
            clients["ddb"], f"{config['namePrefix']}-submissions", "user-index",
            timeout=index_timeout, sleep=sleep)
        steps.append({"step": "wait-user-index", "status": "ok",
                      "status_value": index_status})
        log(f"user-index is {index_status}")

        smoke = run_smoke_checks(api_base, review_url, docs_url,
                                 http_get=http_get, sleep=sleep)
        steps.append({"step": "smoke-checks", "status": "ok"})
        for check in smoke:
            log(f"smoke: {check['name']} -> {check['result']}")
    except (DeployError, ClientError) as exc:
        error = str(exc)
        steps.append({"step": "error", "status": "failed", "error": error})
        output_dir.mkdir(parents=True, exist_ok=True)
        report = {"ok": False, "error": error, "steps": steps, "logs": logs,
                  "permission_report": permission_result["report_path"]}
        report_path = output_dir / REPORT_NAME
        report_path.write_text(json.dumps(report, indent=2) + "\n")
        return {"ok": False, "stage": "apply", "error": error, "steps": steps,
                "report_path": str(report_path),
                "permission_report": permission_result["report_path"]}

    output_dir.mkdir(parents=True, exist_ok=True)
    report_outputs = {"api_base": api_base}
    if review_url:
        report_outputs["review_url"] = review_url
    if docs_url:
        report_outputs["docs_url"] = docs_url
    if callback_result.get("docs_redirect"):
        report_outputs["docs_redirect_url"] = callback_result["docs_redirect"]
    if stack_outputs_map.get("PlatformApiBaseUrl"):
        report_outputs["platform_api_base"] = stack_outputs_map["PlatformApiBaseUrl"]
    report = {
        "ok": True,
        "bundle": {"name": bundle["name"], "created_at": bundle.get("created_at"),
                   "source_commit": bundle.get("source_commit")},
        "outputs": report_outputs,
        "steps": steps,
        "smoke": smoke,
        "logs": logs,
        "permission_report": permission_result["report_path"],
    }
    report_path = output_dir / REPORT_NAME
    report_path.write_text(json.dumps(report, indent=2) + "\n")
    return {"ok": True, "stage": "applied", "steps": steps, "smoke": smoke,
            "outputs": report["outputs"], "report_path": str(report_path),
            "permission_report": permission_result["report_path"]}


def print_deploy_result(result: dict) -> None:
    if result["stage"] == "permissions":
        print(f"STOPPED before any write: {result['error']}")
        print(f"Permission report: {result['report_path']}")
        return
    if result["stage"] == "dry-run":
        if not result["ok"]:
            print(f"Dry run failed: {result['error']}")
            return
        print("Dry run OK - no AWS writes were made. Plan:")
        print(f"  1. ensure assets bucket {result['assets_bucket']}")
        print(f"  2. upload {result['asset_count']} asset(s)")
        print(f"  3. ensure pagination secret {result['pagination_secret']}")
        for index, item in enumerate(result["plan"], 4):
            print(f"  {index}. {item['action']} stack {item['stack']} "
                  f"({item['template']})")
        if result.get("review_page"):
            page = result["review_page"]
            print(f"  + upload review page to s3://{page['bucket']}/{page['key']}"
                  f" ({page['url']})")
        print(f"Permission report: {result['report_path']}")
        return
    if result["stage"] == "apply":
        if result["ok"]:
            print("Deploy OK")
            for key, value in result["outputs"].items():
                print(f"  {key}: {value}")
        else:
            print(f"Deploy FAILED: {result['error']}")
        print(f"Deploy report: {result['report_path']}")
        print(f"Permission report: {result['permission_report']}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Deploy an IR Blaster release bundle (dry-run or apply).")
    parser.add_argument("--bundle", default=None,
                        help="bundle directory (default: directory of this script)")
    parser.add_argument("--config", default=None,
                        help="client config JSON (default: <bundle>/client_config.json)")
    parser.add_argument("--output-dir", default=None,
                        help="folder for permission-report.html, deployer-policy.json and deploy-report.json")
    parser.add_argument("--dry-run", action="store_true",
                        help="permission check + deploy plan only; no AWS writes")
    parser.add_argument("--apply", action="store_true",
                        help="deploy stacks and run post-deploy checks")
    parser.add_argument("--timeout", type=int, default=STACK_CREATE_TIMEOUT,
                        help="per-stack CloudFormation wait timeout (seconds)")
    args = parser.parse_args(argv)
    if args.dry_run == args.apply:
        parser.error("give exactly one of --dry-run or --apply")
    bundle_dir = Path(args.bundle) if args.bundle else HERE
    try:
        result = run_deploy(
            bundle_dir, mode="dry-run" if args.dry_run else "apply",
            config_path=args.config, output_dir=args.output_dir,
            wait_timeout=args.timeout)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print_deploy_result(result)
    if result["ok"]:
        return 0
    return 2 if result["stage"] in ("permissions", "dry-run") else 3


if __name__ == "__main__":
    raise SystemExit(main())
