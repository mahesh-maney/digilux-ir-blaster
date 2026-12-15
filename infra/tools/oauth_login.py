"""One-time interactive sign-in that stores Cognito refresh tokens for Postman.

Why this exists: the IR API validates *access* tokens, and Cognito only puts
the platform's custom scopes (smarthome_server/read|write) in tokens minted by
the OAuth endpoints. InitiateAuth tokens carry only
aws.cognito.signin.user.admin, so the Postman collection cannot mint its own.

Run once per role. It opens the hosted UI in your browser, exchanges the code
with PKCE, and writes the access + refresh tokens into the gitignored dev
Postman environment. The collection then refreshes tokens by itself, in both
the Postman app and newman.

    infra/.venv/bin/python infra/tools/oauth_login.py app
    infra/.venv/bin/python infra/tools/oauth_login.py reviewer

The client already allows the callback http://localhost:9999/callback, so no
Cognito or shared-pool change is needed.
"""
import argparse
import base64
import hashlib
import json
import os
import secrets
import subprocess
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

INFRA = Path(__file__).resolve().parents[1]
DEFAULT_ENV = INFRA / ".local/postman/digilux-ir-dev-ready.postman_environment.json"
AUTH_URL = "https://auth.digilux.co.in/oauth2/authorize"
TOKEN_URL = "https://auth.digilux.co.in/oauth2/token"
REDIRECT = "http://localhost:9999/callback"
SCOPES = "openid email smarthome_server/read smarthome_server/write"
CLIENT_ID = "q7189jitfkk4ttesepkgls491"
REVIEWER_GROUP = "admin"

# role -> (access-token env key, refresh-token env key)
SLOTS = {
    "app": ("accessToken", "refreshToken"),
    "reviewer": ("reviewerAccessToken", "reviewerRefreshToken"),
}


def claims(token: str) -> dict:
    part = token.split(".")[1] + "=" * (-len(token.split(".")[1]) % 4)
    return json.loads(base64.urlsafe_b64decode(part))


def env_value(env: dict, key: str) -> str:
    for v in env.get("values", []):
        if v.get("key") == key:
            return str(v.get("value") or "")
    return ""


def env_set(env: dict, key: str, value: str) -> None:
    for v in env.get("values", []):
        if v.get("key") == key:
            v["value"] = value
            v.setdefault("type", "default")
            return
    env.setdefault("values", []).append({"key": key, "value": value, "type": "default"})


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("role", choices=sorted(SLOTS))
    ap.add_argument("--env", default=str(DEFAULT_ENV),
                    help=f"Postman environment to update (default: {DEFAULT_ENV})")
    ap.add_argument("--no-browser", action="store_true",
                    help="print the sign-in URL instead of opening a browser")
    args = ap.parse_args()

    env_path = Path(args.env)
    if not env_path.exists():
        print(f"No environment at {env_path}. Run tools/dev_test_controller.py postman-env first.")
        return 2
    env = json.load(open(env_path))
    client_id = env_value(env, "cognitoClientId") or CLIENT_ID

    verifier = base64.urlsafe_b64encode(os.urandom(48)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(16)
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "response_type": "code", "scope": SCOPES,
        "redirect_uri": REDIRECT, "code_challenge": challenge,
        "code_challenge_method": "S256", "state": state,
        # Always show the sign-in form: the browser otherwise reuses the
        # hosted-UI session, which gives you the wrong account (e.g. the app
        # user when you asked for the reviewer).
        "prompt": "login"})

    captured: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            captured.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<h2>Signed in. You can close this tab and return to the terminal.</h2>")

        def log_message(self, *a):
            pass

    try:
        server = HTTPServer(("127.0.0.1", 9999), Handler)
    except OSError:
        print("Port 9999 is busy. Stop the process using it (the login callback needs it).")
        return 2

    print(f"Sign in in the browser to store the {args.role} token.")
    print(url, flush=True)
    if not args.no_browser:
        subprocess.run(["open", url], check=False)
    server.handle_request()
    server.server_close()

    if captured.get("state") != state:
        print("State mismatch - sign-in abandoned. Nothing was saved.")
        return 1
    code = captured.get("code", "")
    if not code:
        print(f"No authorization code in the callback: {captured or 'no query'}")
        return 1

    data = urllib.parse.urlencode({
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "redirect_uri": REDIRECT, "code_verifier": verifier}).encode()
    req = urllib.request.Request(TOKEN_URL, data=data, headers={
        "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            tok = json.load(r)
    except Exception as exc:  # noqa: BLE001 - show why the exchange failed
        print(f"Token exchange failed: {exc}")
        return 1

    access, refresh = tok.get("access_token"), tok.get("refresh_token")
    if not access or not refresh:
        print(f"Token response missing access_token/refresh_token: {sorted(tok)}")
        return 1

    a = claims(access)
    groups = a.get("cognito:groups") or []
    if isinstance(groups, str):
        groups = [g for g in groups.strip("[]").split()]
    print(f"signed in as {a.get('username')!r}  token_use={a.get('token_use')}  "
          f"groups={groups}  scope={a.get('scope')}")
    if "smarthome_server/read" not in str(a.get("scope", "")):
        print("WARNING: this token has no smarthome_server/read scope; the API will reject it.")
    if args.role == "reviewer" and REVIEWER_GROUP not in groups:
        print(f"WARNING: this user is not in the {REVIEWER_GROUP!r} group; "
              "review routes will return 403.")
    if args.role == "app" and REVIEWER_GROUP in groups:
        print(f"NOTE: this user IS in {REVIEWER_GROUP!r}; use it for reviewer too if you like.")

    access_key, refresh_key = SLOTS[args.role]
    env_set(env, access_key, access)
    env_set(env, refresh_key, refresh)
    env.setdefault("_postman_variable_scope", "environment")
    json.dump(env, open(env_path, "w"), indent=2, ensure_ascii=False)
    os.chmod(env_path, 0o600)
    print(f"Saved the {args.role} access + refresh token to {env_path}")
    print("Re-import that environment in Postman once; the collection refreshes on its own after that.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
