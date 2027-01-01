"""Feature switches for client deployments.

Every feature is optional per config so one codebase can build the full
Digilux deployment (all features on) and a client deployment with only the
app-facing IR blaster API. Unknown keys or non-boolean values fail synthesis
instead of silently enabling the wrong surface.

    "features": {
      "review":  false,   # review Lambda, /submissions*, /stats, /review page
      "docs":    false,   # Swagger UI /docs and the OpenAPI page hosting
      "alarms":  false,   # AlarmsStack, SNS alerts topic and subscriptions
      "metrics": false    # custom CloudWatch metrics (EDF/EMF) + X-Ray tracing
    }

Omitted features default to enabled, so existing configs keep their behaviour.
"""
import re

FEATURE_NAMES = ("review", "docs", "alarms", "metrics")

COGNITO_POOL_ID = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d_[A-Za-z0-9]+$")

# `platformApi.basePath` is a Digilux platform concept (iot.digilux.co.in
# /smarthome). Client deployments expose the API at the domain root, so the
# base path is only honoured for Digilux domains.
DIGILUX_DOMAIN_SUFFIX = "digilux.co.in"

REVIEW_UI_PUBLIC_DEFAULT_PREFIX = "ir-review"


def resolve_features(config: dict) -> dict:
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


def ui_enabled(features: dict) -> bool:
    """The review-ui stack hosts the review page and/or the docs page."""
    return bool(features["review"] or features["docs"])


def is_digilux_domain(domain_name: str) -> bool:
    host = str(domain_name or "").strip().lower().rstrip("/")
    return host == DIGILUX_DOMAIN_SUFFIX or host.endswith("." + DIGILUX_DOMAIN_SUFFIX)


def platform_base_path(platform: dict | None) -> str:
    """Effective `platformApi.basePath`: empty for any non-Digilux domain.

    Digilux serves the platform API under `/smarthome`; client domains map the
    platform API at the root, so a stale basePath is ignored there.
    """
    if not isinstance(platform, dict):
        return ""
    if not is_digilux_domain(platform.get("domainName", "")):
        return ""
    return str(platform.get("basePath") or "").strip("/")


def review_ui_public(config: dict) -> dict | None:
    """Optional `reviewUiPublic` block: host the review page as an object in an
    existing public S3 bucket instead of the private review-ui stack."""
    block = config.get("reviewUiPublic")
    return block if isinstance(block, dict) and block else None


def review_ui_public_prefix(config: dict) -> str:
    block = review_ui_public(config)
    if not block:
        return ""
    return str(block.get("prefix") or REVIEW_UI_PUBLIC_DEFAULT_PREFIX).strip("/")


def review_ui_public_key(config: dict) -> str | None:
    block = review_ui_public(config)
    if not block:
        return None
    return f"{review_ui_public_prefix(config)}/index.html"


def review_ui_public_origin(config: dict) -> str | None:
    block = review_ui_public(config)
    if not block:
        return None
    return f"https://{block['bucket']}.s3.{block['region']}.amazonaws.com"


def review_ui_public_url(config: dict) -> str | None:
    block = review_ui_public(config)
    if not block:
        return None
    return f"{review_ui_public_origin(config)}/{review_ui_public_key(config)}"


def ui_stack_needed(config: dict, features: dict) -> bool:
    """ReviewUiStack hosts only privately served pages: the review page when
    not hosted publicly, and/or the docs page."""
    return bool((features["review"] and not review_ui_public(config))
                or features["docs"])


def split_admin_pool(config: dict) -> bool:
    """True when the review/admin users live in a separate Cognito pool.

    `cognitoAdminPoolId` (optional) names the reviewer pool; when absent the
    review page and review routes keep using the app pool (`cognitoUserPoolId`).
    """
    value = config.get("cognitoAdminPoolId")
    return isinstance(value, str) and bool(value.strip())


def cognito_admin_pool_id(config: dict) -> str:
    """Reviewer/admin pool id; falls back to the app pool in single-pool mode."""
    if split_admin_pool(config):
        return config["cognitoAdminPoolId"].strip()
    return str(config.get("cognitoUserPoolId") or "")
