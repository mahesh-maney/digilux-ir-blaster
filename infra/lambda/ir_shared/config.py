"""Runtime configuration, read once per Lambda cold start.

Every value is environment-driven so behaviour is changed by deployment
configuration, never by editing code.
"""
import json
import os

# Logging
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
LOG_DEBUG_SAMPLE = float(os.environ.get("LOG_DEBUG_SAMPLE", "0"))

# Browser access: set to the public review page's origin when the review page
# is hosted away from the API (public S3 bucket); empty keeps responses
# same-origin only (no Access-Control-Allow-Origin header).
CORS_ALLOW_ORIGIN = os.environ.get("CORS_ALLOW_ORIGIN", "")

# Redaction: comma-separated keys whose values are never logged.
REDACT_KEYS = {
    k.strip().lower()
    for k in os.environ.get(
        "REDACT_KEYS",
        "authorization,cookie,password,secret,token,button_code,raw_data,private_key,api_key",
    ).split(",")
    if k.strip()
}

def enabled(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# Per-identity rate limiter
RATE_LIMIT_ENABLED = enabled("RATE_LIMIT_ENABLED", True)
RATE_LIMIT_TABLE = os.environ.get("RATE_LIMIT_TABLE", "")
# Per-route bucket numbers come from config.rateLimits via the stack; these
# defaults only matter outside Lambda (local harness and tests).
RATE_LIMIT_LIMIT = int(os.environ.get("RATE_LIMIT_LIMIT", "20"))
RATE_LIMIT_BURST = int(os.environ.get("RATE_LIMIT_BURST", "40"))
RATE_LIMIT_AGGREGATE = int(os.environ.get("RATE_LIMIT_AGGREGATE", "0"))
RATE_LIMIT_TTL_SECONDS = int(os.environ.get("RATE_LIMIT_TTL_SECONDS", "3600"))
# #10: fail-closed is the safe default when writes are involved.
RATE_LIMIT_FAIL_CLOSED = enabled("RATE_LIMIT_FAIL_CLOSED", True)

# Audit trail
AUDIT_ENABLED = enabled("AUDIT_ENABLED", True)
AUDIT_TABLE = os.environ.get("AUDIT_TABLE", "")

# Durable idempotency
IDEMPOTENCY_TABLE = os.environ.get("IDEMPOTENCY_TABLE", "")
IDEMPOTENCY_TTL_SECONDS = int(os.environ.get("IDEMPOTENCY_TTL_SECONDS", "86400"))

# Pagination token signing
PAGINATION_SECRET = os.environ.get("PAGINATION_SECRET", "")
PAGINATION_KEY_ID = os.environ.get("PAGINATION_KEY_ID", "k1")

# Authoritative dictionary
DICTIONARY_VERSION = int(os.environ.get("DICTIONARY_VERSION", "1"))

# Firmware endpoint types: the device-type codes the firmware uses on the wire.
# The deployed value comes from `endpointTypes` in config/<env>.json (injected
# as ENDPOINT_TYPES by the Lambda stack); the fallback only covers local runs
# and tests, where no Lambda environment exists. The numbers must be identical
# in every environment and are versioned with the firmware.
def _load_json(name: str, default):
    raw = os.environ.get(name)
    if not raw:
        return default
    return json.loads(raw)


ENDPOINT_TYPES = _load_json("ENDPOINT_TYPES", {
    "AC": 100,
    "TV": 101,
    "AMPLIFIER": 102,
    "PROJECTOR": 103,
    "FAN": 104,
    "DTH": 105,
})
