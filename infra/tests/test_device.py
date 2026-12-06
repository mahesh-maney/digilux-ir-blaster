"""Controller MQTT entry point (device/handler.py), end to end against moto.

Run: ./.venv/bin/python tests/test_device.py

Drives the Lambda with the exact event the IoT rule produces:

    SELECT encode(*, 'base64') AS payload_b64, topic(2) AS controller_id,
           topic(4) AS operation, principal() AS principal, ...

and reads what it publishes back from moto's IoT data plane. Covers:
  - identity: certificate must be attached to the thing named in the topic;
    spoofed, unknown, non-certificate and malformed senders get NO reply
  - registry: inactive certificate / lapsed subscription are refused (with reply)
  - learn over MQTT: insert 201, idempotent replay, conflict 409
  - download over MQTT: chunked to the message budget with a cursor, complete
  - malformed input and unknown operations are answered on the sender's topic
  - a forged payload field cannot override the rule's controller_id/principal
"""
import base64
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_REGION="ap-south-1",
    AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t", AWS_ACCOUNT_ID="123456789012",
    CODES_TABLE="codes", BUTTONS_TABLE="buttons", CONFLICTS_TABLE="conflicts",
    AUDIT_TABLE="audit", IDEMPOTENCY_TABLE="idem", RATE_LIMIT_TABLE="rate",
    SUBSCRIPTIONS_TABLE="subs", CONTROLLER_THING_TYPES="digilux-network-controller",
    CERT_CACHE_SECONDS="0", LOG_LEVEL="ERROR", RESPONSE_ENCRYPTION="off",
    RATE_LIMIT_ENABLED="false", AUDIT_ENABLED="true", VERIFY_CONTROLLER="true",
    # Small budget so a modest code set must be split into several messages.
    MQTT_MAX_RESPONSE_BYTES="9000",
)

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402
from moto.iotdata.models import iotdata_backends  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {extra}")


def rule_event(controller_id, operation, payload, principal):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return {"payload_b64": base64.b64encode(raw).decode(),
            "controller_id": controller_id, "operation": operation,
            "principal": principal, "client_id": controller_id,
            "received_at": 1}


def published():
    return iotdata_backends["123456789012"]["ap-south-1"].published_payloads


def last_reply():
    topic, raw = published()[-1]
    return topic, json.loads(raw)


LEARN = {"manufacturer": "Sony", "device_type": "TV", "model_number": "Bravia",
         "button_id": "POWER_ON",
         "button_code": {"format": "DECODED", "protocol": "SAMSUNG32",
                         "frequency_hz": 38000, "bit_length": 32, "data": "e0e040bf"}}

with mock_aws():
    ddb = boto3.client("dynamodb", region_name="ap-south-1")
    for name, keys in (
        ("codes", [("catalog_key", "HASH"), ("sk", "RANGE")]),
        ("conflicts", [("conflict_id", "HASH")]),
        ("audit", [("record_type", "HASH"), ("sk", "RANGE")]),
        ("idem", [("pk", "HASH"), ("sk", "RANGE")]),
        ("rate", [("pk", "HASH"), ("sk", "RANGE")]),
        ("buttons", [("button_id", "HASH")]),
        ("subs", [("controllerId", "HASH")]),
    ):
        ddb.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a, _ in keys],
            BillingMode="PAY_PER_REQUEST",
        )
    res = boto3.resource("dynamodb", region_name="ap-south-1")

    from ir_shared.button_dictionary import seed_records

    with res.Table("buttons").batch_writer() as bw:
        for record in seed_records(1):
            bw.put_item(Item=record)
    res.Table("buttons").put_item(Item={"button_id": "~DICTIONARY~", "applied_version": 1})

    # Two registered controllers, each with its own certificate and policy.
    iot = boto3.client("iot", region_name="ap-south-1")
    iot.create_thing_type(thingTypeName="digilux-network-controller")
    iot.create_policy(policyName="ctrl", policyDocument='{"Version":"2012-10-17","Statement":[]}')
    certs = {}
    for thing in ("ctrl-a", "ctrl-b"):
        iot.create_thing(thingName=thing, thingTypeName="digilux-network-controller")
        cert = iot.create_keys_and_certificate(setAsActive=True)
        iot.attach_thing_principal(thingName=thing, principal=cert["certificateArn"])
        iot.attach_policy(policyName="ctrl", target=cert["certificateArn"])
        certs[thing] = cert["certificateId"]
        res.Table("subs").put_item(Item={"controllerId": thing, "status": "ACTIVE",
                                         "subscriptionExpiresAt": "2099-01-01T00:00:00Z"})
    orphan = iot.create_keys_and_certificate(setAsActive=True)["certificateId"]

    import device.handler as device

    device._iot = iot
    # moto serves the IoT data plane only on its default endpoint; production
    # resolves the account's ATS endpoint via iot:DescribeEndpoint instead.
    device._iot_data = boto3.client("iot-data", region_name="ap-south-1")
    check("production endpoint lookup resolves an ATS address",
          "ats" in iot.describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"])

    # ══ identity: no reply unless the certificate owns the topic ═════════
    cases = [
        ("certificate of another controller", "ctrl-a", certs["ctrl-b"]),
        ("certificate attached to no thing", "ctrl-a", orphan),
        ("IAM / console sender (not a certificate)", "ctrl-a",
         "AIDAEXAMPLEUSER:console-session"),
        ("empty principal", "ctrl-a", ""),
        ("malformed controller id in topic", "ctrl a/../x", certs["ctrl-a"]),
        ("unknown certificate id", "ctrl-a", "f" * 64),
    ]
    for label, topic_ctrl, principal in cases:
        before = len(published())
        out = device.handler(rule_event(topic_ctrl, "learn",
                                        {"request_id": "spoof-0001", **LEARN}, principal), None)
        check(f"rejected: {label}", out.get("published") is False, out)
        check(f"no reply published: {label}", len(published()) == before)
    audits = res.Table("audit").scan()["Items"]
    check("rejections are audited as SECURITY",
          sum(1 for a in audits if a.get("outcome") == "IDENTITY_REJECTED") == len(cases),
          len(audits))
    check("spoofed learn wrote nothing",
          res.Table("codes").scan()["Count"] == 0)

    # ══ learn over MQTT ═══════════════════════════════════════════════════
    out = device.handler(rule_event("ctrl-a", "learn",
                                    {"request_id": "learn-0001", **LEARN}, certs["ctrl-a"]), None)
    topic, reply = last_reply()
    check("learn: reply on the sender's own topic",
          topic == "controllers/ctrl-a/ir/learn/response", topic)
    check("learn: inserted -> 201", reply["status"] == 201, reply)
    check("learn: reply echoes request_id", reply["request_id"] == "learn-0001", reply)
    check("learn: response envelope is the REST envelope",
          reply["response"]["code"] == "IR_CODE_INSERTED"
          and reply["response"]["data"]["operation_id"] == 1, reply)
    learned_by = [i for i in res.Table("codes").scan()["Items"] if i.get("button_id") == "POWER_ON"]
    check("learn: code attributed to the proven controller",
          learned_by and learned_by[0].get("first_learned_by") == "ctrl-a",
          learned_by)

    device.handler(rule_event("ctrl-a", "learn",
                              {"request_id": "learn-0001", **LEARN}, certs["ctrl-a"]), None)
    _, reply = last_reply()
    check("learn: MQTT redelivery replays the stored 201", reply["status"] == 201, reply)
    check("learn: replay did not duplicate the code",
          len([i for i in res.Table("codes").scan()["Items"]
               if i.get("button_id") == "POWER_ON"]) == 1)

    conflicting = {**LEARN, "button_code": {**LEARN["button_code"], "data": "e0e0807f"}}
    device.handler(rule_event("ctrl-b", "learn",
                              {"request_id": "learn-0002", **conflicting}, certs["ctrl-b"]), None)
    topic, reply = last_reply()
    check("conflict: reply goes to the second controller",
          topic == "controllers/ctrl-b/ir/learn/response", topic)
    check("conflict: 409 RED", reply["status"] == 409
          and reply["response"]["error"]["details"]["severity"] == "RED", reply)

    # A payload field cannot override what the rule derived from the session.
    device.handler(rule_event("ctrl-b", "learn",
                              {"request_id": "learn-0003", "controller_id": "ctrl-a",
                               "principal": certs["ctrl-a"], **LEARN}, certs["ctrl-b"]), None)
    topic, reply = last_reply()
    check("forged payload identity is ignored",
          topic == "controllers/ctrl-b/ir/learn/response", topic)

    # ══ registry checks still apply ══════════════════════════════════════
    res.Table("subs").put_item(Item={"controllerId": "ctrl-b", "status": "EXPIRED"})
    device.handler(rule_event("ctrl-b", "learn",
                              {"request_id": "learn-0004", **LEARN}, certs["ctrl-b"]), None)
    _, reply = last_reply()
    check("lapsed subscription -> refused with a reply",
          reply["status"] in (401, 403), reply)
    res.Table("subs").put_item(Item={"controllerId": "ctrl-b", "status": "ACTIVE",
                                     "subscriptionExpiresAt": "2099-01-01T00:00:00Z"})

    iot.update_certificate(certificateId=certs["ctrl-b"], newStatus="INACTIVE")
    device.handler(rule_event("ctrl-b", "learn",
                              {"request_id": "learn-0005", **LEARN}, certs["ctrl-b"]), None)
    _, reply = last_reply()
    check("inactive certificate -> refused", reply["status"] in (401, 403), reply)
    iot.update_certificate(certificateId=certs["ctrl-b"], newStatus="ACTIVE")

    # ══ input errors are answered on the sender's topic ══════════════════
    device.handler(rule_event("ctrl-a", "learn", b"not json", certs["ctrl-a"]), None)
    topic, reply = last_reply()
    check("non-JSON message -> 400 reply", reply["status"] == 400
          and topic == "controllers/ctrl-a/ir/learn/response", (topic, reply))
    device.handler(rule_event("ctrl-a", "learn", {**LEARN}, certs["ctrl-a"]), None)
    _, reply = last_reply()
    check("missing request_id -> 400", reply["status"] == 400
          and reply["response"]["error"]["details"]["field"] == "request_id", reply)
    device.handler(rule_event("ctrl-a", "reboot", {"request_id": "op-000001"},
                              certs["ctrl-a"]), None)
    topic, reply = last_reply()
    check("unknown operation -> 404 on that operation's topic",
          reply["status"] == 404 and topic == "controllers/ctrl-a/ir/reboot/response",
          (topic, reply))
    device.handler(rule_event("ctrl-a", "learn",
                              {"request_id": "learn-0006", **LEARN, "button_id": "NOPE_X"},
                              certs["ctrl-a"]), None)
    _, reply = last_reply()
    check("invalid button -> 4xx reply", 400 <= reply["status"] < 500, reply)

    # ══ download over MQTT: chunked with a cursor ════════════════════════
    import ir_shared.ir_code as ir_code  # noqa: F401  (validates RAW shape)

    raw = {"format": "RAW", "frequency_hz": 38000, "timing_unit": "us",
           "starts_with": "MARK"}
    learned = 0
    for i, button in enumerate(("VOLUME_UP", "VOLUME_DOWN", "MUTE_TOGGLE", "OK", "BACK",
                                "HOME", "MENU", "NAV_UP", "NAV_DOWN", "NAV_LEFT",
                                "NAV_RIGHT", "EXIT", "INPUT_SOURCE", "PLAY", "PAUSE")):
        # Distinct timings per button (well outside the jitter tolerance).
        code = {**raw, "data": [9000, 4500] + [560, 1690 + 100 * i] * 30}
        device.handler(rule_event("ctrl-a", "learn",
                                  {"request_id": f"bulk-{i:06d}", **LEARN,
                                   "button_id": button, "button_code": code},
                                  certs["ctrl-a"]), None)
        learned += last_reply()[1]["status"] == 201
    check("bulk learn inserted 15 RAW codes", learned == 15, learned)

    query = {"manufacturer": "Sony", "device_type": "TV", "model_number": "Bravia"}
    cursor, chunks, received, sizes = None, 0, [], []
    while True:
        body = {"request_id": f"dl-{chunks:08d}", **query}
        if cursor is not None:
            body["after_operation_id"] = cursor
        device.handler(rule_event("ctrl-a", "codes", body, certs["ctrl-a"]), None)
        topic, raw_reply = published()[-1]
        sizes.append(len(raw_reply))
        reply = json.loads(raw_reply)
        data = reply["response"]["data"]
        chunks += 1
        received += data["codes"]
        if data["complete"] or chunks > 20:
            break
        cursor = data["next_after_operation_id"]
    check("download reply topic", topic == "controllers/ctrl-a/ir/codes/response", topic)
    check("download needed several chunks at a 9 KB budget", chunks > 1, chunks)
    check("every chunk fits the configured budget", max(sizes) <= 9000, sizes)
    check("all 16 codes received exactly once",
          len(received) == 16 and len({c["button_id"] for c in received}) == 16,
          len(received))
    check("codes arrive in operation_id order",
          [c["operation_id"] for c in received]
          == sorted(c["operation_id"] for c in received))
    check("total_codes reported on every chunk", data["total_codes"] == 16, data)

    device.handler(rule_event("ctrl-a", "codes",
                              {"request_id": "dl-missing", "manufacturer": "Nobody",
                               "device_type": "TV", "model_number": "X"},
                              certs["ctrl-a"]), None)
    _, reply = last_reply()
    check("download of unknown model -> 404", reply["status"] == 404, reply)

    device.handler(rule_event("ctrl-a", "codes",
                              {"request_id": "dl-badcursor", **query,
                               "after_operation_id": "abc"}, certs["ctrl-a"]), None)
    _, reply = last_reply()
    check("non-integer cursor -> 400", reply["status"] == 400, reply)

    # ══ encrypted download: chunks still fit after JWE expansion ═════════
    import ir_shared.config as cfg
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = b"K" * 32
    boto3.client("secretsmanager", region_name="ap-south-1").create_secret(
        Name="enc", SecretString=json.dumps({"keys": {"CTRL-ctrl-a": {
            "key": base64.urlsafe_b64encode(key).decode()}}}))
    os.environ["ENCRYPTION_KEY_SECRET"] = "enc"
    cfg.RESPONSE_ENCRYPTION = "enforce"

    def b64d(text):
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))

    cursor, chunks, received, sizes, encrypted_ok = None, 0, [], [], True
    while chunks < 30:
        body = {"request_id": f"dle-{chunks:07d}", **query}
        if cursor is not None:
            body["after_operation_id"] = cursor
        device.handler(rule_event("ctrl-a", "codes", body, certs["ctrl-a"]), None)
        _, raw_reply = published()[-1]
        sizes.append(len(raw_reply))
        envelope = json.loads(raw_reply)["response"]
        encrypted_ok &= envelope.get("format") == "JWE_COMPACT"
        prot, _, iv, ct, tag = envelope["payload"].split(".")
        plain = json.loads(AESGCM(key).decrypt(b64d(iv), b64d(ct) + b64d(tag), prot.encode()))
        data = plain["data"]
        received += data["codes"]
        chunks += 1
        if data["complete"]:
            break
        cursor = data["next_after_operation_id"]
    check("encrypted: every chunk is a JWE envelope", encrypted_ok)
    check("encrypted: every chunk fits the budget after expansion",
          max(sizes) <= 9000, sizes)
    check("encrypted: needs more chunks than plaintext", chunks > 1, chunks)
    check("encrypted: all 16 codes decrypt and arrive once",
          len(received) == 16 and len({c["button_id"] for c in received}) == 16,
          len(received))

    # ctrl-b has no key: enforce mode refuses rather than sending plaintext.
    device.handler(rule_event("ctrl-b", "codes", {"request_id": "dle-nokey-1", **query},
                              certs["ctrl-b"]), None)
    _, reply = last_reply()
    check("encrypted: controller without a key gets no plaintext codes",
          "codes" not in json.dumps(reply["response"]), reply["response"])
    cfg.RESPONSE_ENCRYPTION = "off"

    # ══ oversized reply is replaced, never truncated ═════════════════════
    original_limit = device.MQTT_MESSAGE_LIMIT
    device.MQTT_MESSAGE_LIMIT = 300
    device.handler(rule_event("ctrl-a", "codes", {"request_id": "dl-toolarge", **query},
                              certs["ctrl-a"]), None)
    _, reply = last_reply()
    check("reply over the MQTT limit becomes an explicit 413",
          reply["status"] == 413
          and reply["response"]["code"] == "PAYLOAD_TOO_LARGE", reply)
    device.MQTT_MESSAGE_LIMIT = original_limit

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
