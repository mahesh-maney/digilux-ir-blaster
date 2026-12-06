#!/usr/bin/env python3
"""Local API harness — run the real IR Lambdas behind real HTTP.

    ./.venv/bin/python tools/local_api.py                 # plain responses
    ./.venv/bin/python tools/local_api.py --encrypt       # JWE enforced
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
REST  (the mobile app, a signed-in person; read only)
      GET /api/v1/ir/{manufacturers,device-types,models,buttons,codes}
      Identity: X-Local-Sub (any value = a signed-in user). No groups.

MQTT  (controllers; learn + bulk download)
      POST /local/mqtt/controllers/{controllerId}/ir/{learn|codes}/request
      The body is the MQTT message. The harness builds the event the IoT rule
      would produce and runs the real device Lambda, including the check that
      the sending certificate belongs to the controller in the topic.
      X-Local-Certificate picks which registered controller's certificate
      "sends" (default: the one in the path) — use it to see spoofing refused.
      Response: HTTP status = the reply's status; body = the reply's envelope;
      X-Mqtt-Topic = the response topic. HTTP 202 + {"published": false} means
      the device Lambda dropped the message without replying.

      Registered controllers: demo-controller (has an encryption key) and
      other-controller (no key).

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

TABLES = {
    "codes": [("catalog_key", "HASH"), ("sk", "RANGE")],
    "conflicts": [("conflict_id", "HASH")],
    "audit": [("record_type", "HASH"), ("sk", "RANGE")],
    "idem": [("pk", "HASH"), ("sk", "RANGE")],
    "rate": [("pk", "HASH"), ("sk", "RANGE")],
    "buttons": [("button_id", "HASH")],
}

ROUTES = {
    ("GET", "/api/v1/ir/manufacturers"): "catalog",
    ("GET", "/api/v1/ir/device-types"): "catalog",
    ("GET", "/api/v1/ir/models"): "catalog",
    ("GET", "/api/v1/ir/buttons"): "catalog",
    ("GET", "/api/v1/ir/codes"): "codes",
}
MQTT_PREFIX = "/local/mqtt/"
CONTROLLERS = ("demo-controller", "other-controller")
ACCOUNT_ID = "123456789012"  # moto's default account


def configure(args):
    os.environ.update({
        "AWS_DEFAULT_REGION": args.region,
        "AWS_ACCESS_KEY_ID": "local",
        "AWS_SECRET_ACCESS_KEY": "local",
        "AWS_ACCOUNT_ID": ACCOUNT_ID,
        "CONTROLLER_THING_TYPES": "digilux-network-controller",
        "CODES_TABLE": "codes",
        "BUTTONS_TABLE": "buttons",
        "CONFLICTS_TABLE": "conflicts",
        "AUDIT_TABLE": "audit",
        "IDEMPOTENCY_TABLE": "idem",
        "RATE_LIMIT_TABLE": "rate",
        "SUBSCRIPTIONS_TABLE": "subs",
        "LOG_LEVEL": args.log_level,
        "LOG_DEBUG_SAMPLE": "0",
        "RESPONSE_ENCRYPTION": "enforce" if args.encrypt else "off",
        "ENCRYPTION_KEY_SECRET": "digilux-ir-encryption",
        "ENCRYPTION_KEY_CACHE_SECONDS": "60",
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


def seed(resource, client, *, encrypt, verify):
    for name, keys in TABLES.items():
        client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a, _ in keys],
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
    if encrypt:
        secrets.create_secret(
            Name="digilux-ir-encryption",
            SecretString=json.dumps({"keys": {
                "CTRL-demo-controller": {
                    "key": base64.urlsafe_b64encode(b"k" * 32).decode()}}}))

    # Controllers are always registered: the device Lambda always proves the
    # sending certificate. --verify additionally turns on the registry and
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


def boto3_client(service):
    import boto3
    return boto3.client(service, region_name=os.environ["AWS_DEFAULT_REGION"])


def client_secrets():
    return boto3_client("secretsmanager")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    modules = {}
    device = None
    certificates = {}

    def log_message(self, fmt, *args):  # quieter default logging
        if os.environ.get("LOCAL_API_VERBOSE") == "1":
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _mqtt(self, path):
        # /local/mqtt/controllers/{id}/ir/{op}/request
        parts = path[len(MQTT_PREFIX):].split("/")
        if len(parts) != 5 or parts[0] != "controllers" or parts[2] != "ir" \
                or parts[4] != "request":
            self._write(404, {"success": False, "code": "IR_RESOURCE_NOT_FOUND",
                              "message": "Use /local/mqtt/controllers/{id}/ir/{op}/request"})
            return
        controller_id, operation = parts[1], parts[3]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        sender = self.headers.get("X-Local-Certificate", controller_id)
        principal = self.certificates.get(sender, sender)
        event = {"payload_b64": base64.b64encode(raw).decode(),
                 "controller_id": controller_id, "operation": operation,
                 "principal": principal, "client_id": sender, "received_at": 0}

        from moto.iotdata.models import iotdata_backends
        sink = iotdata_backends[ACCOUNT_ID][os.environ["AWS_DEFAULT_REGION"]].published_payloads
        before = len(sink)
        try:
            outcome = self.device.handler(event, None)
        except Exception:  # noqa: BLE001 - surface the traceback locally
            self._write(500, {"success": False, "code": "LOCAL_HARNESS_ERROR",
                              "message": traceback.format_exc()})
            return
        if len(sink) == before:
            self._write(202, {"published": False, **outcome})
            return
        topic, payload = sink[-1]
        message = json.loads(payload)
        self._write(message["status"], message["response"],
                    extra_headers={"X-Mqtt-Topic": topic,
                                   "X-Mqtt-Request-Id": message["request_id"],
                                   "X-Mqtt-Bytes": str(len(payload))})

    def _dispatch(self, method):
        parsed = urlparse(self.path)
        if method == "POST" and parsed.path.startswith(MQTT_PREFIX):
            self._mqtt(parsed.path)
            return
        module_name = ROUTES.get((method, parsed.path))
        if module_name is None:
            # Drain the body first: on a keep-alive connection unread bytes
            # would be parsed as the next request and corrupt the stream.
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self._write(404, {"success": False, "code": "IR_RESOURCE_NOT_FOUND",
                              "message": f"No route for {method} {parsed.path}"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else None

        headers = {k: v for k, v in self.headers.items()}
        # A signed-in app user. IR reads no groups or custom claims.
        sub = self.headers.get("X-Local-Sub", "demo-user")
        claims = {"sub": sub, "cognito:username": sub}
        event = {
            "httpMethod": method,
            "path": parsed.path,
            "resource": parsed.path,
            "headers": headers,
            "queryStringParameters": {k: v[0] for k, v in parse_qs(parsed.query).items()},
            "body": body,
            "isBase64Encoded": False,
            "requestContext": {"requestId": str(uuid.uuid4()),
                               "authorizer": {"claims": claims}},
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
    parser.add_argument("--encrypt", action="store_true",
                        help="enforce JWE response encryption")
    parser.add_argument("--verify", action="store_true",
                        help="enable IoT + subscription controller verification")
    parser.add_argument("--rate-limit", action="store_true",
                        help="enable the token-bucket limiter")
    parser.add_argument("--log-level", default="WARN")
    args = parser.parse_args()

    configure(args)

    from moto import mock_aws

    mock = mock_aws()
    mock.start()

    import boto3
    resource = boto3.resource("dynamodb", region_name=args.region)
    certificates = seed(resource, boto3.client("dynamodb", region_name=args.region),
                        encrypt=args.encrypt, verify=args.verify)

    # Import AFTER the environment and the mock are in place: handler modules
    # read configuration and build clients at import time.
    import catalog.handler as catalog_h
    import codes.handler as codes_h
    import device.handler as device_h

    # moto serves the IoT data plane on its default endpoint only.
    device_h._iot_data = boto3.client("iot-data", region_name=args.region)
    Handler.modules = {"catalog": catalog_h.handler, "codes": codes_h.handler}
    Handler.device = device_h
    Handler.certificates = certificates

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    # flush=True: when redirected to a file stdout is block-buffered, and an
    # empty log looks like a failed start.
    print(f"IR API listening on http://127.0.0.1:{args.port}", flush=True)
    print(f"  encryption : {'enforce' if args.encrypt else 'off'}", flush=True)
    print(f"  verify     : {args.verify}", flush=True)
    print(f"  rate limit : {args.rate_limit}", flush=True)
    print("  REST       : GET /api/v1/ir/...   (X-Local-Sub = signed-in user)", flush=True)
    print("  MQTT       : POST /local/mqtt/controllers/{id}/ir/{learn|codes}/request", flush=True)
    print(f"  controllers: {', '.join(CONTROLLERS)}  (X-Local-Certificate to spoof)", flush=True)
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
