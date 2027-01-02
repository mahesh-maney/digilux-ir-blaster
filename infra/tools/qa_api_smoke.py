#!/usr/bin/env python3
"""QA API smoke test for the Honeywell IR deployment (split-pool QA).

Runs every public, reviewer/admin and app endpoint and prints PASS / FAIL /
SKIP lines with a final summary. Standard library only (no pip installs).

This script does NOT perform login, OAuth or token refresh and never reads or
prints passwords. Supply access tokens you already have (e.g. copied from the
Postman QA environment after sign-in) via environment variables:

  QA_ADMIN_ACCESS_TOKEN   reviewer/admin-pool access token (optional)
  QA_APP_ACCESS_TOKEN     app-pool access token (optional)
  QA_BASE_URL             API base (default: QA execute-api URL)
  QA_PAGE_URL             public review page URL (default: QA S3 page)
  QA_ORIGIN               review page origin for CORS checks
  QA_PLATFORM_BASE        platform mirror base (default: api.nucleusqa...)
  QA_MANUFACTURER         manufacturer name (default: PSATQA)

Or pass each as a flag (same names lower-cased, e.g. --admin-token).

Example:
  QA_ADMIN_ACCESS_TOKEN='eyJ...' QA_APP_ACCESS_TOKEN='eyJ...' \
    python3 infra/tools/qa_api_smoke.py

Without tokens the public checks still run; reviewer/app checks are SKIP.
Test data uses a fresh `IR-SMOKE-<timestamp>` model and the `PSATQA`
manufacturer (created by the first learn), so it can be re-run.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULTS = {
    "base_url": "https://pisdmzodv0.execute-api.us-east-1.amazonaws.com/api",
    "page_url": "https://hon-nucleus-shared-qa.s3.us-east-1.amazonaws.com/ir-review/index.html",
    "origin": "https://hon-nucleus-shared-qa.s3.us-east-1.amazonaws.com",
    "platform_base": "https://api.nucleusqa.honeywell.com",
    "manufacturer": "PSATQA",
    "device_id": "qa-smoke-device",
}
TV = 101


def _json(text):
    try:
        return json.loads(text)
    except Exception:
        return None


def http_call(method, url, token=None, body=None, headers=None, timeout=30):
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = "Bearer " + token
    data = None
    if body is not None:
        hdrs["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, dict(res.headers), res.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode("utf-8", "ignore")


class Smoke:
    def __init__(self):
        self.results = []
        self.page_config = {}
        self.manufacturer_id = None

    def record(self, name, status, detail=""):
        self.results.append((name, status, detail))
        color = {"PASS": "\033[32m", "FAIL": "\033[31m", "SKIP": "\033[33m"}.get(status, "")
        reset = "\033[0m"
        if not sys.stdout.isatty():
            color = reset = ""
        print(f"{color}{status:4}{reset}  {name}" + (f"  - {detail}" if detail else ""))

    def run(self, name, fn, skip=None):
        if skip:
            self.record(name, "SKIP", skip)
            return None
        try:
            detail = fn()
            self.record(name, "PASS", detail or "")
            return True
        except Exception as exc:  # noqa: BLE001
            self.record(name, "FAIL", str(exc)[:240])
            return None

    def summary(self):
        counts = {"PASS": 0, "FAIL": 0, "SKIP": 0}
        for _, status, _ in self.results:
            counts[status] = counts.get(status, 0) + 1
        print(f"\n{counts['PASS']} passed, {counts['FAIL']} failed, {counts['SKIP']} skipped")
        return counts["FAIL"]


def require(cond, message):
    if not cond:
        raise AssertionError(message)


def api(base, method, path, token=None, body=None):
    status, headers, text = http_call(method, base.rstrip("/") + path, token=token, body=body)
    return status, headers, text, _json(text)


def ok_data(base, method, path, token, body=None, statuses=(200,)):
    status, _h, text, data = api(base, method, path, token=token, body=body)
    require(status in statuses, f"HTTP {status}: {text[:180]}")
    require(isinstance(data, dict) and data.get("success") is True,
            f"bad envelope: {text[:180]}")
    return data.get("data")


def learn(base, token, manufacturer, model, button_id, data_hex, device_id):
    return ok_data(base, "POST", "/api/v1/ir/codes/learn", token, body={
        "manufacturer": manufacturer, "device_type": TV, "model_number": model,
        "button_id": button_id, "device_id": device_id,
        "button_code": {"format": "DECODED", "protocol": "PSAT32",
                        "frequency_hz": 38000, "bit_length": 32, "data": data_hex},
    }, statuses=(202,))


def main(argv=None):
    parser = argparse.ArgumentParser(description="QA IR API smoke test (token-based)")
    parser.add_argument("--admin-token", default=os.environ.get("QA_ADMIN_ACCESS_TOKEN"))
    parser.add_argument("--app-token", default=os.environ.get("QA_APP_ACCESS_TOKEN"))
    parser.add_argument("--base-url", default=os.environ.get("QA_BASE_URL", DEFAULTS["base_url"]))
    parser.add_argument("--page-url", default=os.environ.get("QA_PAGE_URL", DEFAULTS["page_url"]))
    parser.add_argument("--origin", default=os.environ.get("QA_ORIGIN", DEFAULTS["origin"]))
    parser.add_argument("--platform-base", default=os.environ.get("QA_PLATFORM_BASE", DEFAULTS["platform_base"]))
    parser.add_argument("--manufacturer", default=os.environ.get("QA_MANUFACTURER", DEFAULTS["manufacturer"]))
    parser.add_argument("--device-id", default=os.environ.get("QA_DEVICE_ID", DEFAULTS["device_id"]))
    args = parser.parse_args(argv)
    base = args.base_url.rstrip("/")
    admin_token = args.admin_token
    app_token = args.app_token
    smoke = Smoke()

    # ── public checks ─────────────────────────────────────────────────────
    def check_page():
        status, headers, text = http_call("GET", args.page_url)
        require(status == 200, f"HTTP {status}")
        require("text/html" in headers.get("Content-Type", "").lower(), "not text/html")
        match = re.search(r"const CONFIG = (\{.*?\});", text)
        require(match, "embedded CONFIG not found")
        smoke.page_config = json.loads(match.group(1))
        require(smoke.page_config.get("clientId"), "no clientId in page config")
        require(smoke.page_config.get("cognitoDomain"), "no cognitoDomain in page config")
        api_base = re.search(r'data-ir-api-base="([^"]+)"', text)
        require(api_base and api_base.group(1).endswith("/api/v1/ir"), "API base missing in page")
        return (f"client={smoke.page_config['clientId']} "
                f"domain={smoke.page_config['cognitoDomain']} "
                f"group={smoke.page_config.get('reviewerGroup')} "
                f"adminCatalogPrefix={smoke.page_config.get('adminCatalogPrefix')}")

    smoke.run("Public: review page loads (200 HTML + config)", check_page)

    def check_unauth(path):
        status, _h, _t, _d = api(base, "GET", path)
        require(status == 401, f"expected 401, got {status}")
        return "401"

    smoke.run("Public: unauthenticated app catalog is protected (401)",
              lambda: check_unauth("/api/v1/ir/manufacturers"))
    smoke.run("Public: unauthenticated /submissions is protected (401)",
              lambda: check_unauth("/api/v1/ir/submissions"))

    def check_preflight(path):
        status, headers, _text = http_call(
            "OPTIONS", base + path,
            headers={"Origin": args.origin, "Access-Control-Request-Method": "GET",
                     "Access-Control-Request-Headers": "authorization,content-type"})
        lower = {k.lower(): v for k, v in headers.items()}
        require(status in (200, 204), f"HTTP {status}")
        require(lower.get("access-control-allow-origin") == args.origin,
                f"ACAO={lower.get('access-control-allow-origin')}")
        require("GET" in lower.get("access-control-allow-methods", ""), "methods missing")
        return f"{status} {lower.get('access-control-allow-origin')}"

    smoke.run("CORS preflight /submissions", lambda: check_preflight("/api/v1/ir/submissions"))
    smoke.run("CORS preflight /admin/manufacturers",
              lambda: check_preflight("/api/v1/ir/admin/manufacturers"))

    # ── reviewer/admin checks ─────────────────────────────────────────────
    skip_admin = None if admin_token else "no reviewer/admin token (set QA_ADMIN_ACCESS_TOKEN)"
    smoke.run("Reviewer: GET /admin/manufacturers",
              lambda: f"{len(ok_data(base, 'GET', '/api/v1/ir/admin/manufacturers?limit=5', admin_token).get('manufacturers', []))} found",
              skip=skip_admin)
    smoke.run("Reviewer: GET /admin/buttons",
              lambda: f"{len(ok_data(base, 'GET', '/api/v1/ir/admin/buttons?device_type=101&limit=5', admin_token).get('buttons', []))} buttons",
              skip=skip_admin)

    def check_submissions():
        data = ok_data(base, "GET", "/api/v1/ir/submissions?status=PENDING&limit=5", admin_token)
        require(isinstance(data.get("submissions"), list), "no submissions list")
        return f"{len(data['submissions'])} pending"

    smoke.run("Reviewer: GET /submissions (pending list)", check_submissions, skip=skip_admin)
    smoke.run("Reviewer: GET /stats",
              lambda: "ok" if isinstance(ok_data(base, "GET", "/api/v1/ir/stats?view=overview&range=7d", admin_token), dict) else "bad data",
              skip=skip_admin)

    def check_negative(method, path, token, body=None):
        status, _h, _t, _d = api(base, method, path, token=token, body=body)
        require(status in (401, 403), f"expected 401/403, got {status}")
        return str(status)

    smoke.run("Negative: admin token rejected on app catalog route",
              lambda: check_negative("GET", "/api/v1/ir/manufacturers?limit=5", admin_token),
              skip=skip_admin)
    smoke.run("Negative: admin token rejected on /codes/learn",
              lambda: check_negative("POST", "/api/v1/ir/codes/learn", admin_token, body={}),
              skip=skip_admin)

    # ── app checks (self-seeding flow) ────────────────────────────────────
    skip_app = None if app_token else "no app-pool token (set QA_APP_ACCESS_TOKEN)"
    state = {"model": f"IR-SMOKE-{int(time.time())}", "sid": None}

    smoke.run("App: GET /manufacturers",
              lambda: f"{len(ok_data(base, 'GET', '/api/v1/ir/manufacturers?limit=50', app_token).get('manufacturers', []))} found",
              skip=skip_app)
    smoke.run("App: GET /device-types (six types)",
              lambda: f"{len(ok_data(base, 'GET', '/api/v1/ir/device-types', app_token).get('device_types', []))} types",
              skip=skip_app)

    def check_buttons():
        data = ok_data(base, "GET", "/api/v1/ir/buttons?device_type=101&limit=10", app_token)
        require(isinstance(data.get("buttons"), list) and data["buttons"], "no buttons")
        token = data.get("next_token")
        if token:
            nxt = ok_data(base, "GET", f"/api/v1/ir/buttons?device_type=101&limit=10&next_token={urllib.parse.quote(token)}", app_token)
            require(isinstance(nxt.get("buttons"), list), "page 2 failed")
        return f"{len(data['buttons'])} on page 1" + (" + page 2" if token else "")

    smoke.run("App: GET /buttons (and next page)", check_buttons, skip=skip_app)

    def check_learn():
        data = learn(base, app_token, args.manufacturer, state["model"], 35, "E0E040BF", args.device_id)
        require(data.get("submission_id"), "no submission_id")
        require(data.get("button_name") == "TV_POWER" and data.get("button_id") == 35,
                f"unexpected button {data.get('button_name')}/{data.get('button_id')}")
        state["sid"] = data["submission_id"]
        return f"submission {state['sid'][:8]}..."

    smoke.run("App: POST /codes/learn (202 PENDING)", check_learn, skip=skip_app)
    skip_sid = skip_app or (None if state["sid"] else "no submission")
    smoke.run("Reviewer: GET /submissions/{id}",
              lambda: ok_data(base, "GET", f"/api/v1/ir/submissions/{state['sid']}", admin_token).get("review_status", "?"),
              skip=(skip_sid or skip_admin))
    smoke.run("Reviewer: POST /submissions/{id}/approve",
              lambda: ok_data(base, "POST", f"/api/v1/ir/submissions/{state['sid']}/approve", admin_token,
                              body={"note": "qa smoke"}).get("master_action", "ok"),
              skip=(skip_sid or skip_admin))

    def resolve_manufacturer():
        data = ok_data(base, "GET", "/api/v1/ir/manufacturers?device_type=101&limit=200", app_token)
        found = next((m for m in data.get("manufacturers", [])
                      if str(m.get("name", "")).upper() == args.manufacturer.upper()), None)
        require(found and found.get("id") is not None,
                f"manufacturer {args.manufacturer} not found after approval")
        smoke.manufacturer_id = found["id"]
        return f"id={smoke.manufacturer_id}"

    smoke.run("App: resolve manufacturer id (after approval)", resolve_manufacturer,
              skip=(skip_app or skip_admin))
    mid = smoke.manufacturer_id
    skip_mid = skip_app or (None if mid else "manufacturer id unresolved")

    smoke.run("App: GET /device-types?manufacturer=id",
              lambda: f"{len(ok_data(base, 'GET', f'/api/v1/ir/device-types?manufacturer={mid}', app_token).get('device_types', []))} types",
              skip=skip_mid)

    def check_models():
        models = ok_data(base, "GET", f"/api/v1/ir/models?manufacturer={mid}&device_type=101", app_token).get("models", [])
        require(state["model"] in models, f"{state['model']} not in models")
        return f"{len(models)} models"

    smoke.run("App: GET /models includes smoke model", check_models, skip=skip_mid)

    def check_codes():
        codes = ok_data(base, "GET", f"/api/v1/ir/codes?manufacturer={mid}&device_type=101&model_number={state['model']}", app_token).get("codes", [])
        require(codes and codes[0].get("button_name") == "TV_POWER", "approved code missing")
        require("legacy_code" not in codes[0] and int(codes[0].get("button_id")) == 35,
                "button_id/legacy_code issue")
        return f"{len(codes)} code(s)"

    smoke.run("App: GET /codes returns approved code", check_codes, skip=skip_mid)
    smoke.run("App: POST /codes/download",
              lambda: f"{len(ok_data(base, 'POST', '/api/v1/ir/codes/download', app_token, body={'manufacturer': mid, 'device_type': TV, 'model_number': state['model']}).get('codes', []))} code(s)",
              skip=skip_mid)
    smoke.run("App: POST /codes/download after_button_id=0",
              lambda: "200" if ok_data(base, "POST", "/api/v1/ir/codes/download", app_token,
                                       body={"manufacturer": mid, "device_type": TV,
                                             "model_number": state["model"], "after_button_id": 0}) else "bad",
              skip=skip_mid)

    # reject flow
    state["rej_model"] = state["model"] + "-REJ"
    state["rej_sid"] = None

    def check_learn_rej():
        data = learn(base, app_token, args.manufacturer, state["rej_model"], 39, "E0E0D02F", args.device_id)
        state["rej_sid"] = data.get("submission_id")
        require(state["rej_sid"], "no rejection submission id")
        return "submitted"

    smoke.run("App: learn for reject flow (202)", check_learn_rej, skip=skip_app)
    smoke.run("Reviewer: POST /submissions/{id}/reject",
              lambda: ok_data(base, "POST", f"/api/v1/ir/submissions/{state['rej_sid']}/reject", admin_token,
                              body={"reason": "qa smoke reject"}).get("review_status", "REJECTED"),
              skip=(skip_app or skip_admin))

    # bulk flow
    state["bulk"] = {}

    def check_bulk_learn(tag, button_id, data_hex):
        model = f"{state['model']}-BULK-{tag}"
        data = learn(base, app_token, args.manufacturer, model, button_id, data_hex, args.device_id)
        state["bulk"][tag] = data.get("submission_id")
        require(state["bulk"][tag], f"no submission id for bulk {tag}")
        return "submitted"

    smoke.run("App: learn for bulk approve (202)",
              lambda: check_bulk_learn("approve", 35, "E0E0C03E"), skip=skip_app)
    smoke.run("App: learn for bulk reject (202)",
              lambda: check_bulk_learn("reject", 39, "E0E0D02F"), skip=skip_app)

    def check_bulk(action, tag):
        body = {"action": action, "submission_ids": [state["bulk"][tag]]}
        body["note" if action == "approve" else "reason"] = "qa smoke bulk"
        data = ok_data(base, "POST", "/api/v1/ir/submissions/bulk", admin_token, body=body)
        require(data.get("action") == action and data.get("succeeded") == 1,
                f"bulk result {data}")
        return f"requested={data.get('requested')} succeeded={data.get('succeeded')}"

    smoke.run("Reviewer: POST /submissions/bulk approve",
              lambda: check_bulk("approve", "approve"), skip=(skip_app or skip_admin))
    smoke.run("Reviewer: POST /submissions/bulk reject",
              lambda: check_bulk("reject", "reject"), skip=(skip_app or skip_admin))

    # negative app-role checks
    smoke.run("Negative: app token rejected on review list",
              lambda: check_negative("GET", "/api/v1/ir/submissions", app_token),
              skip=skip_app)
    smoke.run("Negative: app token rejected on /admin/manufacturers",
              lambda: check_negative("GET", "/api/v1/ir/admin/manufacturers", app_token),
              skip=skip_app)

    # validation error
    def check_bad_device_type():
        status, _h, _t, _d = api(base, "GET", "/api/v1/ir/buttons?device_type=106", token=app_token)
        require(status == 400, f"expected 400, got {status}")
        return "400"

    smoke.run("Validation: unsupported device_type -> 400", check_bad_device_type, skip=skip_app)

    # platform mirror
    def check_platform():
        status, _h, _t, _d = api(args.platform_base, "GET", "/api/v1/ir/manufacturers")
        require(status == 401, f"unauth expected 401 got {status}")
        data = ok_data(args.platform_base, "GET", "/api/v1/ir/manufacturers?limit=5", app_token)
        require(isinstance(data.get("manufacturers"), list), "no manufacturers")
        return "unauth 401; authenticated 200"

    smoke.run("Platform mirror: GET /api/v1/ir/manufacturers", check_platform, skip=skip_app)

    failures = smoke.summary()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
