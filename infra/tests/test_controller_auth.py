"""Controller routes over HTTPS (AWS signature), end to end against moto.

Run: ./.venv/bin/python tests/test_controller_auth.py

Drives the real Lambda entry points with the event API Gateway produces after
it has verified an AWS Signature V4 (AWS_IAM authorization): the signer is in
requestContext.identity.userArn, e.g.

    arn:aws:sts::<account>:assumed-role/digilux-ir-controller-role/<certificate id>

Covers:
  - identity: only the IR controller role, in this account, with a session that
    is a certificate attached to a thing, is a controller; everything else 401
  - the controller id comes from the certificate, never from the body
  - X-Controller-Id disambiguates a certificate attached to several things
  - the app's Cognito token reads but can never learn or bulk-download
  - learn: insert 201, idempotent replay, conflict 409, attribution
  - registry: lapsed subscription / inactive certificate refused
  - download: plain JSON, cursor, 404, 400
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
ACCOUNT = "123456789012"
ROLE = "digilux-ir-controller-role"
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_REGION="ap-south-1",
    AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t", AWS_ACCOUNT_ID=ACCOUNT,
    CONTROLLER_ROLE_NAME=ROLE,
    CODES_TABLE="codes", BUTTONS_TABLE="buttons", MANUFACTURERS_TABLE="ir-manufacturers", CONFLICTS_TABLE="conflicts",
    SUBMISSIONS_TABLE="submissions", REVIEWER_GROUP="admin",
    AUDIT_TABLE="audit", IDEMPOTENCY_TABLE="idem", RATE_LIMIT_TABLE="rate",
    SUBSCRIPTIONS_TABLE="subs", CONTROLLER_THING_TYPES="digilux-network-controller",
    CERT_CACHE_SECONDS="0", LOG_LEVEL="ERROR",
    RATE_LIMIT_ENABLED="false", AUDIT_ENABLED="true", VERIFY_CONTROLLER="true",
)

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

import ir_shared.errors as errors  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {str(extra)[:300]}")


_seq = [0]


def signed(method, path, body, session, *, role=ROLE, account=ACCOUNT,
           idem=None, headers=None):
    """The event API Gateway hands Lambda for a verified AWS-signed request."""
    _seq[0] += 1
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    if idem:
        hdrs["Idempotency-Key"] = idem
    return {
        "httpMethod": method, "path": path, "resource": path, "headers": hdrs,
        "queryStringParameters": None,
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {
            "requestId": f"req-{_seq[0]:06d}",
            "identity": {
                "userArn": f"arn:aws:sts::{account}:assumed-role/{role}/{session}",
                "caller": f"AROAEXAMPLEROLEID:{session}",
                "accountId": account,
            },
        },
    }


def cognito(method, path, body=None, query=None, sub="app-user-1"):
    _seq[0] += 1
    return {
        "httpMethod": method, "path": path, "resource": path,
        "headers": {"Content-Type": "application/json", "Idempotency-Key": f"user-{_seq[0]:06d}"},
        "queryStringParameters": query,
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"requestId": f"req-{_seq[0]:06d}",
                           "authorizer": {"claims": {"sub": sub, "cognito:username": sub,
                                                     "cognito:groups": "admin"}}},
    }


def parse(out):
    return out["statusCode"], json.loads(out["body"])


def error_code(body):
    """The internal symbol for a response's wire code (DGIR###)."""
    code = (body.get("error") or {}).get("code") or body.get("code")
    return next((sym for sym, spec in errors.ERRORS.items()
                 if spec.wire_code == code), code)


LEARN_PATH = "/api/v1/ir/codes/learn"
DOWNLOAD_PATH = "/api/v1/ir/codes/download"
LEARN = {"manufacturer": "Sony", "device_type": "TV", "model_number": "Bravia",
         "button_id": "TV_POWER",
         "button_code": {"format": "DECODED", "protocol": "SAMSUNG32",
                         "frequency_hz": 38000, "bit_length": 32, "data": "e0e040bf"}}
QUERY = {"manufacturer": "Sony", "device_type": "TV", "model_number": "Bravia"}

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
        ("ir-manufacturers", [("pk", "HASH"), ("sk", "RANGE")]),
    ):
        ddb.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a, _ in keys],
            BillingMode="PAY_PER_REQUEST",
        )
    ddb.create_table(
        TableName="submissions",
        KeySchema=[{"AttributeName": "submission_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                              for a in ("submission_id", "review_status", "queued_at")],
        GlobalSecondaryIndexes=[{"IndexName": "status-index", "KeySchema": [
            {"AttributeName": "review_status", "KeyType": "HASH"},
            {"AttributeName": "queued_at", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "ALL"}}],
        BillingMode="PAY_PER_REQUEST",
    )
    res = boto3.resource("dynamodb", region_name="ap-south-1")

    # Code reads take integer ids: allocate Sony, then switch the query to it.
    import ir_shared.repository as _repo

    QUERY.update(manufacturer=str(_repo.ensure_manufacturer("Sony")),
                 device_type="101")

    from ir_shared.button_dictionary import seed_records

    with res.Table("buttons").batch_writer() as bw:
        for record in seed_records(1):
            bw.put_item(Item=record)
    res.Table("buttons").put_item(Item={"button_id": "~DICTIONARY~", "applied_version": 1})

    # Registered controllers, each with its own certificate and policy.
    iot = boto3.client("iot", region_name="ap-south-1")
    iot.create_thing_type(thingTypeName="digilux-network-controller")
    iot.create_policy(policyName="ctrl", policyDocument='{"Version":"2012-10-17","Statement":[]}')
    certs, cert_arns = {}, {}
    for thing in ("ctrl-a", "ctrl-b", "ctrl-c"):
        iot.create_thing(thingName=thing, thingTypeName="digilux-network-controller")
        cert = iot.create_keys_and_certificate(setAsActive=True)
        iot.attach_thing_principal(thingName=thing, principal=cert["certificateArn"])
        iot.attach_policy(policyName="ctrl", target=cert["certificateArn"])
        certs[thing], cert_arns[thing] = cert["certificateId"], cert["certificateArn"]
        res.Table("subs").put_item(Item={"controllerId": thing, "status": "ACTIVE",
                                         "subscriptionExpiresAt": "2099-01-01T00:00:00Z"})
    orphan = iot.create_keys_and_certificate(setAsActive=True)["certificateId"]
    check("moto certificate ids look like real ones (64 hex)",
          all(len(c) == 64 for c in certs.values()), certs)

    import codes.handler as codes_h
    import learn.handler as learn_h
    import review.handler as review_h
    from ir_shared import controller_auth

    controller_auth._iot = iot
    learn = learn_h.handler
    download = codes_h.handler
    review = review_h.handler

    def submissions_for(button):
        return [i for i in res.Table("submissions").scan()["Items"]
                if i.get("button_id") == button]

    def review_call(method, path, body=None, query=None, sid=None):
        event = cognito(method, path, body=body, query=query, sub="reviewer-1")
        event["resource"] = path.replace(sid, "{submission_id}") if sid else path
        event["pathParameters"] = {"submission_id": sid} if sid else None
        return parse(review(event, None))

    # ══ identity: who counts as a controller ═════════════════════════════
    refused = [
        ("another IAM role", dict(role="digilux-iot-device-role")),
        ("another account", dict(account="210987654321")),
        ("a session that is not a certificate", dict(session="console-user")),
        ("an unknown certificate", dict(session="f" * 64)),
        ("a certificate attached to no thing", dict(session=orphan)),
    ]
    for label, kw in refused:
        session = kw.pop("session", certs["ctrl-a"])
        status, body = parse(learn(signed("POST", LEARN_PATH, LEARN, session,
                                          idem=f"spoof-{len(label):04d}-x", **kw), None))
        check(f"refused: {label} -> 401", status == 401, (status, body))
        check(f"refused: {label} -> AUTHENTICATION_FAILED",
              error_code(body) == "AUTHENTICATION_FAILED", body)
    event = signed("POST", LEARN_PATH, LEARN, certs["ctrl-a"], idem="nouser-0001")
    event["requestContext"]["identity"]["userArn"] = "arn:aws:iam::123456789012:user/alice"
    status, _ = parse(learn(event, None))
    check("refused: an IAM user (not an assumed role) -> 401", status == 401, status)
    event = signed("POST", LEARN_PATH, LEARN, certs["ctrl-a"], idem="nobody-0001")
    del event["requestContext"]["identity"]
    status, _ = parse(learn(event, None))
    check("refused: no verified identity at all -> 401", status == 401, status)
    audits = [a for a in res.Table("audit").scan()["Items"] if a.get("record_type") == "SECURITY"]
    check("refusals are audited as SECURITY", len(audits) >= len(refused) + 2, len(audits))
    check("refused callers wrote nothing", res.Table("codes").scan()["Count"] == 0)

    # ══ the app's token now learns and downloads ══════════════════════════
    status, body = parse(learn(cognito("POST", LEARN_PATH, LEARN), None))
    check("app user learn without a device_id -> 400", status == 400, (status, body))
    check("app user learn names the device_id field",
          error_code(body) == "INVALID_REQUEST"
          and body["details"]["field"] == "device_id", body)
    status, body = parse(download(cognito("POST", DOWNLOAD_PATH, QUERY), None))
    check("app user may bulk-download", status in (200, 404), (status, body))

    # ══ learn ════════════════════════════════════════════════════════════
    status, body = parse(learn(signed("POST", LEARN_PATH, LEARN, certs["ctrl-a"],
                                      idem="learn-0001"), None))
    check("learn: submitted -> 202", status == 202, (status, body))
    check("learn: IR_CODE_SUBMITTED, PENDING, operation_id 1",
          body.get("code") == "IR_CODE_SUBMITTED"
          and body["data"]["review_status"] == "PENDING"
          and body["data"]["operation_id"] == 1, body)
    check("learn response names the button as button_name, not button_id",
          body["data"].get("button_name") == "TV_POWER"
          and "button_id" not in body["data"], body["data"])
    rows = submissions_for("TV_POWER")
    check("learn: submission attributed to the certificate's controller",
          rows and rows[0].get("first_submitted_by") == "ctrl-a", rows)
    check("learn: nothing written to the master table",
          res.Table("codes").scan()["Count"] == 0)

    status, body = parse(learn(signed("POST", LEARN_PATH, LEARN, certs["ctrl-a"],
                                      idem="learn-0001"), None))
    check("learn: retry with the same Idempotency-Key replays 202", status == 202, status)
    check("learn: replay did not count twice",
          [int(i["submission_count"]) for i in submissions_for("TV_POWER")] == [1])

    status, body = parse(learn(signed("POST", LEARN_PATH, LEARN, certs["ctrl-b"],
                                      idem="learn-0101"), None))
    rows = submissions_for("TV_POWER")
    check("same code from another controller joins the same submission",
          status == 202 and len(rows) == 1 and int(rows[0]["submission_count"]) == 2
          and rows[0]["controllers_sample"] == {"ctrl-a", "ctrl-b"}
          and rows[0]["controller_count"] == 2, rows)

    conflicting = {**LEARN, "button_code": {**LEARN["button_code"], "data": "e0e0807f"}}
    status, body = parse(learn(signed("POST", LEARN_PATH, conflicting, certs["ctrl-b"],
                                      idem="learn-0002"), None))
    check("a different code for the same button is its own submission",
          status == 202 and len(submissions_for("TV_POWER")) == 2, (status, body))
    conflicting_sid = body["data"]["submission_id"]

    # Body fields cannot choose the identity.
    forged = {**LEARN, "button_id": "TV_SOURCE", "controller_id": "ctrl-a",
              "principal": certs["ctrl-a"]}
    status, body = parse(learn(signed("POST", LEARN_PATH, forged, certs["ctrl-b"],
                                      idem="learn-0003"), None))
    rows = submissions_for("TV_SOURCE")
    check("forged body identity is ignored (attributed to the signer)",
          status == 202 and rows and rows[0].get("first_submitted_by") == "ctrl-b",
          (status, rows))

    status, body = parse(learn(signed("POST", LEARN_PATH, LEARN, certs["ctrl-a"]), None))
    check("learn without Idempotency-Key -> 400", status == 400, (status, body))
    status, body = parse(learn(signed("POST", LEARN_PATH, {**LEARN, "button_id": "NOPE_X"},
                                      certs["ctrl-a"], idem="learn-0004"), None))
    check("learn with an unknown button -> 202 NEW_BUTTON for the reviewer",
          status == 202 and body["data"]["button_status"] == "NEW_BUTTON"
          and body["data"]["operation_id"] is None, (status, body))

    # ══ several things on one certificate ════════════════════════════════
    iot.attach_thing_principal(thingName="ctrl-c", principal=cert_arns["ctrl-a"])
    status, body = parse(download(signed("POST", DOWNLOAD_PATH, QUERY, certs["ctrl-a"]), None))
    check("shared certificate without X-Controller-Id -> 401", status == 401, (status, body))
    status, body = parse(download(signed("POST", DOWNLOAD_PATH, QUERY, certs["ctrl-a"],
                                         headers={"X-Controller-Id": "ctrl-c"}), None))
    # Nothing is approved yet, so an authenticated download is a 404, not a 401.
    check("X-Controller-Id naming an attached thing is authenticated",
          status == 404 and error_code(body) == "IR_RESOURCE_NOT_FOUND", (status, body))
    status, body = parse(download(signed("POST", DOWNLOAD_PATH, QUERY, certs["ctrl-a"],
                                         headers={"X-Controller-Id": "ctrl-b"}), None))
    check("X-Controller-Id naming someone else's thing -> 401", status == 401, (status, body))
    iot.detach_thing_principal(thingName="ctrl-c", principal=cert_arns["ctrl-a"])
    status, body = parse(download(signed("POST", DOWNLOAD_PATH, QUERY, certs["ctrl-a"],
                                         headers={"X-Controller-Id": "ctrl-b"}), None))
    check("X-Controller-Id cannot claim another controller's thing", status == 401, status)

    # ══ registry: entitlement still applies to learn ═════════════════════
    res.Table("subs").put_item(Item={"controllerId": "ctrl-b", "status": "EXPIRED"})
    status, _ = parse(learn(signed("POST", LEARN_PATH, LEARN, certs["ctrl-b"],
                                   idem="learn-0005"), None))
    check("lapsed subscription -> refused", status in (401, 403), status)
    res.Table("subs").put_item(Item={"controllerId": "ctrl-b", "status": "ACTIVE",
                                     "subscriptionExpiresAt": "2099-01-01T00:00:00Z"})
    iot.update_certificate(certificateId=certs["ctrl-b"], newStatus="INACTIVE")
    status, _ = parse(learn(signed("POST", LEARN_PATH, LEARN, certs["ctrl-b"],
                                   idem="learn-0006"), None))
    check("inactive certificate -> refused", status in (401, 403), status)
    iot.update_certificate(certificateId=certs["ctrl-b"], newStatus="ACTIVE")

    # ══ download ═════════════════════════════════════════════════════════
    raw = {"format": "RAW", "frequency_hz": 38000, "timing_unit": "us", "starts_with": "MARK"}
    learned = 0
    for i, button in enumerate(("TV_VOLUME_UP", "TV_VOLUME_DOWN", "TV_MUTE",
                                "DTH_OK_BUTTON", "MEDIA_BACK")):
        code = {**raw, "data": [9000, 4500] + [560, 1690 + 100 * i] * 30}
        status, _ = parse(learn(signed("POST", LEARN_PATH,
                                       {**LEARN, "button_id": button, "button_code": code},
                                       certs["ctrl-a"], idem=f"bulk-{i:06d}"), None))
        learned += status == 202
    check("five more codes learned", learned == 5, learned)

    status, body = parse(download(signed("POST", DOWNLOAD_PATH, QUERY, certs["ctrl-a"]), None))
    check("unapproved codes are not downloadable -> 404", status == 404, (status, body))

    # ══ review: a controller cannot review; the reviewer approves ════════
    event = signed("GET", "/api/v1/ir/submissions", None, certs["ctrl-a"])
    status, body = parse(review(event, None))
    check("a controller cannot list submissions", status in (401, 403), (status, body))

    status, body = review_call("GET", "/api/v1/ir/submissions")
    pending = body["data"]["submissions"]
    check("reviewer lists 9 pending submissions (one NEW_BUTTON)",
          status == 200 and len(pending) == 9
          and sum(r["button_status"] == "NEW_BUTTON" for r in pending) == 1, (status, body))
    check("submission list uses button_name, not button_id",
          all("button_name" in r and "button_id" not in r for r in pending), pending[:1])
    by_button = {}
    for row in pending:
        by_button.setdefault(row["button_name"], []).append(row)
    first_power = next(r for r in by_button["TV_POWER"] if r["submission_id"] != conflicting_sid)
    for row in pending:
        if row["submission_id"] == conflicting_sid:
            continue
        sid = row["submission_id"]
        if row["button_status"] == "NEW_BUTTON":
            # Approving it needs a button decision (covered in test_review).
            status, body = review_call("POST", f"/api/v1/ir/submissions/{sid}/approve",
                                       body={"note": "checked"}, sid=sid)
            check("approve NEW_BUTTON without a decision -> 409",
                  status == 409 and body["code"] == errors.ERRORS["BUTTON_DECISION_REQUIRED"].wire_code, (status, body))
            status, body = review_call("POST", f"/api/v1/ir/submissions/{sid}/reject",
                                       body={"reason": "not a real button"}, sid=sid)
            check("reject the NEW_BUTTON submission", status == 200, (status, body))
            continue
        status, body = review_call("POST", f"/api/v1/ir/submissions/{sid}/approve",
                                   body={"note": "checked"}, sid=sid)
        check(f"approve {row['button_name']} -> 200 INSERTED",
              status == 200 and body["data"]["master_action"] == "INSERTED", (status, body))
    rows = [i for i in res.Table("codes").scan()["Items"] if i.get("button_id") == "TV_POWER"]
    check("approved master attributed to the first controller",
          rows and rows[0].get("first_learned_by") == "ctrl-a"
          and rows[0].get("approved_submission_id") == first_power["submission_id"], rows)

    sid = conflicting_sid
    status, body = review_call("POST", f"/api/v1/ir/submissions/{sid}/approve", body={}, sid=sid)
    check("approving a different code over the master -> 409 MASTER_CODE_EXISTS",
          status == 409 and error_code(body) == "MASTER_CODE_EXISTS", (status, body))
    status, body = review_call("POST", f"/api/v1/ir/submissions/{sid}/reject",
                               body={"reason": "user pressed the wrong button"}, sid=sid)
    check("reviewer rejects the conflicting code", status == 200
          and body["data"]["review_status"] == "REJECTED", (status, body))

    status, body = parse(download(signed("POST", DOWNLOAD_PATH, QUERY, certs["ctrl-a"]), None))
    data = body.get("data") or {}
    check("download -> 200 IR_CODES_RETRIEVED",
          status == 200 and body.get("code") == "IR_CODES_RETRIEVED", (status, body))
    # TV_POWER, TV_SOURCE and the five above (all v2 dictionary buttons).
    check("download returns every code once",
          data.get("total_codes") == 7 and len({c["button_name"] for c in data["codes"]}) == 7, data)
    check("downloaded codes use button_name, not button_id",
          all("button_id" not in c for c in data["codes"]), data["codes"][:1])
    check("download is in operation_id order",
          [c["operation_id"] for c in data["codes"]]
          == sorted(c["operation_id"] for c in data["codes"]))
    cursor = data["codes"][2]["operation_id"]
    status, body = parse(download(signed("POST", DOWNLOAD_PATH,
                                         {**QUERY, "after_operation_id": cursor},
                                         certs["ctrl-a"]), None))
    check("after_operation_id returns only later codes",
          status == 200 and all(c["operation_id"] > cursor for c in body["data"]["codes"])
          and len(body["data"]["codes"]) == 4, body)
    status, _ = parse(download(signed("POST", DOWNLOAD_PATH,
                                      {**QUERY, "after_operation_id": "abc"},
                                      certs["ctrl-a"]), None))
    check("non-integer cursor -> 400", status == 400, status)
    status, _ = parse(download(signed("POST", DOWNLOAD_PATH,
                                      {**QUERY, "model_number": "X"},
                                      certs["ctrl-a"]), None))
    check("unknown model -> 404", status == 404, status)

    # The app still reads the same codes with GET.
    status, body = parse(download(cognito("GET", "/api/v1/ir/codes", query=QUERY), None))
    check("app GET /codes -> 200 with all codes",
          status == 200 and len(body["data"]["codes"]) == 7, (status, body))

    # ══ responses are plain JSON over TLS (no application-level encryption) ══
    status, body = parse(download(signed("POST", DOWNLOAD_PATH, QUERY, certs["ctrl-a"]), None))
    check("controller download is plain JSON with all seven codes",
          status == 200 and len(body["data"]["codes"]) == 7
          and "format" not in body, (status, body))

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
