"""Route a test event to the identity production resolves for that caller.

Every IR caller is a signed-in Cognito user (the mobile app), so a test event
carries token claims and `module.handler` resolves the identity exactly as in
production. `as_caller` is kept as the common entry point used by the handler
suites.
"""


def as_caller(module):
    """Return an entry point `(event, context) -> response` for `module`."""

    def entry(event, context=None):
        return module.handler(event, context)

    return entry
