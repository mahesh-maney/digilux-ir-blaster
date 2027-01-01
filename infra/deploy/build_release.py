#!/usr/bin/env python3
"""Build a self-contained client deployment bundle from a client config.

Usage (on the release side, at release time):
    python deploy/build_release.py --config deploy/client_config.example.json \
        --out dist/ir-blast-client

What it does:
  1. merges the client config over the dev defaults (non-secret values only)
  2. synthesizes the five CDK stacks into a temporary folder
  3. strips CDK bootstrap parameters/rules and points asset references at the
     bundle's own asset bucket ({prefix}-assets-{account}-{region})
  4. packages Lambda/UI assets and the rewritten CloudFormation templates
  5. copies deploy.py / check_permissions.py / permissions.json / runbook and
     the merged client_config.json into the bundle
  6. writes bundle.json with checksums for every file

The client engineer then only needs Python + boto3 + the AWS CLI (no Node/CDK).
"""
import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
INFRA = HERE.parent
DEFAULT_BASE_CONFIG = INFRA / "config" / "dev.json"
STACK_ORDER = ("storage", "lambda", "review-ui", "api", "alarms")
FEATURE_NAMES = ("review", "docs", "alarms", "metrics")
REQUIRED_CLIENT_KEYS = (
    "account", "region", "namePrefix", "cognitoUserPoolId",
    "deviceDataTable", "deviceInventoryTable", "paginationSecret",
)
# The review page and the docs page are the only consumers of the app client
# and the Cognito hosted-domain URL, so both are needed only when either
# page is enabled.
UI_REQUIRED_CLIENT_KEYS = ("cognitoDomain", "reviewUiCognitoClientId")
BUNDLE_FILES = ("deploy.py", "check_permissions.py", "permissions.json")
S3_BUCKET_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
S3_PREFIX = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
DIGILUX_DOMAIN_SUFFIX = "digilux.co.in"
REVIEW_UI_PUBLIC_DEFAULT_PREFIX = "ir-review"
COGNITO_POOL_ID = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d_[A-Za-z0-9]+$")


def split_admin_pool(config: dict) -> bool:
    """True when reviewers live in a separate Cognito pool (`cognitoAdminPoolId`)."""
    value = config.get("cognitoAdminPoolId")
    return isinstance(value, str) and bool(value.strip())


def is_digilux_domain(domain_name) -> bool:
    host = str(domain_name or "").strip().lower().rstrip("/")
    return host == DIGILUX_DOMAIN_SUFFIX or host.endswith("." + DIGILUX_DOMAIN_SUFFIX)


def platform_base_path(platform) -> str:
    """Effective `platformApi.basePath`: only Digilux domains carry one."""
    if not isinstance(platform, dict):
        return ""
    if not is_digilux_domain(platform.get("domainName", "")):
        return ""
    return str(platform.get("basePath") or "").strip("/")


def review_ui_public_block(config: dict):
    block = config.get("reviewUiPublic")
    return block if isinstance(block, dict) and block else None


def review_ui_public_details(config: dict):
    """Resolved public review-page location, or None when not configured."""
    block = review_ui_public_block(config)
    if not block:
        return None
    prefix = str(block.get("prefix") or REVIEW_UI_PUBLIC_DEFAULT_PREFIX).strip("/")
    key = f"{prefix}/index.html"
    origin = f"https://{block['bucket']}.s3.{block['region']}.amazonaws.com"
    return {"bucket": block["bucket"], "region": block["region"],
            "prefix": prefix, "key": key, "url": f"{origin}/{key}"}


def resolve_features(config: dict) -> dict:
    """Same feature switches as infra/stacks/features.py (self-contained copy:
    this script runs in the repo, the others ship inside the bundle)."""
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


def stack_order(config: dict) -> tuple:
    """Stacks synthesized for this config, in dependency order."""
    features = resolve_features(config)
    order = ["storage", "lambda"]
    if (features["review"] and not review_ui_public_block(config)) or features["docs"]:
        order.append("review-ui")
    order.append("api")
    if features["alarms"]:
        order.append("alarms")
    return tuple(order)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def assets_bucket_name(config: dict) -> str:
    return f"{config['namePrefix']}-assets-{config['account']}-{config['region']}"


def validate_config(config: dict) -> None:
    features = resolve_features(config)
    required = list(REQUIRED_CLIENT_KEYS)
    if features["review"] or features["docs"]:
        required += list(UI_REQUIRED_CLIENT_KEYS)
    missing = [k for k in required if not config.get(k)]
    if missing:
        raise ValueError(f"config is missing required key(s): {', '.join(missing)}")
    if not re.match(r"^\d{12}$", str(config["account"])):
        raise ValueError("account must be a 12-digit AWS account id")
    if not re.match(r"^[a-z]{2}(-[a-z]+)+-\d$", str(config["region"])):
        raise ValueError("region looks invalid (e.g. ap-south-1)")
    if not re.match(r"^[a-z][a-z0-9-]{1,30}$", str(config["namePrefix"])):
        raise ValueError("namePrefix must be lowercase letters, digits and '-', 2-31 chars")
    bucket = assets_bucket_name(config)
    if len(bucket) > 63:
        raise ValueError(f"assets bucket name is too long ({len(bucket)} > 63): {bucket}")
    for key in ("paginationSecret", "cognitoUserPoolId", "reviewUiCognitoClientId"):
        if config.get(key) and not re.match(r"^[A-Za-z0-9_.:/=+@-]{1,256}$", str(config[key])):
            raise ValueError(f"{key} contains unsupported characters")
    admin_pool = config.get("cognitoAdminPoolId")
    if admin_pool is not None:
        if not isinstance(admin_pool, str) or not COGNITO_POOL_ID.match(admin_pool.strip()):
            raise ValueError(
                "cognitoAdminPoolId must be a Cognito user pool id (e.g. us-east-1_ABC123)")
        if admin_pool.strip().split("_", 1)[0] != config["region"]:
            raise ValueError("cognitoAdminPoolId region must match config region")
        if not (features["review"] or features["docs"]):
            raise ValueError(
                "cognitoAdminPoolId requires the review or docs feature to be enabled")
    if not isinstance(config.get("endpointTypes"), dict) or not config["endpointTypes"]:
        raise ValueError("endpointTypes must be a non-empty object")
    emails = config.get("alertEmails")
    if emails is not None and (not isinstance(emails, list)
                               or not all(isinstance(e, str) and "@" in e for e in emails)):
        raise ValueError("alertEmails must be a list of email addresses (may be empty)")
    viewers = config.get("reviewViewers")
    if viewers is not None and not isinstance(viewers, list):
        raise ValueError("reviewViewers must be a list")
    platform = config.get("platformApi")
    if platform is not None:
        if not isinstance(platform, dict):
            raise ValueError("platformApi must be an object")
        for key in ("domainName", "restApiId", "rootResourceId",
                    "v1ResourceId", "stageName"):
            if not isinstance(platform.get(key), str) or not platform[key].strip():
                raise ValueError(f"platformApi.{key} must be a non-empty string")
        if "basePath" in platform and not isinstance(platform["basePath"], str):
            raise ValueError("platformApi.basePath must be a string")
    public = config.get("reviewUiPublic")
    if public is not None:
        if not isinstance(public, dict):
            raise ValueError("reviewUiPublic must be an object")
        if not features["review"]:
            raise ValueError("reviewUiPublic requires the review feature to be enabled")
        if not isinstance(public.get("bucket"), str) or not S3_BUCKET_NAME.match(public["bucket"]):
            raise ValueError("reviewUiPublic.bucket must be a valid S3 bucket name")
        if not isinstance(public.get("region"), str) or not re.match(
                r"^[a-z]{2}(-[a-z]+)+-\d$", public["region"]):
            raise ValueError("reviewUiPublic.region must be an AWS region (e.g. us-east-1)")
        prefix = public.get("prefix", REVIEW_UI_PUBLIC_DEFAULT_PREFIX)
        if not isinstance(prefix, str) or not S3_PREFIX.match(prefix.strip("/")):
            raise ValueError("reviewUiPublic.prefix must be a simple object key prefix")
    review = config.get("reviewDomain")
    if review is not None:
        if not isinstance(review, dict):
            raise ValueError("reviewDomain must be an object")
        for key in ("domainName", "certificateArn"):
            if not isinstance(review.get(key), str) or not review[key].strip():
                raise ValueError(f"reviewDomain.{key} must be a non-empty string")


def merge_config(client_config: dict, base_path=DEFAULT_BASE_CONFIG) -> dict:
    """Overlay the client's config on the base defaults and validate."""
    with open(base_path) as fh:
        merged = json.load(fh)
    forbidden = {k for k in client_config if k.startswith("_")}
    if forbidden:
        raise ValueError(f"unsupported config key(s): {', '.join(sorted(forbidden))}")
    merged.update(client_config)
    # Never leak the dev recipient/viewer lists into a client bundle: omit
    # them and the client gets none.
    merged["alertEmails"] = list(client_config.get("alertEmails", []))
    merged["reviewViewers"] = list(client_config.get("reviewViewers", []))
    # The platform API ids in the dev defaults belong to the Digilux account;
    # a client bundle mirrors routes onto a platform API only if it supplies
    # its own platformApi block. The reviewDomain cert/domain are account
    # specific for the same reason.
    for key in ("platformApi", "reviewDomain", "metricsNamespace"):
        if key not in client_config:
            merged.pop(key, None)
    # Dev-only login/branding settings never leak into a client bundle: the
    # client must supply its own (both login keys are required when review or
    # docs is enabled; the logo/brand are optional).
    for key in ("reviewUiCognitoClientId", "cognitoDomain",
                "reviewUiLogoFile", "reviewUiLogoAlt", "reviewUiBrand"):
        if key not in client_config:
            merged.pop(key, None)
    # The platform base path (/smarthome) is a Digilux-only concept; client
    # domains expose the platform API at the root, so drop it for them.
    platform = merged.get("platformApi")
    if isinstance(platform, dict) and not is_digilux_domain(platform.get("domainName", "")):
        merged["platformApi"] = {k: v for k, v in platform.items() if k != "basePath"}
    validate_config(merged)
    return merged


def rewrite_template(template: dict, old_asset_bucket: str,
                     new_asset_bucket: str) -> dict:
    """Return a deployable template: no CDK bootstrap, assets in our bucket."""
    result = copy.deepcopy(template)
    params = dict(result.get("Parameters") or {})
    params.pop("BootstrapVersion", None)
    if params:
        result["Parameters"] = params
    else:
        result.pop("Parameters", None)
    rules = {name: rule for name, rule in (result.get("Rules") or {}).items()
             if "BootstrapVersion" not in json.dumps(rule)}
    if rules:
        result["Rules"] = rules
    else:
        result.pop("Rules", None)

    def replace(value):
        if isinstance(value, str):
            return value.replace(old_asset_bucket, new_asset_bucket)
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        return value

    return replace(result)


def zip_directory(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                arcname = path.relative_to(source).as_posix()
                archive.write(path, arcname)


def package_stack_assets(synth_dir: Path, stack_name: str,
                         assets_dir: Path) -> list[dict]:
    """Package one stack's CDK asset manifest entries into assets_dir.

    Returns [{"key": object_key, "file": relative_file, "display": ...}].
    Template files (the stack template itself) are skipped.
    """
    assets_manifest = synth_dir / f"{stack_name}.assets.json"
    if not assets_manifest.exists():
        return []
    manifest = json.loads(assets_manifest.read_text())
    packaged = []
    seen = {}
    for key, entry in sorted((manifest.get("files") or {}).items()):
        display = entry.get("displayName", key)
        if display == f"{stack_name} Template":
            continue
        destinations = entry.get("destinations") or {}
        if not destinations:
            continue
        destination = next(iter(destinations.values()))
        object_key = destination.get("objectKey") or f"{key}.zip"
        source = synth_dir / entry.get("source", {}).get("path", "")
        target = assets_dir / object_key
        if object_key not in seen:
            if source.is_dir():
                zip_directory(source, target)
            elif source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            else:
                raise FileNotFoundError(f"asset source missing for {display}: {source}")
            seen[object_key] = {
                "key": object_key,
                "file": f"assets/{object_key}",
                "display": display,
                "packaging": entry.get("source", {}).get("packaging"),
            }
        packaged.append(dict(seen[object_key]))
    return packaged


def render_review_page(config: dict) -> tuple[str, str]:
    """Render the review page for public S3 hosting.

    The API base is left as the renderer's placeholder for the deploy script
    to fill in once the API URL exists; it lives in a body attribute, so the
    script's CSP hash stays valid.
    """
    if str(INFRA) not in sys.path:
        sys.path.insert(0, str(INFRA))
    from review_ui.render import API_BASE_PLACEHOLDER, logo_data_uri, render

    settings = {
        "authMode": "cognito",
        "region": config["region"],
        "clientId": config["reviewUiCognitoClientId"],
        "cognitoDomain": config.get("cognitoDomain", ""),
        "reviewerGroup": config.get("reviewerGroup", "admin"),
        "logo": logo_data_uri(config.get("reviewUiLogoFile")),
        "logoAlt": config.get("reviewUiLogoAlt", config["namePrefix"]),
        "brand": (config.get("reviewUiBrand") or config.get("reviewUiLogoAlt")
                  or config["namePrefix"]),
        "adminCatalogPrefix": "/admin" if split_admin_pool(config) else "",
    }
    return render(settings, api_base=API_BASE_PLACEHOLDER, embed_csp=True)


def build_bundle_from_synth(merged_config: dict, synth_dir, out_dir,
                            source_commit: str | None = None) -> dict:
    """Create the bundle directory from an already-synthesized cdk.out."""
    synth_dir = Path(synth_dir)
    out_dir = Path(out_dir)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(f"output directory is not empty: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)

    config = merged_config
    prefix = config["namePrefix"]
    account = config["account"]
    region = config["region"]
    old_bucket = f"cdk-hnb659fds-assets-{account}-{region}"
    assets_bucket = assets_bucket_name(config)
    templates_dir = out_dir / "templates"
    assets_dir = out_dir / "assets"
    templates_dir.mkdir(exist_ok=True)
    assets_dir.mkdir(exist_ok=True)

    templates = []
    all_assets = {}
    for suffix in stack_order(config):
        stack_name = f"{prefix}-{suffix}"
        template_path = synth_dir / f"{stack_name}.template.json"
        if not template_path.exists():
            raise FileNotFoundError(f"synth output missing {template_path}")
        template = json.loads(template_path.read_text())
        rewritten = rewrite_template(template, old_bucket, assets_bucket)
        target = templates_dir / f"{suffix}.json"
        target.write_text(json.dumps(rewritten, indent=2) + "\n")
        packaged = package_stack_assets(synth_dir, stack_name, assets_dir)
        for asset in packaged:
            all_assets.setdefault(asset["key"], asset)
        templates.append({
            "suffix": suffix,
            "stack_name": stack_name,
            "template": f"templates/{suffix}.json",
            "sha256": sha256_file(target),
            "assets": sorted({asset["key"] for asset in packaged}),
        })

    # Scripts and the merged (non-secret) client config travel in the bundle.
    for filename in BUNDLE_FILES:
        shutil.copy2(HERE / filename, out_dir / filename)
    runbook = HERE / "RUNBOOK.md"
    if runbook.exists():
        shutil.copy2(runbook, out_dir / "README.md")
    (out_dir / "client_config.json").write_text(
        json.dumps(config, indent=2) + "\n")

    # Public review page (reviewUiPublic): rendered here and uploaded into the
    # existing S3 bucket by deploy.py once the API URL is known.
    review_page = None
    details = review_ui_public_details(config)
    if details:
        page_html, _csp = render_review_page(config)
        page_path = out_dir / "review" / "index.html"
        page_path.parent.mkdir(exist_ok=True)
        page_path.write_text(page_html, encoding="utf-8")
        review_page = {"file": "review/index.html", **details}

    files = []
    for path in sorted(out_dir.rglob("*")):
        if path.is_file() and path.name != "bundle.json":
            rel = path.relative_to(out_dir).as_posix()
            files.append({"path": rel, "sha256": sha256_file(path),
                          "bytes": path.stat().st_size})

    bundle = {
        "bundle_version": 1,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_commit": source_commit,
        "name": prefix,
        "prefix": prefix,
        "account": account,
        "region": region,
        "api_stage": config.get("apiStageName", "dev"),
        "features": resolve_features(config),
        "assets_bucket": assets_bucket,
        "client_config": "client_config.json",
        "stacks": templates,
        "assets": sorted(all_assets.values(), key=lambda a: a["key"]),
        "files": files,
    }
    if review_page:
        bundle["review_ui_page"] = review_page
    (out_dir / "bundle.json").write_text(json.dumps(bundle, indent=2) + "\n")
    return bundle


def synthesize(merged_config: dict, synth_dir: Path) -> None:
    """Run the CDK app in-process via python (no CDK CLI/bootstrap needed)."""
    synth_dir = Path(synth_dir)
    synth_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(merged_config, fh)
        config_path = fh.name
    env = os.environ.copy()
    env["IR_CONFIG_PATH"] = config_path
    env["IR_SYNTH_OUTDIR"] = str(synth_dir)
    try:
        proc = subprocess.run(
            [sys.executable, str(INFRA / "app.py")],
            cwd=str(INFRA), env=env, capture_output=True, text=True)
    finally:
        try:
            os.unlink(config_path)
        except OSError:
            pass
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout or "").splitlines()[-20:])
        raise RuntimeError(f"CDK synthesis failed:\n{tail}")


def source_commit() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(INFRA),
            capture_output=True, text=True, check=True)
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


def build_bundle(client_config_path, out_dir,
                 base_config_path=DEFAULT_BASE_CONFIG) -> dict:
    with open(client_config_path) as fh:
        client_config = json.load(fh)
    merged = merge_config(client_config, base_config_path)
    with tempfile.TemporaryDirectory(prefix="ir-synth-") as synth_dir:
        synthesize(merged, Path(synth_dir))
        return build_bundle_from_synth(merged, synth_dir, out_dir,
                                       source_commit=source_commit())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a self-contained IR Blaster client deployment bundle.")
    parser.add_argument("--config", required=True,
                        help="client config JSON (see client_config.example.json)")
    parser.add_argument("--out", required=True,
                        help="output directory for the bundle (must be absent/empty)")
    parser.add_argument("--base-config", default=str(DEFAULT_BASE_CONFIG),
                        help="defaults config to merge client values over")
    args = parser.parse_args(argv)
    try:
        bundle = build_bundle(args.config, args.out, args.base_config)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    out = Path(args.out)
    print(f"Bundle created: {out}")
    print(f"  stacks: {', '.join(s['stack_name'] for s in bundle['stacks'])}")
    print(f"  assets: {len(bundle['assets'])} in {bundle['assets_bucket']}")
    print(f"  files: {len(bundle['files'])}")
    print(f"  next: python {out / 'deploy.py'} --dry-run")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
