"""Request middleware: the single entry point for every IR handler (COM-04).

Responsibilities, in order:
  1. correlation id and structured request log
  2. size / content-type guard
  3. identity extraction and permission check          (COM-02)
     app:        any signed-in Cognito user (read only)
     controller: AWS-signed with credentials issued for its X.509
                 certificate (read + learn), see controller_auth.py
  4. per-identity rate limiting                         (COM-03)
  5. handler invocation under a central exception mapper (COM-04)
  6. audit + business/security metrics                   (COM-08, COM-12)
  7. response encryption per configured mode             (COM-01)

Handlers stay small: they receive a `Request` and return `(data, code,
message)` or raise AppError. Everything else is uniform.
"""
import json
import time

from . import (
    applog,
    audit,
    config,
    crypto,
    errors,
    metrics,
    ratelimit,
    response,
    validators,
)

MAX_BODY_BYTES = 128 * 1024


_SENSITIVE_HEADERS = {"authorization", "cookie", "x-api-key", "idempotency-key"}


def _body_keys(raw):
    """Top-level key names only — never values."""
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ["<unparseable>"]
    return sorted(parsed.keys()) if isinstance(parsed, dict) else ["<non-object>"]


def _header_names(headers):
    """Header names only, with the presence of sensitive ones marked."""
    if not headers:
        return []
    return sorted(
        f"{name}:<present>" if name.lower() in _SENSITIVE_HEADERS else name
        for name in headers
    )


def _safe_json(raw):
    """Parse a JSON string for logging; drop it entirely if unparseable.

    An unparseable body is exactly the input most likely to contain something
    unexpected, so it is not logged at all rather than logged raw.
    """
    if not raw:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return "<unparseable>"
    return parsed


class Request:
    __slots__ = ("event", "context", "request_id", "identity", "permission",
                 "route", "started")

    def __init__(self, event, context, request_id, identity, permission, route, started):
        self.event = event
        self.context = context
        self.request_id = request_id
        self.identity = identity
        self.permission = permission
        self.route = route
        self.started = started

    @property
    def body(self):
        return response.body(self.event)

    @property
    def query(self):
        return response.query(self.event)

    @property
    def method(self):
        return self.event.get("httpMethod", "GET")

    def header(self, name: str):
        for key, value in (self.event.get("headers") or {}).items():
            if key.lower() == name.lower():
                return value
        return None

    @property
    def actor(self):
        return self.identity["principal"]

    @property
    def controller_id(self):
        return self.identity["controller_id"]

    @property
    def is_controller(self) -> bool:
        """True only for a certificate-proven device identity."""
        return self.identity.get("kind") == "controller"

    @property
    def encryption_kid(self):
        return self.header("X-Encryption-Key-Id")


def _size_guard(event) -> None:
    raw = event.get("body") or ""
    if len(raw.encode("utf-8")) > MAX_BODY_BYTES:
        raise errors.AppError("PAYLOAD_TOO_LARGE")
    if event.get("httpMethod") in ("POST", "PUT", "PATCH"):
        headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
        ctype = (headers.get("content-type") or "").split(";")[0].strip().lower()
        if ctype and ctype != "application/json":
            raise errors.AppError("UNSUPPORTED_MEDIA_TYPE")


def _render(request_id: str, result, *, controller_id, started):
    """Encrypt in place and attach the latency header.

    R3-04: never re-derives the status code. Whatever `result["statusCode"]`
    already holds is what goes back on the wire — encryption is a body
    transformation only.
    """
    status = result.get("statusCode", 500)
    try:
        envelope = crypto.maybe_encrypt(
            result, controller_id=controller_id, request_id=request_id)
    except errors.AppError as exc:
        applog.error("response encryption failed", request_id=request_id,
                     error_code=exc.code)
        metrics.emit("EncryptionFailure", 1, Route="middleware")
        if config.RESPONSE_ENCRYPTION == "enforce":
            # #2: never fall back to plaintext. Replace the body entirely with a
            # non-sensitive envelope rather than leaking the original payload.
            # The status code is still preserved.
            envelope = response.error(
                503, "SERVICE_UNAVAILABLE",
                "Response encryption is unavailable", request_id)
        else:
            envelope = dict(result)
            envelope["headers"] = {**envelope.get("headers", {}),
                                   "X-Encryption": "failed"}

    # Defensive: a body transformation must never move the status code.
    envelope["statusCode"] = status
    envelope["headers"] = {
        **envelope.get("headers", {}),
        "X-Response-Time-Ms": str(int((time.time() - started) * 1000)),
    }
    return envelope


def handle(handler_fn, permission: str, route_class: str, *,
           limit: int = 20, burst: int = 40, identity_fn=None):
    """Wrap a handler function as a Lambda entry point.

    `identity_fn(event) -> identity dict` defaults to validators.identity, which
    resolves whatever API Gateway verified (Cognito claims or an AWS signature).
    It exists as an injection point for tests; nothing in the event body can
    influence which identity is used.
    """
    resolve_identity = identity_fn or validators.identity

    def wrapper(event, context):
        started = time.time()
        rid = response.request_id(event)
        identity = None

        # R3-13: headers and body are logged as parsed, recursively redacted
        # structures. Logging the raw JSON string means the redactor sees an
        # opaque string and the nested button_code would be written verbatim.
        # #9: log safe metadata only. Even a redacted payload puts appliance
        # identifiers and code data into a shared log stream; the shape and the
        # caller are enough to debug a request.
        applog.info(
            "request received", request_id=rid, route=route_class,
            method=event.get("httpMethod"), path=event.get("path"),
            body_bytes=len((event.get("body") or "").encode("utf-8")),
            body_keys=_body_keys(event.get("body")),
            header_names=_header_names(event.get("headers")),
        )
        metrics.emit("RequestsCount", 1, Route=route_class)

        try:
            _size_guard(event)
            identity = resolve_identity(event)
            validators.require(identity, permission)
            # The switch is checked here, not inside ratelimit.check, so a
            # disabled limiter costs nothing at all and cannot hide behind an
            # early return that still imports/creates a DynamoDB client.
            if config.RATE_LIMIT_ENABLED:
                ratelimit.check(identity["principal"], route_class,
                                limit=limit, burst=burst)

            request = Request(event, context, rid, identity, permission,
                              route_class, started)
            data, code, message, status = handler_fn(request)

            envelope = _render(
                rid,
                response.ok(data, code, message, status=status, request_id=rid),
                controller_id=identity.get("controller_id"),
                started=started,
            )
            applog.info("request completed", request_id=rid, route=route_class,
                        status=status, app_code=code,
                        latency_ms=int((time.time() - started) * 1000))
            metrics.emit("LatencyMs", int((time.time() - started) * 1000),
                         Route=route_class)
            return envelope

        except errors.AppError as exc:
            return _fail(event, rid, identity, route_class, exc, started)
        except Exception as exc:  # noqa: BLE001 - central mapper, must not leak
            applog.error("unhandled error", request_id=rid, route=route_class,
                         error_type=type(exc).__name__, error=str(exc))
            metrics.emit("DependencyFailure", 1, Route=route_class)
            exc = errors.AppError("INTERNAL_SERVER_ERROR")
            return _fail(event, rid, identity, route_class, exc, started)

    return wrapper


def _fail(event, rid, identity, route_class, exc: errors.AppError, started):
    actor = identity["principal"] if identity else "anonymous"
    target = event.get("path") or route_class

    if exc.status == 401 or exc.status == 403:
        metrics.emit("AuthDenied", 1, Route=route_class)
        audit.record("SECURITY", route_class, exc.code, actor=actor,
                     target=target, request_id=rid, details=exc.details)
    elif exc.status == 429:
        metrics.emit("RateLimited", 1, Route=route_class)
        audit.record("SECURITY", route_class, "RATE_LIMITED", actor=actor,
                     target=target, request_id=rid)
    elif exc.status == 422 or exc.status == 400:
        metrics.emit("ValidationFailed", 1, Route=route_class)

    applog.warn("request rejected", request_id=rid, route=route_class,
                status=exc.status, app_code=exc.code)

    envelope = response.error(exc.status, exc.code, exc.message, rid,
                              retryable=exc.retryable, details=exc.details)
    if exc.retry_after is not None:
        envelope["headers"] = {**envelope.get("headers", {}),
                               "Retry-After": str(exc.retry_after)}

    return _render(rid, envelope,
                   controller_id=identity.get("controller_id") if identity else None,
                   started=started)
