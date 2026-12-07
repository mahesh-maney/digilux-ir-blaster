"""Route a test event to the identity production would resolve for that caller.

IR has two kinds of caller:

  user        the mobile app, Cognito-authenticated, read only
  controller  a device, AWS-signed with credentials issued for its X.509
              certificate, read + learn

Production resolves a controller from the verified signature and the IoT
registry (ir_shared/controller_auth.py; covered end to end, against moto, in
test_controller_auth.py). Unit tests that exercise handler logic do not need
that machinery, so they mark a controller caller by putting the marker below in
the test event's groups claim. This helper then runs the module's `_dispatch`
through the middleware with a controller identity, using the same permission
and limits as the module's deployed handler.

The marker is a test convention only: production code reads no Cognito groups,
so a real token carrying this group is still just a user. That is asserted in
test_middleware.py.
"""

CONTROLLER_MARKER = "controller:learn"
TEST_CERTIFICATE_ID = "0" * 64

# module name -> (permission, route class, limit, burst), as each module's handler
_CONTROLLER_ROUTES = {
    "learn.handler": ("learn", "learn", 10, 20),
    "codes.handler": ("read", "codes", 20, 40),
}


def _claims(event):
    return ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}


def as_caller(module):
    """Return an entry point `(event, context) -> response` for `module`."""

    def entry(event, context=None):
        # Imported per call: suites reload ir_shared modules between scenarios.
        from ir_shared import middleware, validators

        claims = _claims(event)
        groups = {g.strip() for g in (claims.get("cognito:groups") or "").split(",")}
        controller_id = claims.get("sub")
        route = _CONTROLLER_ROUTES.get(module.__name__)
        if CONTROLLER_MARKER in groups and controller_id and route:
            permission, route_class, limit, burst = route
            identity = validators.controller_identity(controller_id, TEST_CERTIFICATE_ID)
            wrapped = middleware.handle(
                module._dispatch, permission=permission, route_class=route_class,
                limit=limit, burst=burst, identity_fn=lambda _e: identity)
            return wrapped(event, context)
        return module.handler(event, context)

    return entry
