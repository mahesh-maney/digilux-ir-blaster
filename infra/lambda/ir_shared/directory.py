"""Friendly reviewer labels for Cognito user ids (subs).

The review page is internal, and a raw sub UUID tells a reviewer nothing.
Resolve subs to a human label (by default the Cognito `email` attribute)
through AdminGetUser, with a short in-process cache. Lookup failures
(missing permission, missing user, throttling) never fail a review request:
the id is simply omitted and the UI falls back to the shortened sub.
"""
import os
import time

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", "ap-south-1")
DEFAULT_ATTRIBUTE = "email"
DEFAULT_CACHE_SECONDS = 300

_client = None
_cache: dict[str, tuple[float, str | None]] = {}


def _client_instance():
    global _client
    if _client is None:
        _client = boto3.client("cognito-idp", region_name=REGION)
    return _client


def _label_from(user: dict, attribute: str) -> str | None:
    attrs = {a.get("Name"): a.get("Value")
             for a in (user.get("UserAttributes") or [])}
    for key in (attribute, "email", "preferred_username", "name", "username"):
        value = (attrs.get(key) or "").strip()
        if value:
            return value
    username = (user.get("Username") or "").strip()
    return username or None


def _lookup(sub: str, pool_id: str, attribute: str) -> str | None:
    if not pool_id or not sub or sub.lower() in ("local-reviewer", "local-user"):
        return None
    try:
        response = _client_instance().admin_get_user(
            UserPoolId=pool_id, Username=sub)
    except ClientError:
        return None
    except Exception:  # noqa: BLE001 - labels are best-effort only
        return None
    label = _label_from(response, attribute)
    # A username equal to the sub adds no information over the UI fallback.
    if label == sub:
        return None
    return label


def _pool_ids() -> list[str]:
    """Pools to look subs up in: app pool first, then the reviewer/admin pool
    (split-pool deployments keep submitters and reviewers in different pools)."""
    pools = []
    for env in ("COGNITO_USER_POOL_ID", "COGNITO_ADMIN_USER_POOL_ID"):
        pool = os.environ.get(env, "").strip()
        if pool and pool not in pools:
            pools.append(pool)
    return pools


def labels(subs) -> dict:
    """Map sub -> friendly label. Unknown/failed subs are omitted."""
    pools = _pool_ids()
    attribute = os.environ.get("USER_LABEL_ATTRIBUTE", DEFAULT_ATTRIBUTE).strip() or DEFAULT_ATTRIBUTE
    try:
        cache_seconds = int(os.environ.get("USER_LABEL_CACHE_SECONDS",
                                           str(DEFAULT_CACHE_SECONDS)))
    except ValueError:
        cache_seconds = DEFAULT_CACHE_SECONDS
    wanted = sorted({s for s in subs if isinstance(s, str) and s})
    if not pools or not wanted:
        return {}
    now = time.time()
    result = {}
    for sub in wanted:
        cached = _cache.get(sub)
        if cached is not None and now - cached[0] < cache_seconds:
            if cached[1]:
                result[sub] = cached[1]
            continue
        label = None
        for pool_id in pools:
            label = _lookup(sub, pool_id, attribute)
            if label:
                break
        _cache[sub] = (now, label)
        if label:
            result[sub] = label
    return result


def reset_cache() -> None:
    _cache.clear()
