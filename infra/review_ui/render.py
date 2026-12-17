"""Render the review page: one self-contained HTML file.

The page source is `index.html` in this folder. Rendering puts the runtime
settings into it (where to sign in, which group may review) and computes the
Content-Security-Policy that allows exactly its own inline script and style,
so the page can be served with `script-src` locked to a hash.

Used by the CDK stack (uploaded to S3, served through the IR API at /review)
and by tools/local_api.py (served at /review against the local harness).
"""
import base64
import hashlib
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
INFRA = os.path.dirname(HERE)
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".svg": "image/svg+xml", ".webp": "image/webp"}
MAX_LOGO_BYTES = 200 * 1024


def logo_data_uri(path: str | None) -> str | None:
    """The logo file (relative to infra/, or absolute) as a data: URI, or None.

    Embedding keeps the page one self-contained file and lets the CSP stay at
    `img-src data:`; nothing is fetched from anywhere else.
    """
    if not path:
        return None
    full = path if os.path.isabs(path) else os.path.join(INFRA, path)
    ext = os.path.splitext(full)[1].lower()
    if ext not in _IMAGE_TYPES:
        raise ValueError(f"logo must be one of {sorted(_IMAGE_TYPES)}: {path}")
    with open(full, "rb") as fh:
        data = fh.read()
    if len(data) > MAX_LOGO_BYTES:
        raise ValueError(f"logo is {len(data)} bytes; keep it under {MAX_LOGO_BYTES}")
    return f"data:{_IMAGE_TYPES[ext]};base64,{base64.b64encode(data).decode()}"


TEMPLATE =os.path.join(HERE, "index.html")
PLACEHOLDER = "/*__REVIEW_CONFIG__*/null"


def _sha256(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode() + "'"


def render(settings: dict) -> tuple[str, str]:
    """Return (html, content_security_policy) for these settings.

    settings: authMode ("cognito" | "local"), region, clientId, reviewerGroup,
    and optionally logo (a data: URI, see logo_data_uri) and logoAlt.
    """
    with open(TEMPLATE, encoding="utf-8") as fh:
        html = fh.read()
    if html.count(PLACEHOLDER) != 1:
        raise ValueError("review page template must contain the config placeholder once")
    # json.dumps never emits "</", so the value cannot close the script element.
    html = html.replace(PLACEHOLDER, json.dumps(settings, sort_keys=True).replace("</", "<\\/"))

    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    styles = re.findall(r"<style>(.*?)</style>", html, flags=re.S)
    if len(scripts) != 1 or len(styles) != 1:
        raise ValueError("review page must have exactly one inline <script> and <style>")

    connect = ["'self'"]
    if settings.get("authMode") == "cognito":
        connect.append(settings.get("cognitoDomain", "https://auth.digilux.co.in"))
    csp = "; ".join((
        "default-src 'none'",
        f"script-src {_sha256(scripts[0])}",
        f"style-src {_sha256(styles[0])}",
        f"connect-src {' '.join(connect)}",
        "img-src data:",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ))
    return html, csp


DOCS_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Digilux IR API</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5.17.14/swagger-ui.css">
  <style>body { margin: 0; } .topbar { display: none; }</style>
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5.17.14/swagger-ui-bundle.js"></script>
  <script>
    window.onload = () => {
      const ui = SwaggerUIBundle({
        spec: __SPEC__,
        dom_id: "#swagger-ui",
        deepLinking: true,
        persistAuthorization: true,
        defaultModelsExpandDepth: -1,
        oauth2RedirectUrl: location.origin
          + location.pathname.replace(/\/docs\/?$/, "/docs/oauth2-redirect.html")
      });
      ui.initOAuth({
        clientId: "__CLIENT__",
        scopes: "openid email smarthome_server/read smarthome_server/write",
        usePkceWithAuthorizationCodeGrant: true
      });
    };
  </script>
</body>
</html>
"""

DOCS_CSP = ("default-src 'none'; script-src https://unpkg.com 'unsafe-inline'; "
            "style-src https://unpkg.com 'unsafe-inline'; img-src data:; "
            "connect-src 'self' https://auth.digilux.co.in; base-uri 'none'; "
            "frame-ancestors 'none'")

REDIRECT_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>OAuth redirect</title></head>
<body>
<script>
  "use strict";
  (function () {
    const oauth2 = window.opener.swaggerUIRedirectOauth2;
    const redirectUrl = oauth2.redirectUrl;
    const raw = /code|token|error/.test(window.location.hash)
      ? window.location.hash.substring(1) : location.search.substring(1);
    const query = raw ? JSON.parse('{"' + raw.replace(/&/g, '","')
      .replace(/=/g, '":"') + '"}', (key, value) =>
        key === "" ? value : decodeURIComponent(value)) : {};
    const isValid = query.state === oauth2.state;
    window.opener.swaggerUIRedirectOauth2.callback({
      auth: oauth2, token: query, isValid: isValid, redirectUrl: redirectUrl
    });
    if (!isValid) alert("Invalid OAuth state");
    window.close();
  })();
</script>
</body>
</html>
"""


def render_docs(spec_path: str, client_id: str) -> tuple[str, str, str]:
    """Return (html, content_security_policy, oauth_redirect_html).

    The OpenAPI document is embedded; Swagger UI runs the Cognito authorization
    code flow with PKCE, so no credentials are in the page.
    """
    with open(spec_path, encoding="utf-8") as fh:
        spec = json.load(fh)
    html = DOCS_TEMPLATE.replace("__SPEC__", json.dumps(spec)).replace(
        "__CLIENT__", client_id)
    return html, DOCS_CSP, REDIRECT_HTML
