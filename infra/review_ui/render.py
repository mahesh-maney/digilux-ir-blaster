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
from html import escape
from urllib.parse import urlsplit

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
# Marker left in the HTML body for the deploy script to replace with the live
# API base URL. It sits outside the script, so the CSP hash is unaffected.
API_BASE_PLACEHOLDER = "__IR_API_BASE__"


def _sha256(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode() + "'"


def render(settings: dict, *, api_base: str | None = None,
           embed_csp: bool = False) -> tuple[str, str]:
    """Return (html, content_security_policy) for these settings.

    settings: authMode ("cognito" | "local"), region, clientId, reviewerGroup,
    and optionally logo (a data: URI, see logo_data_uri), logoAlt and brand.

    api_base: when set, the page takes its API base from the body attribute
    `data-ir-api-base` instead of deriving it from its own path (the page is
    hosted away from the API, e.g. in a public S3 bucket). Passing
    API_BASE_PLACEHOLDER leaves the value for the deploy script to fill in.
    embed_csp: embed the policy as a <meta> tag too (needed when served as a
    static S3 object, where no response headers can be configured).
    """
    settings = dict(settings)
    if not settings.get("brand"):
        settings["brand"] = settings.get("logoAlt") or ""
    with open(TEMPLATE, encoding="utf-8") as fh:
        html = fh.read()
    if html.count(PLACEHOLDER) != 1:
        raise ValueError("review page template must contain the config placeholder once")
    # json.dumps never emits "</", so the value cannot close the script element.
    html = html.replace(PLACEHOLDER, json.dumps(settings, sort_keys=True).replace("</", "<\\/"))
    if api_base:
        if html.count("<body>") != 1:
            raise ValueError("review page template must contain one plain <body> tag")
        html = html.replace(
            "<body>", f'<body data-ir-api-base="{escape(api_base, quote=True)}">', 1)

    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    styles = re.findall(r"<style>(.*?)</style>", html, flags=re.S)
    if len(scripts) != 1 or len(styles) != 1:
        raise ValueError("review page must have exactly one inline <script> and <style>")

    connect = ["'self'"]
    if settings.get("authMode") == "cognito":
        connect.append(settings.get("cognitoDomain", "https://auth.digilux.co.in"))
    if api_base:
        if API_BASE_PLACEHOLDER in api_base:
            connect.append(f"https://*.execute-api.{settings['region']}.amazonaws.com")
        else:
            parts = urlsplit(api_base)
            if parts.scheme and parts.netloc:
                connect.append(f"{parts.scheme}://{parts.netloc}")
    directives = [
        "default-src 'none'",
        f"script-src {_sha256(scripts[0])}",
        f"style-src {_sha256(styles[0])}",
        f"connect-src {' '.join(connect)}",
        "img-src data:",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ]
    csp = "; ".join(directives)
    if embed_csp:
        # frame-ancestors is ignored in a <meta> policy; leave it out there.
        meta_content = escape(
            "; ".join(d for d in directives if not d.startswith("frame-ancestors ")),
            quote=True)
        meta = f'<meta http-equiv="Content-Security-Policy" content="{meta_content}">\n'
        html = html.replace("<title>", meta + "<title>", 1)
    return html, csp


DOCS_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Digilux IR API</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5.17.14/swagger-ui.css">
  <style>
    body { margin: 0; }
    .topbar { display: none; }
    #authbar { display: flex; gap: 12px; align-items: center; padding: 10px 16px;
               font: 14px sans-serif; background: #1f2937; color: #fff; }
    #authbar button { font: inherit; padding: 6px 12px; border-radius: 4px; border: 0;
                      background: #2563eb; color: #fff; cursor: pointer; }
    #authbar .err { color: #fca5a5; }
  </style>
</head>
<body>
  <div id="authbar">
    <strong>Digilux IR API</strong>
    <span id="who"></span>
    <button id="signin" type="button">Sign in with Digilux</button>
  </div>
  <div id="swagger-ui"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5.17.14/swagger-ui-bundle.js"></script>
  <script>
    const TOKEN_KEY = "ir.docsToken";
    const clientId = "__CLIENT__";
    const redirectUrl = () => location.origin
      + location.pathname.replace(/\/docs\/?$/, "/docs/oauth2-redirect.html");
    const b64url = (bytes) => btoa(String.fromCharCode(...bytes))
      .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    const token = () => sessionStorage.getItem(TOKEN_KEY);

    async function signIn() {
      const verifier = b64url(crypto.getRandomValues(new Uint8Array(48)));
      const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
      const state = b64url(crypto.getRandomValues(new Uint8Array(16)));
      sessionStorage.setItem("ir.docsVerifier", verifier);
      sessionStorage.setItem("ir.docsState", state);
      const params = new URLSearchParams({
        client_id: clientId, response_type: "code",
        scope: "openid email smarthome_server/read smarthome_server/write",
        redirect_uri: redirectUrl(),
        code_challenge: b64url(new Uint8Array(digest)),
        code_challenge_method: "S256", state,
      });
      location.assign("https://auth.digilux.co.in/oauth2/authorize?" + params.toString());
    }

    async function exchange(code, state) {
      if (state !== sessionStorage.getItem("ir.docsState")) throw new Error("Sign-in state mismatch");
      const res = await fetch("https://auth.digilux.co.in/oauth2/token", {
        method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "authorization_code", client_id: clientId, code,
          redirect_uri: redirectUrl(),
          code_verifier: sessionStorage.getItem("ir.docsVerifier") || "",
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.access_token) throw new Error(data.error_description || "Sign-in failed");
      sessionStorage.setItem(TOKEN_KEY, data.access_token);
      history.replaceState({}, "", location.pathname);
    }

    function bar(message) {
      const who = document.getElementById("who");
      const btn = document.getElementById("signin");
      if (token()) { who.textContent = "Signed in"; btn.textContent = "Sign out"; }
      else { who.textContent = message || ""; btn.textContent = "Sign in with Digilux"; }
    }

    function boot() {
      const ui = SwaggerUIBundle({
        spec: __SPEC__, dom_id: "#swagger-ui",
        deepLinking: true, persistAuthorization: true, defaultModelsExpandDepth: -1,
      });
      if (token()) ui.preauthorizeApiKey("cognito", token());
      bar("");
      document.getElementById("signin").onclick = () => {
        if (token()) { sessionStorage.removeItem(TOKEN_KEY); location.reload(); }
        else signIn();
      };
    }

    window.onload = async () => {
      const q = new URLSearchParams(location.search);
      if (q.has("code")) {
        try { await exchange(q.get("code"), q.get("state")); }
        catch (e) { bar(e.message); }
      } else if (q.has("error")) {
        bar(q.get("error_description") || q.get("error"));
      }
      boot();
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
<head><meta charset="utf-8"><title>Signing in…</title></head>
<body>
<script>
  "use strict";
  (function () {
    const q = location.search.substring(1);
    const docs = location.pathname.replace(/\/oauth2-redirect\.html$/, "");
    location.replace(docs + (q ? "?" + q : ""));
  })();
</script>
</body>
</html>
"""


def render_docs(spec_path: str, client_id: str) -> tuple[str, str, str]:
    """Return (html, content_security_policy, oauth_redirect_html)."""
    with open(spec_path, encoding="utf-8") as fh:
        spec = json.load(fh)
    html = DOCS_TEMPLATE.replace("__SPEC__", json.dumps(spec)).replace(
        "__CLIENT__", client_id)
    return html, DOCS_CSP, REDIRECT_HTML
