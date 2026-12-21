#!/usr/bin/env python3
"""Local API harness — run the real IR Lambdas behind real HTTP.

    ./.venv/bin/python tools/local_api.py                 # plain responses
    ./.venv/bin/python tools/local_api.py --verify        # controller checks on
    ./.venv/bin/python tools/local_api.py --rate-limit    # token bucket on

What this is
------------
The handler modules in `lambda/` are wrapped by `middleware.handle(...)` and
already speak API Gateway's event/response shapes. This server converts an HTTP
request into that event, calls the *same* handler the deployed Lambda would run,
and writes the response back.

DynamoDB, SNS, Secrets Manager and IoT are provided by moto, in-process. That
matters: four defects this project has had were caused by code that looked
correct under a hand-written stub but that the real service rejects
(standard-topic FIFO parameters, transaction condition semantics, delete
preconditions, table key shape). moto enforces those.

Two kinds of caller, as in production
-------------------------------------
App (a signed-in person; Cognito; read only)
      GET  /api/v1/ir/{manufacturers,device-types,models,buttons,codes}
      Identity: X-Local-Sub (any value = a signed-in user).

Reviewer (a signed-in person in the reviewer group, "admin")
      GET  /api/v1/ir/submissions[/{submission_id}]
      POST /api/v1/ir/submissions/{submission_id}/approve | /reject
      Identity: X-Local-Sub plus X-Local-Groups: admin (the token's
      cognito:groups claim). Without the group the Lambda answers 403.

Controller (AWS signature from certificate-issued credentials; read + learn)
      POST /api/v1/ir/codes/learn
      POST /api/v1/ir/codes/download
      Identity: X-Local-Certificate names the registered controller whose
      certificate "signed" (demo-controller, other-controller). The harness
      builds the requestContext.identity API Gateway would pass after verifying
      the signature, and the real Lambda then proves the certificate maps to a
      controller. Any other value is used verbatim as the session name (to see
      a non-certificate signer refused); X-Local-Role overrides the role name
      (to see another IAM role refused). No X-Local-Certificate = unsigned,
      which API Gateway itself refuses with 403.

      Registered controllers: demo-controller and other-controller.

What this is NOT
----------------
- Not API Gateway: routing, throttling and the Cognito authorizer are
  simulated. A local pass does not prove gateway configuration is right.
- Not a substitute for a deploy: cold starts, IAM, VPC and packaging are not
  exercised. It is the layer between unit tests and `cdk deploy`.
"""
import argparse
import base64
import json
import os
import sys
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
sys.path.insert(0, ROOT)

TABLES = {
    "codes": [("catalog_key", "HASH"), ("sk", "RANGE")],
    "conflicts": [("conflict_id", "HASH")],
    "audit": [("record_type", "HASH"), ("sk", "RANGE")],
    "idem": [("pk", "HASH"), ("sk", "RANGE")],
    "rate": [("pk", "HASH"), ("sk", "RANGE")],
    "buttons": [("button_id", "HASH")],
    "manufacturers": [("pk", "HASH"), ("sk", "RANGE")],
}

# (method, path) -> (module, authorizer)
ROUTES = {
    ("GET", "/api/v1/ir/manufacturers"): ("catalog", "cognito"),
    ("GET", "/api/v1/ir/device-types"): ("catalog", "cognito"),
    ("GET", "/api/v1/ir/models"): ("catalog", "cognito"),
    ("GET", "/api/v1/ir/buttons"): ("catalog", "cognito"),
    ("GET", "/api/v1/ir/codes"): ("codes", "cognito"),
    ("POST", "/api/v1/ir/codes/download"): ("codes", "iam"),
    ("POST", "/api/v1/ir/codes/learn"): ("learn", "iam"),
    ("GET", "/api/v1/ir/submissions"): ("review", "cognito"),
    ("GET", "/api/v1/ir/submissions/{submission_id}"): ("review", "cognito"),
    ("POST", "/api/v1/ir/submissions/{submission_id}/approve"): ("review", "cognito"),
    ("POST", "/api/v1/ir/submissions/{submission_id}/reject"): ("review", "cognito"),
    ("POST", "/api/v1/ir/submissions/bulk"): ("review", "cognito"),
}


def match_route(method, path):
    """(module, authorizer, resource, path parameters) or None."""
    parts = path.rstrip("/").split("/")
    for (route_method, resource), target in ROUTES.items():
        template = resource.split("/")
        if route_method != method or len(template) != len(parts):
            continue
        params = {}
        for want, got in zip(template, parts):
            if want.startswith("{") and want.endswith("}"):
                params[want[1:-1]] = got
            elif want != got:
                break
        else:
            return (*target, resource, params or None)
    return None
CONTROLLERS = ("demo-controller", "other-controller")
ACCOUNT_ID = "123456789012"  # moto's default account
CONTROLLER_ROLE = "digilux-ir-controller-role"


def configure(args):
    os.environ.update({
        "AWS_DEFAULT_REGION": args.region,
        "AWS_ACCESS_KEY_ID": "local",
        "AWS_SECRET_ACCESS_KEY": "local",
        "AWS_ACCOUNT_ID": ACCOUNT_ID,
        "CONTROLLER_ROLE_NAME": CONTROLLER_ROLE,
        "CONTROLLER_THING_TYPES": "digilux-network-controller",
        "CODES_TABLE": "codes",
        "BUTTONS_TABLE": "buttons",
        "MANUFACTURERS_TABLE": "manufacturers",
        "CONFLICTS_TABLE": "conflicts",
        "AUDIT_TABLE": "audit",
        "IDEMPOTENCY_TABLE": "idem",
        "RATE_LIMIT_TABLE": "rate",
        "SUBSCRIPTIONS_TABLE": "subs",
        "SUBMISSIONS_TABLE": "submissions",
        "REVIEWER_GROUP": "admin",
        # Read-only viewers, matched on the local sign-in name (X-Local-Sub).
        "REVIEW_VIEWERS": ",".join(args.review_viewer),
        "SUBMISSION_RETENTION_DAYS": json.dumps({"REJECTED": 90}),
        "LOG_LEVEL": args.log_level,
        "LOG_DEBUG_SAMPLE": "0",
        "PAGINATION_SECRET": "digilux-ir-pagination",
        "PAGINATION_KEY_ID": "k1",
        "VERIFY_CONTROLLER": str(args.verify).lower(),
        "RATE_LIMIT_ENABLED": str(args.rate_limit).lower(),
        "RATE_LIMIT_AGGREGATE": "40",
        "RATE_LIMIT_FAIL_CLOSED": "true",
        "AUDIT_ENABLED": "true",
        "ALERTS_TOPIC_ARN": "arn:aws:sns:local:1:ir-alerts",
        "ALERT_CAP_PER_MINUTE": "30",
        "ALERT_CLAIM_LEASE_SECONDS": "120",
        "IR_PAGE_DEFAULT": "50",
        "IR_PAGE_MAX": "200",
    })


def seed(resource, client, *, verify):
    for name, keys in TABLES.items():
        client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a, _ in keys],
            BillingMode="PAY_PER_REQUEST",
        )
    client.create_table(
        TableName="submissions",
        KeySchema=[{"AttributeName": "submission_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                              for a in ("submission_id", "review_status", "queued_at",
                                        "user_id", "catalog_key")],
        GlobalSecondaryIndexes=[
            {"IndexName": "status-index", "KeySchema": [
                {"AttributeName": "review_status", "KeyType": "HASH"},
                {"AttributeName": "queued_at", "KeyType": "RANGE"}],
             "Projection": {"ProjectionType": "ALL"}},
            {"IndexName": "user-index", "KeySchema": [
                {"AttributeName": "user_id", "KeyType": "HASH"},
                {"AttributeName": "catalog_key", "KeyType": "RANGE"}],
             "Projection": {"ProjectionType": "ALL"}},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    # The platform's subscription table is read, not owned.
    client.create_table(
        TableName="subs",
        KeySchema=[{"AttributeName": "controllerId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "controllerId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )

    import ir_shared.button_dictionary as bdict
    buttons = resource.Table("buttons")
    for record in bdict.seed_records(1):
        buttons.put_item(Item=record)
    buttons.put_item(Item={"button_id": "~DICTIONARY~", "applied_version": 1})

    secrets = client_secrets()
    secrets.create_secret(
        Name="digilux-ir-pagination",
        SecretString=json.dumps({"k1": base64.urlsafe_b64encode(b"p" * 32).decode()}),
    )

    # Controllers are always registered: the controller routes always prove
    # the signing certificate. --verify additionally turns on the registry and
    # subscription checks (VERIFY_CONTROLLER).
    iot = boto3_client("iot")
    iot.create_thing_type(thingTypeName="digilux-network-controller")
    iot.create_policy(policyName="local-policy",
                      policyDocument='{"Version":"2012-10-17","Statement":[]}')
    certificates = {}
    for name in CONTROLLERS:
        resource.Table("subs").put_item(Item={
            "controllerId": name, "status": "ACTIVE",
            "subscriptionExpiresAt": "2099-01-01T00:00:00Z"})
        iot.create_thing(thingName=name, thingTypeName="digilux-network-controller")
        cert = iot.create_keys_and_certificate(setAsActive=True)
        iot.attach_thing_principal(thingName=name, principal=cert["certificateArn"])
        iot.attach_policy(policyName="local-policy", target=cert["certificateArn"])
        certificates[name] = cert["certificateId"]
    return certificates


def seed_demo(handlers, certificates, count):
    """Create `count` pending submissions through the real learn and review
    handlers, so the review page has something to show: a spread of
    manufacturers and device types, repeat submissions, a few approved master
    codes, and some submissions that differ from their master."""
    import random

    rng = random.Random(7)
    catalog = [("Samsung", "TV"), ("LG", "TV"), ("Sony", "TV"), ("Panasonic", "TV"),
               ("Daikin", "AC"), ("Voltas", "AC"), ("Blue Star", "AC"),
               ("Xiaomi", "DTH"), ("Tata Play", "DTH"), ("Philips", "TV")]
    buttons = ["TV_POWER", "TV_VOLUME_UP", "TV_VOLUME_DOWN", "TV_MUTE", "TV_SOURCE",
               "TV_CHANNEL_UP", "TV_OK_BUTTON", "TV_BACK", "TV_HOME", "TV_MENU"]

    def event(method, path, resource, params, body, context):
        return {"httpMethod": method, "path": path, "resource": resource,
                "pathParameters": params, "headers": {"Content-Type": "application/json",
                                                      "Idempotency-Key": "demo-" + uuid.uuid4().hex},
                "queryStringParameters": None, "body": json.dumps(body),
                "isBase64Encoded": False,
                "requestContext": {"requestId": str(uuid.uuid4()), **context}}

    def controller(name):
        session = certificates[name]
        return {"identity": {
            "userArn": f"arn:aws:sts::{ACCOUNT_ID}:assumed-role/{CONTROLLER_ROLE}/{session}",
            "caller": f"AROALOCALEXAMPLE:{session}", "accountId": ACCOUNT_ID}}

    reviewer = {"authorizer": {"claims": {"sub": "demo-reviewer", "cognito:username": "demo-reviewer",
                                          "cognito:groups": "admin"}}}

    def learn(mfr, dev, model, button, data, who):
        body = {"manufacturer": mfr, "device_type": dev, "model_number": model,
                "button_id": button,
                "button_code": {"format": "DECODED", "protocol": "NEC", "frequency_hz": 38000,
                                "bit_length": 32, "data": data}}
        out = handlers["learn"](event("POST", "/api/v1/ir/codes/learn", "/api/v1/ir/codes/learn",
                                      None, body, controller(who)), None)
        return json.loads(out["body"]).get("data") or {}

    def approve(sid):
        path = f"/api/v1/ir/submissions/{sid}/approve"
        handlers["review"](event("POST", path, "/api/v1/ir/submissions/{submission_id}/approve",
                                 {"submission_id": sid}, {"note": "demo"}, reviewer), None)

    made = []
    while len(made) < count:
        mfr, dev = rng.choice(catalog)
        model = f"{mfr[:2].upper()}-{rng.randint(100, 999)}"
        for button in rng.sample(buttons, rng.randint(2, 5)):
            data = f"{rng.getrandbits(32):08X}"
            who = rng.choice(CONTROLLERS)
            made.append((mfr, dev, model, button, data, learn(mfr, dev, model, button, data, who)))
            for _ in range(rng.choice([0, 0, 0, 1, 3])):   # repeats raise submission_count
                learn(mfr, dev, model, button, data, rng.choice(CONTROLLERS))
            if len(made) >= count:
                break
    # Approve a few, then learn a different code for them: "differs from master".
    for mfr, dev, model, button, data, result in made[:max(1, count // 8)]:
        approve(result["submission_id"])
        learn(mfr, dev, model, button, f"{rng.getrandbits(32):08X}", "other-controller")


def boto3_client(service):
    import boto3
    return boto3.client(service, region_name=os.environ["AWS_DEFAULT_REGION"])


def client_secrets():
    return boto3_client("secretsmanager")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    modules = {}
    certificates = {}

    def log_message(self, fmt, *args):  # quieter default logging
        if os.environ.get("LOCAL_API_VERBOSE") == "1":
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _identity_context(self, authorizer):
        """What API Gateway would hand Lambda after its authorizer passed."""
        if authorizer == "cognito":
            # A signed-in app user. The only group IR reads is the reviewer
            # group, passed here as X-Local-Groups (comma-separated).
            sub = self.headers.get("X-Local-Sub", "demo-user")
            claims = {"sub": sub, "cognito:username": sub}
            if self.headers.get("X-Local-Groups"):
                claims["cognito:groups"] = self.headers["X-Local-Groups"]
            return {"authorizer": {"claims": claims}}
        signer = self.headers.get("X-Local-Certificate")
        if not signer:
            return None  # unsigned: API Gateway refuses before Lambda runs
        session = self.certificates.get(signer, signer)
        role = self.headers.get("X-Local-Role", CONTROLLER_ROLE)
        return {"identity": {
            "userArn": f"arn:aws:sts::{ACCOUNT_ID}:assumed-role/{role}/{session}",
            "caller": f"AROALOCALEXAMPLE:{session}",
            "accountId": ACCOUNT_ID}}

    def _review_page(self):
        """GET /review: the review web page, signing in as X-Local-Sub."""
        from review_ui.render import logo_data_uri, render
        with open(os.path.join(ROOT, "config", "dev.json")) as fh:
            dev = json.load(fh)
        html, csp = render({"authMode": "local", "region": "local",
                            "clientId": "", "reviewerGroup": "admin",
                            "logo": logo_data_uri(dev.get("reviewUiLogoFile")),
                            "logoAlt": dev.get("reviewUiLogoAlt", "Digilux")})
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy", csp)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _dispatch(self, method):
        parsed = urlparse(self.path)
        if method == "GET" and parsed.path.rstrip("/") == "/review":
            self._review_page()
            return
        length = int(self.headers.get("Content-Length") or 0)
        # Always drain the body: on a keep-alive connection unread bytes would
        # be parsed as the next request and corrupt the stream.
        body = self.rfile.read(length).decode("utf-8") if length else None

        route = match_route(method, parsed.path)
        if route is None:
            self._write(403, {"message": "Missing Authentication Token"})
            return
        module_name, authorizer, resource, path_params = route
        context = self._identity_context(authorizer)
        if context is None:
            self._write(403, {"message": "Missing Authentication Token"})
            return

        event = {
            "httpMethod": method,
            "path": parsed.path,
            "resource": resource,
            "pathParameters": path_params,
            "headers": {k: v for k, v in self.headers.items()},
            "queryStringParameters": {k: v[0] for k, v in parse_qs(parsed.query).items()},
            "body": body,
            "isBase64Encoded": False,
            "requestContext": {"requestId": str(uuid.uuid4()), **context},
        }

        try:
            result = self.modules[module_name](event, None)
        except Exception:  # noqa: BLE001 - surface the traceback locally
            self._write(500, {"success": False, "code": "LOCAL_HARNESS_ERROR",
                              "message": traceback.format_exc()})
            return

        status = result.get("statusCode", 500)
        payload = result.get("body") or ""
        self._write(status, None, raw=payload,
                    extra_headers=result.get("headers") or {})

    def _write(self, status, obj, raw=None, extra_headers=None):
        payload = raw if raw is not None else json.dumps(obj)
        data = payload.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (extra_headers or {}).items():
            if key.lower() not in ("content-type", "content-length"):
                self.send_header(key, str(value))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--region", default="ap-south-1")
    parser.add_argument("--verify", action="store_true",
                        help="enable IoT + subscription controller verification")
    parser.add_argument("--rate-limit", action="store_true",
                        help="enable the token-bucket limiter")
    parser.add_argument("--demo-submissions", type=int, default=0, metavar="N",
                        help="seed about N pending submissions for the review page")
    parser.add_argument("--review-viewer", action="append", default=[], metavar="NAME",
                        help="a local sign-in name that may view the review page "
                             "read-only (repeatable); sign in with Groups empty")
    parser.add_argument("--log-level", default="WARN")
    args = parser.parse_args()

    configure(args)

    from moto import mock_aws

    mock = mock_aws()
    mock.start()

    import boto3
    resource = boto3.resource("dynamodb", region_name=args.region)
    certificates = seed(resource, boto3.client("dynamodb", region_name=args.region),
                        verify=args.verify)

    # Import AFTER the environment and the mock are in place: handler modules
    # read configuration and build clients at import time.
    import catalog.handler as catalog_h
    import codes.handler as codes_h
    import learn.handler as learn_h
    import review.handler as review_h

    Handler.modules = {"catalog": catalog_h.handler, "codes": codes_h.handler,
                       "learn": learn_h.handler, "review": review_h.handler}
    Handler.certificates = certificates
    if args.demo_submissions:
        seed_demo(Handler.modules, certificates, args.demo_submissions)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    # flush=True: when redirected to a file stdout is block-buffered, and an
    # empty log looks like a failed start.
    print(f"IR API listening on http://127.0.0.1:{args.port}", flush=True)
    print(f"  verify     : {args.verify}", flush=True)
    print(f"  rate limit : {args.rate_limit}", flush=True)
    print("  app        : GET  /api/v1/ir/...            (X-Local-Sub = signed-in user)", flush=True)
    print("  controller : POST /api/v1/ir/codes/learn     (X-Local-Certificate = signer)", flush=True)
    print("               POST /api/v1/ir/codes/download", flush=True)
    print("  reviewer   : GET/POST /api/v1/ir/submissions... (X-Local-Groups: admin)", flush=True)
    print(f"  review page: http://127.0.0.1:{args.port}/review", flush=True)
    print(f"  controllers: {', '.join(CONTROLLERS)}", flush=True)
    print("  Ctrl-C to stop\n", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
        mock.stop()


if __name__ == "__main__":
    main()
