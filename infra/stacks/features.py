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

FEATURE_NAMES = ("review", "docs", "alarms", "metrics")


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
