"""Review of learned codes: submissions, reviewer authorization, approve/reject.

Run: ./.venv/bin/python tests/test_review.py
DynamoDB is moto. Learned codes are recorded through submissions.record — the
function learn calls — and reviewed through the deployed review handler.
"""
import contextlib
import importlib
import io
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_REGION="ap-south-1",
    AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
    CODES_TABLE="codes", BUTTONS_TABLE="buttons", MANUFACTURERS_TABLE="manufacturers", CONFLICTS_TABLE="conflicts",
    SUBMISSIONS_TABLE="submissions", AUDIT_TABLE="audit", IDEMPOTENCY_TABLE="idem",
    RATE_LIMIT_TABLE="rate", LOG_LEVEL="ERROR",
    RATE_LIMIT_ENABLED="false", AUDIT_ENABLED="true", VERIFY_CONTROLLER="false",
    PAGINATION_SECRET="pag", PAGINATION_KEY_ID="k1", REVIEWER_GROUP="admin",
    SUBMISSION_RETENTION_DAYS=json.dumps({"REJECTED": 90}),
)

import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from moto import mock_aws  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {str(extra)[:400]}")


def code(data, fmt="DECODED"):
    return {"format": fmt, "protocol": "NEC", "frequency_hz": 38000,
            "bit_length": 32, "data": data}


def event(method, path, *, groups="admin", sub="reviewer-1", body=None, query=None,
          sid=None, email="reviewer@example.com"):
    claims = {"sub": sub, "cognito:username": sub, "email": email}
    if groups is not None:
        claims["cognito:groups"] = groups
    return {
        "httpMethod": method, "path": path,
        "resource": path.replace(sid, "{submission_id}") if sid else path,
        "pathParameters": {"submission_id": sid} if sid else None,
        "headers": {"Content-Type": "application/json"},
        "queryStringParameters": query,
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"requestId": f"req-{time.time_ns()}",
                           "authorizer": {"claims": claims}},
    }


with mock_aws():
    client = boto3.client("dynamodb", region_name="ap-south-1")
    for name, keys in (
        ("codes", [("catalog_key", "HASH"), ("sk", "RANGE")]),
        ("audit", [("record_type", "HASH"), ("sk", "RANGE")]),
        ("idem", [("pk", "HASH"), ("sk", "RANGE")]),
        ("rate", [("pk", "HASH"), ("sk", "RANGE")]),
        ("manufacturers", [("pk", "HASH"), ("sk", "RANGE")]),
        ("buttons", [("button_id", "HASH")]),
    ):
        client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a, _ in keys],
            BillingMode="PAY_PER_REQUEST")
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
        BillingMode="PAY_PER_REQUEST")
    res = boto3.resource("dynamodb", region_name="ap-south-1")
    from ir_shared.button_dictionary import seed_records
    with res.Table("buttons").batch_writer() as bw:
        for rec in seed_records(1):
            bw.put_item(Item=rec)
        # The review tests use MUTE as a plain TV button.
        bw.put_item(Item={"button_id": "MUTE", "operation_id": 9001, "display_name": "Mute",
                          "category": "TV", "applicable_device_types": ["TV"],
                          "is_active": True})

    import ir_shared.audit as audit
    import ir_shared.errors as errors
    import ir_shared.pagination as pagination
    import ir_shared.repository as repo
    import ir_shared.submissions as subs
    import ir_shared.validators as validators

    for mod in (audit, pagination, repo, subs):
        importlib.reload(mod)
    pagination._load_key = lambda kid: b"0" * 32
    import ir_shared.applog as applog
    applog._MIN = 20  # INFO: the review log lines are under test
    import review.handler as review_h

    review_h = importlib.reload(review_h)
    review = review_h.handler
    import catalog.handler as catalog_h
    import codes.handler as codes_h

    catalog_h = importlib.reload(catalog_h)
    codes_h = importlib.reload(codes_h)

    def app_get(module, path, query, sub="app-user"):
        """A plain signed-in app user (no groups), as the mobile app calls."""
        out = module.handler(event("GET", path, groups=None, sub=sub,
                                   query=query), None)
        return out["statusCode"], json.loads(out["body"])

    import ir_shared.device_types as device_types

    ACME = str(repo.ensure_manufacturer("Acme"))

    def served_codes(model="RM-1"):
        status, body = app_get(codes_h, "/api/v1/ir/codes",
                               {"manufacturer": ACME, "device_type": "101",
                                "model_number": model})
        if status != 200:
            return status, []
        return status, sorted(str(c["button_code"].get("data"))
                              for c in body["data"]["codes"])

    def served_models():
        status, body = app_get(catalog_h, "/api/v1/ir/models",
                               {"manufacturer": ACME, "device_type": "101"})
        return body["data"]["models"] if status == 200 else None

    LOG = []

    def call(method, path, **kw):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            out = review(event(method, path, **kw), None)
        LOG.extend(json.loads(line) for line in buf.getvalue().splitlines()
                   if line.startswith("{"))
        return out["statusCode"], json.loads(out["body"])

    def logged(message):
        return [line for line in LOG if line.get("message") == message]

    def metric_count(name):
        return sum(1 for line in LOG if name in line and "_aws" in line)

    def audits(outcome):
        return [a for a in res.Table("audit").scan()["Items"]
                if a["action"] == "codes:review" and a["outcome"] == outcome]

    def learn(user, data, button="TV_POWER", model="RM-1", fmt_code=None,
              device=None, namespace="GENERAL"):
        return subs.record(user_id=user, manufacturer="Acme",
                           device_type="TV", model_number=model, button_id=button,
                           button_code=fmt_code or code(data), operation_id=1,
                           device_id=device or f"{user}-dev",
                           namespace=namespace)

    def row(sid):
        if sid is None:
            return None
        return res.Table("submissions").get_item(Key={"submission_id": sid}).get("Item")

    def master(button="TV_POWER", model="RM-1"):
        return repo.get_code("Acme", "TV", model, button)

    def approve(sid, **body):
        return call("POST", f"/api/v1/ir/submissions/{sid}/approve", body=body, sid=sid)

    def reject(sid, reason="wrong code"):
        body = {} if reason is None else {"reason": reason}
        return call("POST", f"/api/v1/ir/submissions/{sid}/reject", body=body, sid=sid)

    # ══ who may review ═════════════════════════════════════════════════════
    for label, groups in (("no groups", None), ("sub-user only", "sub-user"),
                          ("a look-alike group", "admins")):
        status, body = call("GET", "/api/v1/ir/submissions", groups=groups, sub="u-1")
        check(f"{label}: list -> 403", status == 403, (status, body))
        check(f"{label}: REVIEWER_NOT_AUTHORIZED with a message",
              body["code"] == errors.ERRORS["REVIEWER_NOT_AUTHORIZED"].wire_code
              and body["message"] == "Your account is not permitted to review IR codes"
              and body["details"]["required_group"] == "admin", body)
    denials = [a for a in res.Table("audit").scan()["Items"]
               if a["record_type"] == "SECURITY" and a["outcome"] == "REVIEWER_NOT_AUTHORIZED"]
    check("denied review attempts are audited as SECURITY", len(denials) == 3, len(denials))

    for groups in ("admin", "sub-user,admin", "[sub-user admin]", ["admin"]):
        ident = validators.user_identity({"sub": "x", "cognito:groups": groups})
        check(f"group claim {groups!r} grants review", "review" in ident["roles"], ident)
    ident = validators.user_identity({"sub": "x", "cognito:groups": "sub-user"})
    check("a plain user can still read and learn",
          ident["roles"] == {"read", "learn"}, ident)
    os.environ["REVIEWER_GROUP"] = "ir-reviewers"
    ident = validators.user_identity({"sub": "x", "cognito:groups": "admin"})
    check("the reviewer group comes from configuration", "review" not in ident["roles"])
    os.environ["REVIEWER_GROUP"] = "admin"

    # ══ learning records submissions only ══════════════════════════════════
    a = learn("ctrl-a", "00ff00ff")
    sid_a = a["submission_id"]
    for method, path, body in (
            ("GET", f"/api/v1/ir/submissions/{sid_a}", None),
            ("POST", f"/api/v1/ir/submissions/{sid_a}/approve", {}),
            ("POST", f"/api/v1/ir/submissions/{sid_a}/reject", {"reason": "x"})):
        status, _ = call(method, path, groups="sub-user", sub="u-1", body=body, sid=sid_a)
        check(f"non-reviewer {method} {path.rsplit('/', 1)[-1]} -> 403", status == 403, status)
    check("a refused approval changed nothing",
          row(sid_a)["review_status"] == "PENDING" and master() is None)

    check("first learn is PENDING", a["review_status"] == "PENDING"
          and a["submission_count"] == 1 and not a["reopened"], a)
    again = learn("ctrl-a", "00ff00ff")
    check("same user + model + button overwrites the same row",
          again["submission_id"] == sid_a and again["submission_count"] == 2
          and row(sid_a)["device_count"] == 1 and not again["reopened"], again)
    again = learn("ctrl-a", "00ff00ff", device="ctrl-a-dev2")
    check("a second device for the same user is counted and sampled",
          again["submission_id"] == sid_a and row(sid_a)["device_count"] == 2
          and row(sid_a)["devices_sample"] == ["ctrl-a-dev", "ctrl-a-dev2"],
          row(sid_a))
    check("first/last submitted by are the user id",
          row(sid_a)["first_submitted_by"] == "ctrl-a"
          and row(sid_a)["last_submitted_by"] == "ctrl-a"
          and row(sid_a)["user_id"] == "ctrl-a", row(sid_a))
    check("core code stores no raw_signature at all",
          "raw_signature" not in row(sid_a), row(sid_a))
    check("there are no marker rows in the submissions table",
          all(i["submission_id"] == row(i["submission_id"])["submission_id"]
              for i in res.Table("submissions").scan()["Items"]))

    # A different user gets a separate row, even for the identical code.
    dup_x = learn("ctrl-x", "00ff00ff", model="DUP-1")
    dup_y = learn("ctrl-y", "00ff00ff", model="DUP-1")
    check("another user's learn of the same code is its own row",
          dup_x["submission_id"] != dup_y["submission_id"]
          and row(dup_x["submission_id"])["code_hash"]
          == row(dup_y["submission_id"])["code_hash"]
          and row(dup_x["submission_id"])["submission_count"] == 1
          and row(dup_y["submission_id"])["submission_count"] == 1,
          (dup_x, dup_y))
    dup_z = learn("ctrl-x", "a1a1a1a1", model="DUP-1")
    check("the same user's new code overwrites the previous payload",
          dup_z["submission_id"] == dup_x["submission_id"]
          and row(dup_x["submission_id"])["button_code"]["data"] == "a1a1a1a1"
          and row(dup_x["submission_id"])["submission_count"] == 2,
          row(dup_x["submission_id"]))
    check("metadata is part of the code identity",
          repo.code_hash({**code("00ff00ff"), "metadata": {"decode": "x"}})
          != repo.code_hash(code("00ff00ff")))

    raw1 = {"format": "RAW", "frequency_hz": 38000, "starts_with": "MARK",
            "data": [9000, 4500, 560, 1690]}
    raw2 = {**raw1, "data": [9010, 4490, 562, 1688]}
    r1 = learn("ctrl-a", None, button="TV_VOLUME_UP", fmt_code=raw1)
    r2 = learn("ctrl-b", None, button="TV_VOLUME_UP", fmt_code=raw2)
    check("near-identical RAW captures from different users are separate rows",
          r1["submission_id"] != r2["submission_id"], (r1, r2))
    r1b = learn("ctrl-a", None, button="TV_VOLUME_UP", fmt_code=raw2)
    check("the same user's re-learn replaces the RAW payload exactly (no tolerance)",
          r1b["submission_id"] == r1["submission_id"]
          and row(r1["submission_id"])["button_code"]["data"] == raw2["data"]
          and "raw_signature" not in row(r1["submission_id"]),
          row(r1["submission_id"]))
    # Remove the duplicate-user rows from the queue so the list counts below
    # stay focused on the RM-1 rows.
    for item in res.Table("submissions").scan()["Items"]:
        if item.get("model_number") == "DUP-1" or (
                item.get("model_number") == "RM-1" and item.get("button_id") == "TV_VOLUME_UP"
                and item.get("user_id") == "ctrl-b"):
            res.Table("submissions").delete_item(Key={"submission_id": item["submission_id"]})

    b = learn("ctrl-c", "11ee11ee")
    sid_b = b["submission_id"]
    check("a different user's different code is a separate submission", sid_b != sid_a)
    check("pending codes are not served by GET /codes (empty list, not 404)",
          served_codes() == (200, []), served_codes())
    check("pending codes are not in the catalog", served_models() == [], served_models())
    check("the manufacturer list is empty while everything is pending",
          app_get(catalog_h, "/api/v1/ir/manufacturers", {})[1]["data"]["manufacturers"] == [])
    check("learning wrote nothing to the master table",
          res.Table("codes").scan()["Count"] == 0)
    check("PENDING rows do not expire", "expires_at" not in row(sid_a))

    # ══ list and detail ════════════════════════════════════════════════════
    status, body = call("GET", "/api/v1/ir/submissions")
    rows = body["data"]["submissions"]
    check("list defaults to PENDING",
          status == 200 and all(r["review_status"] == "PENDING" for r in rows)
          and len(rows) == 3, body)
    by_sid = {r["submission_id"]: r for r in rows}
    check("list shows counts and NO_MASTER",
          by_sid[sid_a]["submission_count"] == 3 and by_sid[sid_a]["device_count"] == 2
          and by_sid[sid_a]["master_comparison"] == "NO_MASTER", by_sid[sid_a])
    check("list never returns the code itself", "button_code" not in by_sid[sid_a], by_sid[sid_a])
    check("list shows user ids", by_sid[sid_a]["submitted_by"] == "ctrl-a"
          and by_sid[sid_b]["submitted_by"] == "ctrl-c", by_sid[sid_b])

    status, body = call("GET", "/api/v1/ir/submissions", query={"limit": "2"})
    token = body["data"]["next_token"]
    status2, body2 = call("GET", "/api/v1/ir/submissions",
                          query={"limit": "2", "next_token": token})
    check("pages through with next_token",
          status == 200 and token and status2 == 200
          and len(body["data"]["submissions"]) + len(body2["data"]["submissions"]) == 3,
          (body, body2))
    status, _ = call("GET", "/api/v1/ir/submissions",
                     query={"status": "REJECTED", "next_token": token})
    check("a token for other filters is refused", status == 400, status)
    for gone in ("APPROVED", "SUPERSEDED", "LOST"):
        status, _ = call("GET", "/api/v1/ir/submissions", query={"status": gone})
        check(f"status {gone} is no longer accepted -> 400", status == 400, status)
    status, body = call("GET", "/api/v1/ir/submissions", query={"manufacturer": "Nobody"})
    check("manufacturer filter", status == 200 and body["data"]["submissions"] == [], body)
    status, body = call("GET", "/api/v1/ir/submissions",
                        query={"manufacturer": "acme", "device_type": "Television"})
    check("filters are normalised", len(body["data"]["submissions"]) == 3, body)

    status, body = call("GET", f"/api/v1/ir/submissions/{sid_a}", sid=sid_a)
    check("detail includes the code, devices and user",
          status == 200 and body["data"]["button_code"]["data"] == "00ff00ff"
          and body["data"]["devices_sample"] == ["ctrl-a-dev", "ctrl-a-dev2"]
          and body["data"]["device_count"] == 2
          and body["data"]["submitted_by"] == "ctrl-a"
          and body["data"]["master"] is None, body)
    status, body = call("GET", "/api/v1/ir/submissions/" + "0" * 32, sid="0" * 32)
    check("unknown submission -> 404 SUBMISSION_NOT_FOUND",
          status == 404 and body["code"] == errors.ERRORS["SUBMISSION_NOT_FOUND"].wire_code, body)
    status, _ = call("GET", "/api/v1/ir/submissions/not-an-id", sid="not-an-id")
    check("malformed submission id -> 400", status == 400, status)

    # ══ approve ════════════════════════════════════════════════════════════
    status, _ = approve(sid_a, replace_master="yes")
    check("replace_master must be a boolean", status == 400, status)
    status, _ = approve(sid_a, note="x" * 501)
    check("an over-long note -> 400", status == 400, status)

    status, body = approve(sid_a, note="verified on the bench")
    check("approve -> 200 IR_SUBMISSION_APPROVED INSERTED",
          status == 200 and body["code"] == "IR_SUBMISSION_APPROVED"
          and body["data"]["master_action"] == "INSERTED"
          and body["data"]["review_status"] == "APPROVED"
          and body["data"]["reviewed_by"] == "reviewer@example.com"
          and body["data"]["review_note"] == "verified on the bench", body)
    m = master()
    check("the master now holds the approved code",
          m and m["button_code"]["data"] == "00ff00ff"
          and m["approved_submission_id"] == sid_a and m["approved_by"] == "reviewer-1"
          and m["first_learned_by"] == "ctrl-a" and "raw_signature" not in m, m)
    check("the master records user ids (created/last learned) and the device",
          m["created_by_user_id"] == "ctrl-a" and m["last_learned_by"] == "ctrl-a"
          and m["created_by_device_id"] == "ctrl-a-dev2", m)
    check("the approved submission row is deleted from the transactional table",
          row(sid_a) is None)
    manufacturers = app_get(catalog_h, "/api/v1/ir/manufacturers", {})[1]["data"]["manufacturers"]
    check("the approved manufacturer is listed with its stable id",
          len(manufacturers) == 1 and manufacturers[0]["name"] == "ACME"
          and isinstance(manufacturers[0]["id"], int), manufacturers)
    check("after approval GET /codes serves exactly the approved code",
          served_codes() == (200, ["00ff00ff"]), served_codes())
    check("after approval the catalog lists the model", served_models() == ["RM-1"])
    check("the model is now in the catalog", repo.list_models("Acme", "TV")[0] == ["RM-1"])

    status, body = approve(sid_a)
    check("approving a deleted submission -> 404 SUBMISSION_NOT_FOUND",
          status == 404 and body["code"] == errors.ERRORS["SUBMISSION_NOT_FOUND"].wire_code, body)
    status, _ = reject(sid_a)
    check("rejecting an approved submission -> 404", status == 404, status)

    # Once a master exists for model+button, a learn gets the ignored reply.
    ignored = learn("ctrl-z", "99999999")
    check("learn after approval returns already_approved and writes nothing",
          ignored == {"already_approved": True}, ignored)
    check("the master is unchanged after the ignored learn",
          master()["button_code"]["data"] == "00ff00ff")

    status, body = call("GET", f"/api/v1/ir/submissions/{sid_b}", sid=sid_b)
    check("detail shows the different master",
          body["data"]["master_comparison"] == "DIFFERS_FROM_MASTER"
          and body["data"]["master"]["approved_submission_id"] == sid_a, body)

    status, body = approve(sid_b)
    check("approving over a different master -> 409 MASTER_CODE_EXISTS",
          status == 409 and body["code"] == errors.ERRORS["MASTER_CODE_EXISTS"].wire_code
          and body["details"]["master_code"]["data"] == "00ff00ff"
          and body["details"]["submitted_code"]["data"] == "11ee11ee", body)
    check("the refused approval left both rows as they were",
          row(sid_b)["review_status"] == "PENDING"
          and master()["button_code"]["data"] == "00ff00ff")

    old_hash = m["code_hash"]
    status, body = approve(sid_b, replace_master=True, note="old code was wrong")
    check("replace_master=true -> 200 REPLACED",
          status == 200 and body["data"]["master_action"] == "REPLACED", body)
    m = master()
    check("the master holds the replacement and the old row is deleted",
          m["button_code"]["data"] == "11ee11ee" and m["approved_submission_id"] == sid_b
          and m["replaced_code_hash"] == old_hash and row(sid_b) is None, m)
    approvals = [x for x in res.Table("audit").scan()["Items"]
                 if x["action"] == "codes:review" and x["outcome"] == "APPROVED"]
    replaced = [x for x in approvals if x["details"].get("master_action") == "REPLACED"]
    check("the replaced code is kept in the audit trail",
          replaced and replaced[0]["details"]["previous_button_code"]["data"] == "00ff00ff"
          and replaced[0]["details"]["previous_submission_id"] == sid_a, replaced)

    # Two users pending the same code: approving both gives ALREADY_MASTER and
    # deletes the second row; the master stays unique.
    x = learn("ctrl-x", "22dd22dd", button="TV_SOURCE", model="RM-2")
    y = learn("ctrl-y", "22dd22dd", button="TV_SOURCE", model="RM-2")
    status_x, body_x = approve(x["submission_id"])
    status_y, body_y = approve(y["submission_id"])
    check("second identical approval -> ALREADY_MASTER and row deleted",
          status_x == 200 and body_x["data"]["master_action"] == "INSERTED"
          and status_y == 200 and body_y["data"]["master_action"] == "ALREADY_MASTER"
          and row(y["submission_id"]) is None
          and master("TV_SOURCE", "RM-2")["approved_submission_id"] == y["submission_id"],
          (body_x, body_y))

    # ══ reject ═════════════════════════════════════════════════════════════
    c = learn("ctrl-d", "33cc33cc", model="REJ-1")
    sid_c = c["submission_id"]
    status, _ = reject(sid_c, reason=None)
    check("reject without a reason -> 400", status == 400, status)
    status, _ = reject(sid_c, reason="   ")
    check("reject with a blank reason -> 400", status == 400, status)
    status, body = reject(sid_c, reason="captured the wrong remote")
    check("reject -> 200 IR_SUBMISSION_REJECTED",
          status == 200 and body["code"] == "IR_SUBMISSION_REJECTED"
          and body["data"]["review_status"] == "REJECTED", body)
    check("rejected rows expire after the configured 90 days",
          89 * 86400 < int(row(sid_c)["expires_at"]) - time.time() <= 90 * 86400, row(sid_c))
    check("a rejected code is never served", served_codes() == (200, ["11ee11ee"]),
          served_codes())
    check("reject did not touch the master",
          master()["button_code"]["data"] == "11ee11ee")
    status, body = reject(sid_c)
    check("rejecting twice -> 409", status == 409
          and body["details"]["review_status"] == "REJECTED", body)
    status, _ = approve(sid_c)
    check("approving a rejected submission -> 409", status == 409, status)
    status, _ = reject("f" * 32)
    check("rejecting an unknown submission -> 404", status == 404, status)

    # ══ learning again after a decision ════════════════════════════════════
    other_user = learn("ctrl-other", "33cc33cc", model="REJ-1")
    check("a different user learning the rejected code gets a new row",
          other_user["submission_id"] != sid_c
          and row(other_user["submission_id"])["review_status"] == "PENDING"
          and row(sid_c)["review_status"] == "REJECTED", other_user)
    res.Table("submissions").delete_item(Key={"submission_id": other_user["submission_id"]})
    again = learn("ctrl-d", "44dd44dd", model="REJ-1")
    r = row(sid_c)
    check("the same user's learn after rejection overwrites and reopens",
          again["submission_id"] == sid_c and again["review_status"] == "PENDING"
          and again["reopened"] is True
          and r["review_status"] == "PENDING" and "expires_at" not in r
          and "reviewed_by" not in r
          and r["button_code"]["data"] == "44dd44dd", r)
    check("the earlier rejection stays visible",
          r["last_rejection"]["reason"] == "captured the wrong remote", r)
    status, body = call("GET", "/api/v1/ir/submissions", query={"status": "REJECTED"})
    check("rejected list is empty again after reopening",
          status == 200 and body["data"]["submissions"] == [], body)

    # ══ device sample is bounded, count stays exact ════════════════════════
    many = None
    for i in range(subs.DEVICE_SAMPLE + 10):
        many = learn("dev-user", "77887788", button="BACK", model="DEV-1",
                     device=f"dev-{i:03d}")
    r = row(many["submission_id"])
    check("the sample stops at DEVICE_SAMPLE",
          len(r["devices_sample"]) == subs.DEVICE_SAMPLE, len(r["devices_sample"]))
    check("device_count stays exact past the sample",
          r["device_count"] == subs.DEVICE_SAMPLE + 10
          and many["device_count"] == subs.DEVICE_SAMPLE + 10, r["device_count"])
    learn("dev-user", "77887788", button="BACK", model="DEV-1", device="dev-000")
    check("a device beyond the sample is not counted twice",
          row(many["submission_id"])["device_count"] == subs.DEVICE_SAMPLE + 10)
    res.Table("submissions").delete_item(Key={"submission_id": many["submission_id"]})

    gone = learn("ctrl-x", "88778877", button="HOME", model="HOME-1")
    res.Table("submissions").delete_item(Key={"submission_id": gone["submission_id"]})
    back = learn("ctrl-x", "88778877", button="HOME", model="HOME-1")
    check("learning again after the row expired starts a fresh row",
          back["review_status"] == "PENDING" and back["device_count"] == 1
          and row(gone["submission_id"])["device_count"] == 1, back)
    res.Table("submissions").delete_item(Key={"submission_id": back["submission_id"]})

    # ══ logs, metrics and audit of review actions ══════════════════════════
    refused = audits("REFUSED")
    reasons = sorted(r["details"]["reason"] for r in refused)
    check("refused approvals and rejections are audited",
          reasons.count("MASTER_CODE_EXISTS") == 1
          and reasons.count("SUBMISSION_ALREADY_REVIEWED") >= 2
          and "SUBMISSION_NOT_FOUND" in reasons, reasons)
    mce = [r for r in refused if r["details"]["reason"] == "MASTER_CODE_EXISTS"][0]
    check("a refusal names the reviewer, submission and attempt",
          mce["actor"] == "reviewer-1" and mce["details"]["submission_id"] == sid_b
          and mce["details"]["attempted"] == "APPROVE"
          and mce["details"]["replace_master"] is False, mce)
    twice = [r for r in refused if r["details"]["reason"] == "SUBMISSION_ALREADY_REVIEWED"][0]
    check("an already-reviewed refusal says who reviewed it",
          twice["details"]["review_status"] and twice["details"]["reviewed_by"], twice)
    check("a malformed request is not audited as a refusal",
          all(r["details"]["reason"] != "INVALID_REQUEST" for r in refused))
    approved_logs = logged("submission approved")
    check("approvals are logged with submission and master_action",
          {(line["submission_id"], line["master_action"]) for line in approved_logs}
          >= {(sid_a, "INSERTED"), (sid_b, "REPLACED")}, approved_logs)
    check("log lines carry no code content",
          all("button_code" not in line and "00ff00ff" not in json.dumps(line)
              for line in LOG), [line for line in LOG if "00ff00ff" in json.dumps(line)][:1])
    check("rejections are logged", any(line["submission_id"] == sid_c
                                       for line in logged("submission rejected")))
    check("refusals are logged", len(logged("review refused")) == len(refused))
    check("review metrics are emitted",
          metric_count("SubmissionApproved") >= 3 and metric_count("MasterReplaced") >= 1
          and metric_count("SubmissionRejected") >= 1
          and metric_count("ReviewRefused") == len(refused),
          {n: metric_count(n) for n in ("SubmissionApproved", "MasterReplaced",
                                        "SubmissionRejected", "ReviewRefused")})
    check("audit rows expire after the configured audit retention",
          all(85 * 86400 < int(a["expires_at"]) - time.time() <= 90 * 86400
              for a in audits("APPROVED")))

    # ══ more review edges ══════════════════════════════════════════════════
    # Replacing a master that had no submission row of its own.
    repo.upsert_code(controller_id="SEED", request_id="seed-1", manufacturer="Acme",
                     device_type="TV", model_number="RM-5", button_id="TV_POWER",
                     button_code=code("abababab"), operation_id=1)
    seeded = learn("ctrl-a", "cdcdcdcd", model="RM-5")
    check("a seeded master makes a later learn already_approved",
          seeded == {"already_approved": True}, seeded)

    # Input handling.
    upper = learn("ctrl-a", "14141414", model="RM-7")
    sid_up = upper["submission_id"].upper()
    status, body = call("GET", f"/api/v1/ir/submissions/{sid_up}", sid=sid_up)
    check("an upper-case submission id is accepted",
          status == 200 and body["data"]["submission_id"] == upper["submission_id"], body)
    status, _ = approve(upper["submission_id"], note=42)
    check("a non-string note -> 400", status == 400, status)
    status, _ = reject(upper["submission_id"], reason="x" * 501)
    check("an over-long reason -> 400", status == 400, status)
    check("400s change nothing", row(upper["submission_id"])["review_status"] == "PENDING")
    for limit in ("0", "201", "abc"):
        status, _ = call("GET", "/api/v1/ir/submissions", query={"limit": limit})
        check(f"list limit {limit} -> 400", status == 400, status)
    status, _ = call("POST", "/api/v1/ir/submissions", body={})
    check("POST on the list route -> 400", status == 400, status)
    status, _ = call("POST", f"/api/v1/ir/submissions/{upper['submission_id']}",
                     body={}, sid=upper["submission_id"])
    check("POST on the detail route -> 400", status == 400, status)
    sid = upper["submission_id"]
    out = review(event("GET", f"/api/v1/ir/submissions/{sid}/approve", sid=sid), None)
    check("GET on the approve route -> not an approval",
          out["statusCode"] == 200 and row(sid)["review_status"] == "PENDING",
          out["statusCode"])

    # Learning a PENDING code again refreshes its queue position and payload;
    # a rejected code reopened goes to the back.
    before = row(sid_c)["queued_at"]
    time.sleep(0.01)
    learn("ctrl-d", "45ee45ee", model="REJ-1")
    check("learning a pending code again refreshes queued_at and payload",
          row(sid_c)["queued_at"] > before
          and row(sid_c)["button_code"]["data"] == "45ee45ee", row(sid_c))
    reject(sid_c, reason="still wrong")
    time.sleep(0.01)
    learn("ctrl-d", "46ff46ff", model="REJ-1")
    status, body = call("GET", "/api/v1/ir/submissions", query={"limit": "100"})
    ids = [r["submission_id"] for r in body["data"]["submissions"]]
    check("a reopened submission goes to the back of the queue",
          status == 200 and ids[-1] == sid_c, ids[-5:])

    # More than 100 rows on one page: master lookups are batched.
    for i in range(105):
        learn("ctrl-a", f"{i:08x}", model=f"BULK-{i:03d}-A")
    status, body = call("GET", "/api/v1/ir/submissions", query={"limit": "100"})
    check("a 100-row page resolves every master comparison",
          status == 200 and len(body["data"]["submissions"]) == 100
          and all(r["master_comparison"] for r in body["data"]["submissions"]), status)
    keys = [{"catalog_key": f"K{i}", "sk": "BUTTON#X", "manufacturer": "m",
             "device_type": "TV", "model_number": "m", "button_id": "X"} for i in range(150)]
    calls_made, real_batch = [0], repo._ddb.batch_get_item

    def _batch(**kw):
        calls_made[0] += 1
        out = real_batch(**kw)
        if calls_made[0] == 1:
            first = kw["RequestItems"][repo.CODES_TABLE]
            out["UnprocessedKeys"] = {repo.CODES_TABLE: {
                "Keys": first["Keys"][:3], "ConsistentRead": True}}
        return out
    repo._ddb.batch_get_item = _batch
    subs.masters_for(keys)
    repo._ddb.batch_get_item = real_batch
    check("master lookups chunk at 100 and retry unprocessed keys",
          calls_made[0] == 3, calls_made[0])

    # Configuration and dependency failures are 500s that change nothing.
    os.environ.pop("SUBMISSIONS_TABLE")
    status, body = call("GET", "/api/v1/ir/submissions")
    os.environ["SUBMISSIONS_TABLE"] = "submissions"
    check("missing SUBMISSIONS_TABLE -> 500 CONFIGURATION_ERROR",
          status == 500 and body["code"] == errors.ERRORS["CONFIGURATION_ERROR"].wire_code, body)
    broken = learn("ctrl-a", "15151515", model="RM-8")
    approvals_before = len(audits("APPROVED"))

    def _throttled(**kw):
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException",
                                     "Message": "x"}}, "TransactWriteItems")
    saved_tx = subs._ddb.meta.client.transact_write_items
    subs._ddb.meta.client.transact_write_items = _throttled
    status, _ = approve(broken["submission_id"])
    subs._ddb.meta.client.transact_write_items = saved_tx
    check("a DynamoDB failure during approve -> 500, nothing approved",
          status == 500 and row(broken["submission_id"])["review_status"] == "PENDING"
          and len(audits("APPROVED")) == approvals_before, status)

    real_table = subs._table

    class _ThrottledTable:
        def __init__(self, table):
            self._t = table

        def __getattr__(self, name):
            return getattr(self._t, name)

        def update_item(self, **kw):
            _throttled()
    subs._table = lambda: _ThrottledTable(real_table())
    status, _ = reject(broken["submission_id"])
    subs._table = real_table
    check("a DynamoDB failure during reject -> 500, nothing rejected",
          status == 500 and row(broken["submission_id"])["review_status"] == "PENDING",
          status)
    check("dependency failures are not audited as refusals",
          all(r["details"]["submission_id"] != broken["submission_id"]
              for r in audits("REFUSED")))

    # ══ bulk review ═════════════════════════════════════════════════════════
    def bulk(body, **kw):
        return call("POST", "/api/v1/ir/submissions/bulk", body=body, **kw)

    new_a = learn("bulk-a", "B0000001", button="TV_POWER", model="BULK-1")["submission_id"]
    new_b = learn("bulk-b", "B0000002", button="TV_SOURCE", model="BULK-1")["submission_id"]
    base = learn("bulk-a", "B0000003", button="MUTE", model="BULK-1")["submission_id"]
    differs = learn("bulk-c", "B0000004", button="MUTE", model="BULK-1")["submission_id"]
    done_already = learn("bulk-a", "B0000005", button="TV_VOLUME_UP", model="BULK-1")["submission_id"]
    approve(base)
    reject(done_already, "bad capture")
    unknown = "0" * 32

    listed, token = {}, None
    while True:
        status, body = call("GET", "/api/v1/ir/submissions",
                            query={"limit": "100", **({"next_token": token} if token else {})})
        listed.update({r["submission_id"]: r for r in body["data"]["submissions"]})
        token = body["data"]["next_token"]
        if not token:
            break
    check("list carries submitted_by (first user id)",
          listed[new_b].get("submitted_by") == "bulk-b", listed.get(new_b))

    status, body = bulk({"action": "approve",
                         "submission_ids": [new_a, new_b, differs, done_already, unknown, new_a]})
    data = body.get("data") or {}
    results = {r["submission_id"]: r for r in data.get("results", [])}
    check("bulk approve -> 200 with one result per unique id",
          status == 200 and data.get("requested") == 5 and len(results) == 5, (status, body))
    check("bulk approve inserts new codes and deletes their rows",
          results[new_a]["ok"] and results[new_b]["ok"]
          and results[new_a]["master_action"] == "INSERTED"
          and master(button="TV_SOURCE", model="BULK-1") is not None
          and row(new_a) is None and row(new_b) is None, results)
    check("bulk approve never replaces a master: differing code refused",
          results[differs]["ok"] is False
          and results[differs]["code"] == errors.ERRORS["MASTER_CODE_EXISTS"].wire_code
          and row(differs)["review_status"] == "PENDING"
          and master(button="MUTE", model="BULK-1")["code_hash"]
          == repo.code_hash(code("B0000003")),
          results[differs])
    check("bulk approve reports an already-reviewed submission",
          results[done_already]["code"] == errors.ERRORS["SUBMISSION_ALREADY_REVIEWED"].wire_code,
          results[done_already])
    check("bulk approve reports an unknown submission",
          results[unknown]["code"] == errors.ERRORS["SUBMISSION_NOT_FOUND"].wire_code,
          results[unknown])
    check("bulk counts succeeded and failed",
          data.get("succeeded") == 2 and data.get("failed") == 3, data)
    check("each bulk approval is audited like a single one",
          sum(1 for a in audits("APPROVED")
              if a.get("details", {}).get("submission_id") in (new_a, new_b)) == 2)

    status, body = bulk({"action": "approve", "submission_ids": [differs], "replace_master": True})
    check("bulk refuses replace_master",
          status == 400 and body["details"]["field"] == "replace_master", (status, body))

    rej_a = learn("bulk-a", "B0000006", button="HOME", model="BULK-2")["submission_id"]
    rej_b = learn("bulk-b", "B0000007", button="MENU", model="BULK-2")["submission_id"]
    status, body = bulk({"action": "reject", "submission_ids": [rej_a, rej_b]})
    check("bulk reject without a reason -> 400",
          status == 400 and body["details"]["field"] == "reason", (status, body))
    check("nothing rejected when the reason is missing",
          row(rej_a)["review_status"] == "PENDING")
    status, body = bulk({"action": "reject", "submission_ids": [rej_a, rej_b],
                         "reason": "Wrong button"})
    check("bulk reject applies one reason to every submission",
          status == 200 and body["data"]["succeeded"] == 2
          and row(rej_a)["review_status"] == "REJECTED"
          and row(rej_b).get("review_note") == "Wrong button", (status, body, row(rej_b)))

    for label, payload in (
        ("unknown action", {"action": "delete", "submission_ids": [rej_a]}),
        ("empty id list", {"action": "approve", "submission_ids": []}),
        ("ids not a list", {"action": "approve", "submission_ids": rej_a}),
        ("malformed id", {"action": "approve", "submission_ids": ["../x"]}),
        ("more than 50 ids", {"action": "approve",
                              "submission_ids": [f"{i:032x}" for i in range(51)]}),
    ):
        status, body = bulk(payload)
        check(f"bulk {label} -> 400", status == 400, (status, body))
    status, body = bulk({"action": "approve", "submission_ids": [differs]}, groups="sub-user")
    check("bulk by a non-reviewer -> 403",
          status == 403 and body["code"] == errors.ERRORS["REVIEWER_NOT_AUTHORIZED"].wire_code, (status, body))
    status, body = call("GET", "/api/v1/ir/submissions/bulk")
    check("GET on the bulk route is refused", status == 400, (status, body))

    real_approve = subs.approve
    subs.approve = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    status, body = bulk({"action": "approve", "submission_ids": [differs, rej_a]})
    subs.approve = real_approve
    check("an unexpected error on one item does not sink the batch",
          status == 200 and all(r["code"] == errors.ERRORS["SERVICE_UNAVAILABLE"].wire_code
                                for r in body["data"]["results"])
          and body["data"]["failed"] == 2, (status, body))

    # ══ read-only viewers (REVIEW_VIEWERS) ═════════════════════════════════
    os.environ["REVIEW_VIEWERS"] = "Viewer-1, viewer-2"
    v = learn("ctrl-v", "0a0b0c0d", button="MENU", model="VIEW-1")
    sid_v = v["submission_id"]
    status, body = call("GET", "/api/v1/ir/submissions", groups=None, sub="viewer-1")
    check("viewer: list -> 200", status == 200, (status, body))
    status, body = call("GET", f"/api/v1/ir/submissions/{sid_v}", groups=None, sub="viewer-1", sid=sid_v)
    check("viewer: detail -> 200 with the code", status == 200 and body["data"]["button_code"], (status, body))
    for label, method, path, payload in (
            ("approve", "POST", f"/api/v1/ir/submissions/{sid_v}/approve", {}),
            ("reject", "POST", f"/api/v1/ir/submissions/{sid_v}/reject", {"reason": "not mine"}),
            ("bulk approve", "POST", "/api/v1/ir/submissions/bulk",
             {"action": "approve", "submission_ids": [sid_v]}),
            ("bulk with a bad body", "POST", "/api/v1/ir/submissions/bulk", {"action": "nuke"})):
        status, body = call(method, path, groups="sub-user", sub="viewer-1", body=payload,
                            sid=sid_v if "{" not in path and sid_v in path else None)
        check(f"viewer: {label} -> 403 REVIEWER_NOT_AUTHORIZED",
              status == 403 and body["code"] == errors.ERRORS["REVIEWER_NOT_AUTHORIZED"].wire_code
              and body["details"]["required"] == "review", (status, body))
    check("viewer: nothing was reviewed", row(sid_v)["review_status"] == "PENDING", row(sid_v))
    status, _ = call("GET", "/api/v1/ir/submissions", groups=None, sub="viewer-3")
    check("a user not in the viewer list is still refused", status == 403, status)
    ident = validators.user_identity({"sub": "viewer-2", "cognito:groups": "admin"})
    check("a reviewer listed as viewer keeps full review", "review" in ident["roles"], ident)
    ident = validators.user_identity({"sub": "viewer-2", "email": "viewer-1"})
    check("viewers match on sub, never on email",
          ident["roles"] == {"read", "learn", "review:view"}, ident)
    ident = validators.user_identity({"sub": "someone", "email": "Viewer-1"})
    check("an email equal to a viewer sub grants nothing",
          ident["roles"] == {"read", "learn"}, ident)
    os.environ["REVIEW_VIEWERS"] = ""
    status, _ = call("GET", "/api/v1/ir/submissions", groups=None, sub="viewer-1")
    check("removing a viewer from config takes their access away", status == 403, status)

    # ══ races ══════════════════════════════════════════════════════════════
    d = learn("race-a", "44bb44bb", button="MUTE", model="RACE-1")
    real_get = subs.get
    subs.get = lambda sid: {**real_get(sid), "review_status": "PENDING"}
    res.Table("submissions").update_item(
        Key={"submission_id": d["submission_id"]},
        UpdateExpression="SET review_status = :r",
        ExpressionAttributeValues={":r": "REJECTED"})
    calls = [0]

    def _get_then_truth(sid):
        calls[0] += 1
        return {**real_get(sid), "review_status": "PENDING"} if calls[0] == 1 else real_get(sid)
    subs.get = _get_then_truth
    status, body = approve(d["submission_id"])
    check("losing the race to another reviewer -> 409",
          status == 409 and body["code"] == errors.ERRORS["SUBMISSION_ALREADY_REVIEWED"].wire_code, body)
    subs.get = real_get

    e = learn("race-a", "55aa55aa", button="MUTE", model="RACE-2")
    real_codes_table = repo.codes_table

    class _StaleRead:
        """Reports no master, while one is written before our transaction."""
        def get_item(self, **kw):
            real_codes_table().put_item(Item={**kw["Key"], "code_hash": "other",
                                              "button_code": code("99999999")})
            return {}
    repo.codes_table = lambda: _StaleRead()
    status, body = approve(e["submission_id"])
    repo.codes_table = real_codes_table
    check("a master written mid-approval -> 503, nothing half-written",
          status == 503 and row(e["submission_id"])["review_status"] == "PENDING"
          and master(button="MUTE", model="RACE-2")["code_hash"] == "other", body)

    # Learn retries when the transaction cancels, then gives up cleanly.
    real_tx = subs._ddb.meta.client.transact_write_items

    def _always_cancel(**kw):
        raise ClientError({"Error": {"Code": "TransactionCanceledException",
                                     "Message": "x"}}, "TransactWriteItems")
    subs._ddb.meta.client.transact_write_items = _always_cancel
    try:
        learn("race-a", "66996699", button="MUTE", model="RACE-3")
        outcome = None
    except Exception as exc:  # noqa: BLE001
        outcome = getattr(exc, "code", type(exc).__name__)
    subs._ddb.meta.client.transact_write_items = real_tx
    check("learn gives up with 503 after repeated races",
          outcome == "SERVICE_UNAVAILABLE", outcome)

    # A learn racing an approval: the master appears before the learn's
    # transaction commits; the transaction's ConditionCheck cancels it and the
    # learn reports already_approved instead of creating a duplicate row.
    race_master = learn("race-u1", "aaaa0001", button="MUTE", model="RACE-4")
    approve(race_master["submission_id"])
    late = learn("race-u2", "aaaa0002", button="MUTE", model="RACE-4")
    check("a learn for an already-approved button is ignored (already_approved)",
          late == {"already_approved": True}, late)
    check("no submission was created for the ignored learn",
          row(race_master["submission_id"]) is None)

    # ══ code namespaces ═════════════════════════════════════════════════════
    def ns_learn(user, data, model, namespace=None, button="TV_POWER"):
        return learn(user, data, button=button, model=model,
                     namespace=namespace or "GENERAL")

    def served_ns(model, sub="app-user"):
        status, body = app_get(codes_h, "/api/v1/ir/codes",
                               {"manufacturer": ACME, "device_type": "101",
                                "model_number": model}, sub=sub)
        return {c["button_name"]: c["namespace"] for c in body["data"]["codes"]} \
            if status == 200 else status

    sid = ns_learn("ns-u1", "ns000001", "NS-1")["submission_id"]
    check("namespace: learn without one records GENERAL", row(sid)["namespace"] == "GENERAL")
    status, body = approve(sid)
    check("namespace: approve keeps GENERAL", status == 200
          and body["data"]["namespace"] == "GENERAL"
          and master(model="NS-1")["namespace"] == "GENERAL", body)
    check("namespace: GET codes returns it", served_ns("NS-1") == {"TV_POWER": "GENERAL"})

    sid = ns_learn("ns-u1", "ns000002", "NS-2", namespace="ACME")["submission_id"]
    status, body = call("GET", f"/api/v1/ir/submissions/{sid}", sid=sid)
    check("namespace: submission detail shows the learned tag",
          status == 200 and body["data"]["namespace"] == "ACME", body)
    approve(sid)
    check("namespace: approve without one keeps the learned tag",
          master(model="NS-2")["namespace"] == "ACME"
          and served_ns("NS-2", sub="ns-u1") == {"TV_POWER": "ACME"})

    sid = ns_learn("ns-u1", "ns000003", "NS-3", namespace="ACME")["submission_id"]
    status, body = approve(sid, namespace="general")
    check("namespace: reviewer can re-tag on approve (normalised)",
          status == 200 and master(model="NS-3")["namespace"] == "GENERAL", body)
    sid = ns_learn("ns-u1", "ns000004", "NS-4")["submission_id"]
    approve(sid, namespace="Beta-2")
    check("namespace: reviewer can tag an untagged code",
          master(model="NS-4")["namespace"] == "BETA-2")

    sid = ns_learn("ns-u1", "ns000005", "NS-5")["submission_id"]
    for bad in ("has space", "a#b", "x" * 65, 7, "ä"):
        status, body = approve(sid, namespace=bad)
        check(f"namespace: approve refuses {bad!r}", status == 400
              and body["details"].get("field") == "namespace", body)
    check("namespace: refused approvals leave the row pending",
          row(sid)["review_status"] == "PENDING" and master(model="NS-5") is None)

    # A master written without a namespace (before this feature) reads as GENERAL.
    res.Table("codes").put_item(Item={
        "catalog_key": repo.catalog_key("Acme", "TV", "NS-OLD"), "sk": repo.item_sk("TV_POWER"),
        "manufacturer": "Acme", "device_type": "TV", "brand": "ACME", "model_number": "NS-OLD",
        "button_id": "TV_POWER", "operation_id": 1, "button_code": code("ns0000aa"),
        "code_hash": repo.code_hash(code("ns0000aa"))})
    check("namespace: legacy master codes read as GENERAL",
          served_ns("NS-OLD") == {"TV_POWER": "GENERAL"})

    # ALREADY_MASTER: approving the same code again doesn't re-tag the master...
    res.Table("codes").update_item(
        Key={"catalog_key": repo.catalog_key("Acme", "TV", "NS-OLD"), "sk": repo.item_sk("TV_POWER")},
        UpdateExpression="SET #n = :n", ExpressionAttributeNames={"#n": "namespace"},
        ExpressionAttributeValues={":n": "ACME"})
    old_a = ns_learn("ns-u1", "ns0000aa", "NS-OLD", button="TV_SOURCE")
    old_b = ns_learn("ns-u2", "ns0000aa", "NS-OLD", button="TV_SOURCE")
    res.Table("codes").put_item(Item={
        **master(model="NS-OLD"), "sk": repo.item_sk("TV_SOURCE"), "button_id": "TV_SOURCE",
        "namespace": "ACME"})
    approve(old_a["submission_id"])
    status, body = approve(old_b["submission_id"])
    check("namespace: same code approved again keeps the master's tag",
          body["data"]["master_action"] == "ALREADY_MASTER"
          and master("TV_SOURCE", "NS-OLD")["namespace"] == "ACME"
          and row(old_b["submission_id"]) is None, body)
    # ...unless the reviewer gives one.
    old_c = ns_learn("ns-u3", "ns0000ab", "NS-OLD2", button="TV_SOURCE")
    old_d = ns_learn("ns-u4", "ns0000ab", "NS-OLD2", button="TV_SOURCE")
    res.Table("codes").put_item(Item={
        "catalog_key": repo.catalog_key("Acme", "TV", "NS-OLD2"),
        "sk": repo.item_sk("TV_SOURCE"), "manufacturer": "Acme", "device_type": "TV",
        "brand": "ACME", "model_number": "NS-OLD2", "button_id": "TV_SOURCE",
        "operation_id": 1, "button_code": code("ns0000ab"),
        "code_hash": repo.code_hash(code("ns0000ab")), "namespace": "ACME"})
    approve(old_c["submission_id"], namespace="GENERAL")
    status, body = approve(old_d["submission_id"])
    check("namespace: an explicit tag re-tags an existing master",
          body["data"]["master_action"] == "ALREADY_MASTER"
          and master("TV_SOURCE", "NS-OLD2")["namespace"] == "GENERAL", body)

    # REPLACED takes the new submission's tag.
    first = ns_learn("ns-u5", "ns000006", "NS-6", namespace="ACME")
    second = ns_learn("ns-u6", "ns000007", "NS-6", namespace="BETA")
    approve(first["submission_id"])
    status, body = approve(second["submission_id"], replace_master=True)
    check("namespace: a replacement takes the new code's tag",
          body["data"]["master_action"] == "REPLACED"
          and master(model="NS-6")["namespace"] == "BETA", body)

    # A pending overwrite takes the latest learn's tag; another user gets a row.
    sid = ns_learn("ns-u7", "ns000008", "NS-8", namespace="ACME")["submission_id"]
    ns_learn("ns-u7", "ns000008", "NS-8", namespace="BETA")
    other_ns = ns_learn("ns-other", "ns000008", "NS-8", namespace="GAMMA")
    check("namespace: same user's overwrite takes the latest tag; other user has a row",
          row(sid)["namespace"] == "BETA"
          and other_ns["submission_id"] != sid
          and row(other_ns["submission_id"])["namespace"] == "GAMMA", row(sid))
    res.Table("submissions").delete_item(Key={"submission_id": other_ns["submission_id"]})
    reject(sid)
    check("namespace: reopened row takes the new learn's tag",
          ns_learn("ns-u7", "ns000008", "NS-8", namespace="DELTA")["submission_id"] == sid
          and row(sid)["namespace"] == "DELTA"
          and row(sid)["review_status"] == "PENDING")

    # Bulk approve tags every approved code; a bad tag refuses the whole batch.
    ids = [ns_learn("ns-u9", "ns00009a", "NS-9")["submission_id"],
           ns_learn("ns-u9", "ns00009b", "NS-9", button="TV_SOURCE")["submission_id"]]
    status, body = call("POST", "/api/v1/ir/submissions/bulk",
                        body={"action": "approve", "submission_ids": ids, "namespace": "a b"})
    check("namespace: bulk refuses a bad tag before touching anything",
          status == 400 and all(row(i)["review_status"] == "PENDING" for i in ids), body)
    status, body = call("POST", "/api/v1/ir/submissions/bulk",
                        body={"action": "approve", "submission_ids": ids, "namespace": "acme"})
    check("namespace: bulk approve tags every code", status == 200
          and body["data"]["succeeded"] == 2
          and served_ns("NS-9", sub="ns-u9") == {"TV_POWER": "ACME", "TV_SOURCE": "ACME"}, body)

    # ══ learned button names: reviewer corrects or adds ═══════════════════
    import ir_shared.dictionary as dictionary
    from ir_shared.button_dictionary import REVIEW_OPERATION_ID_BASE

    def btn_learn(user, data, model, name, device_type="TV"):
        name = validators.canonical_button(name)
        found = dictionary.classify(name, device_type)
        return subs.record(user_id=user, manufacturer="Acme",
                           device_type=device_type, model_number=model,
                           button_id=found["button_id"], button_code=code(data),
                           operation_id=found["operation_id"], learned_button_id=name,
                           button_status=found["status"],
                           device_id=f"{user}-dev")["submission_id"]

    def button_row(name):
        return res.Table("buttons").get_item(Key={"button_id": name}).get("Item")

    def served_buttons(model, device_type="TV"):
        status, body = app_get(codes_h, "/api/v1/ir/codes",
                               {"manufacturer": ACME,
                                "device_type": str(device_types.endpoint_type(device_type)),
                                "model_number": model})
        return {c["button_name"]: c["operation_id"] for c in body["data"]["codes"]} \
            if status == 200 else status

    check("button names are normalised: 'power btn' -> POWER_BTN",
          validators.canonical_button(" power-btn ") == "POWER_BTN"
          and validators.canonical_button("Power  Btn") == "POWER_BTN")
    found = dictionary.classify("TV_POWER", "TV")
    check("a dictionary button classifies KNOWN", found["status"] == "KNOWN"
          and found["operation_id"] == 1, found)
    check("an unknown name classifies NEW_BUTTON without an operation_id",
          dictionary.classify("PWR", "TV") == {"button_id": "PWR", "operation_id": None,
                                                "status": "NEW_BUTTON", "via_alias": False,
                                                "legacy_code": None})
    check("a button for another device type classifies NEW_BUTTON",
          dictionary.classify("MUTE", "AC")["status"] == "NEW_BUTTON")

    sid = btn_learn("btn-u1", "bt000001", "BT-1", "pwr")
    item = row(sid)
    check("NEW_BUTTON row: learned name kept, no operation_id",
          item["button_status"] == "NEW_BUTTON" and item["learned_button_id"] == "PWR"
          and "operation_id" not in item, item)
    status, body = call("GET", f"/api/v1/ir/submissions/{sid}", sid=sid)
    check("detail shows button_status, learned name and null operation_id",
          status == 200 and body["data"]["button_status"] == "NEW_BUTTON"
          and body["data"]["learned_button_name"] == "PWR"
          and body["data"]["operation_id"] is None, body)
    status, body = call("GET", "/api/v1/ir/submissions", query={"limit": "100"})
    check("the list serves a NEW_BUTTON row (null operation_id) without failing",
          status == 200, body)

    status, body = approve(sid)
    check("approve NEW_BUTTON without a decision -> 409 BUTTON_DECISION_REQUIRED",
          status == 409 and body["code"] == errors.ERRORS["BUTTON_DECISION_REQUIRED"].wire_code
          and body["details"]["learned_button_name"] == "PWR"
          and row(sid)["review_status"] == "PENDING" and served_buttons("BT-1") == {}, body)
    check("the refusal is audited",
          any(a["details"].get("submission_id") == sid
              and a["details"].get("reason") == "BUTTON_DECISION_REQUIRED"
              for a in audits("REFUSED")))

    for bad, why in (({"button_id": "NOT_A_BUTTON"}, "unknown button_id -> 422"),
                     ({"button_id": "TEMP_UP"}, "a button for another type -> 422")):
        status, body = approve(sid, **bad)
        check(f"correct: {why}", status == 422 and body["code"] == errors.ERRORS["INVALID_BUTTON_ID"].wire_code
              and row(sid)["review_status"] == "PENDING", body)
    for bad, field in (({"button_id": "TV_POWER", "new_button": {}}, "new_button"),
                       ({"add_device_type": True}, "add_device_type"),
                       ({"add_device_type": "yes", "button_id": "TV_POWER"}, "add_device_type"),
                       ({"new_button": "x"}, "new_button"),
                       ({"new_button": {"device_types": ["TV"]}}, "new_button.display_name"),
                       ({"new_button": {"display_name": "P", "device_types": []}},
                        "new_button.device_types"),
                       ({"new_button": {"display_name": "P", "device_types": ["TV1"]}},
                        "new_button.device_types"),
                       ({"new_button": {"display_name": "P", "device_types": ["AC"]}},
                        "new_button.device_types"),
                       ({"button_id": "a*b"}, "button_id")):
        status, body = approve(sid, **bad)
        check(f"approve refuses {bad} -> 400 on {field}",
              status == 400 and body["details"].get("field") == field, body)

    # Correct to an existing button: code goes in under it, alias remembered.
    status, body = approve(sid, button_id="tv_power")
    check("correct PWR -> TV_POWER: approved under the corrected button",
          status == 200 and body["data"]["button_name"] == "TV_POWER"
          and body["data"]["operation_id"] == 1 and body["data"]["learned_button_name"] == "PWR"
          and body["data"]["button_decision"] == "CORRECTED"
          and body["data"]["master_action"] == "INSERTED", body)
    check("the master holds it at TV_POWER with operation_id 1",
          master("TV_POWER", "BT-1")["operation_id"] == 1
          and master("PWR", "BT-1") is None and served_buttons("BT-1") == {"TV_POWER": 1})
    check("the corrected submission row is deleted",
          row(sid) is None)
    alias = button_row(dictionary.ALIAS_PREFIX + "PWR")
    check("an alias PWR -> TV_POWER is recorded",
          alias and alias["target_button_id"] == "TV_POWER"
          and alias["created_by"] == "reviewer-1" and alias["created_from_submission"] == sid,
          alias)
    check("the approval audit records the correction",
          any(a["details"].get("submission_id") == sid
              and a["details"].get("learned_button_name") == "PWR"
              and a["details"].get("button_name") == "TV_POWER"
              and a["details"].get("button_decision") == "CORRECTED"
              for a in audits("APPROVED")))

    # The next learn of PWR maps itself.
    found = dictionary.classify("PWR", "TV")
    check("after the correction, PWR classifies KNOWN as TV_POWER via the alias",
          found == {"button_id": "TV_POWER", "operation_id": 1, "status": "KNOWN",
                    "via_alias": True, "legacy_code": 35}, found)
    sid2 = btn_learn("btn-u2", "bt000002", "BT-2", "PWR")
    check("a later PWR learn is KNOWN and stored under TV_POWER",
          row(sid2)["button_id"] == "TV_POWER" and row(sid2)["learned_button_id"] == "PWR"
          and row(sid2)["button_status"] == "KNOWN")
    status, body = approve(sid2)
    check("it approves without a decision (decision CORRECTED by alias)",
          status == 200 and body["data"]["button_decision"] == "CORRECTED"
          and master("TV_POWER", "BT-2") is not None, body)
    check("the alias is scoped to the button's device type (TV_POWER is TV-only)",
          dictionary.classify("PWR", "TV")["status"] == "KNOWN"
          and dictionary.classify("PWR", "AC")["status"] == "NEW_BUTTON")

    # A conflicting master at the corrected button is still caught.
    clash = btn_learn("btn-u3", "bt0000ff", "BT-1", "POWER BUTTON")
    status, body = approve(clash, button_id="TV_POWER")
    check("correcting onto a button with a different master -> 409 MASTER_CODE_EXISTS",
          status == 409 and body["code"] == errors.ERRORS["MASTER_CODE_EXISTS"].wire_code
          and row(clash)["button_id"] == "POWER_BUTTON"
          and button_row(dictionary.ALIAS_PREFIX + "POWER_BUTTON") is None, body)

    # Approve as a new button.
    sid3 = btn_learn("btn-u4", "bt000003", "BT-3", "Hotstar")
    status, body = approve(sid3, new_button={"display_name": "Hotstar",
                                             "device_types": ["tv", "DTH"]})
    check("approve as a new button -> HOTSTAR gets the first review operation_id",
          status == 200 and body["data"]["button_name"] == "HOTSTAR"
          and body["data"]["operation_id"] == REVIEW_OPERATION_ID_BASE
          and body["data"]["button_decision"] == "NEW_BUTTON_CREATED", body)
    nb = button_row("HOTSTAR")
    check("the dictionary row is active, marked REVIEW, for the chosen types",
          nb and nb["origin"] == "REVIEW" and nb["is_active"] is True
          and nb["applicable_device_types"] == ["DTH", "TV"] and nb["display_name"] == "Hotstar"
          and nb["created_by"] == "reviewer-1" and nb["created_from_submission"] == sid3, nb)
    check("no alias when the name is unchanged",
          button_row(dictionary.ALIAS_PREFIX + "HOTSTAR") is None)
    check("the code downloads with the new operation_id",
          served_buttons("BT-3") == {"HOTSTAR": REVIEW_OPERATION_ID_BASE})
    dictionary.forget_cache()
    stb_buttons = dictionary.for_device_type("DTH")
    check("the dictionary offers HOTSTAR for DTH",
          any(b["button_name"] == "HOTSTAR" for b in stb_buttons), stb_buttons)
    check("the next HOTSTAR learn is KNOWN", dictionary.classify("hotstar".upper(), "DTH")
          ["status"] == "KNOWN")

    sid4 = btn_learn("btn-u5", "bt000004", "BT-4", "ZEE FIVE")
    status, body = approve(sid4, new_button={"button_id": "zee 5",
                                             "display_name": "ZEE5",
                                             "device_types": ["TV"]})
    check("a new button can be renamed: ZEE_FIVE -> ZEE_5, next id, alias kept",
          status == 200 and body["data"]["button_name"] == "ZEE_5"
          and body["data"]["operation_id"] == REVIEW_OPERATION_ID_BASE + 1
          and button_row(dictionary.ALIAS_PREFIX + "ZEE_FIVE")["target_button_id"]
          == "ZEE_5", body)

    sid5 = btn_learn("btn-u6", "bt000005", "BT-5", "HOTSTAR", device_type="AC")
    status, body = approve(sid5, new_button={"display_name": "Hotstar", "device_types": ["AC"]})
    check("adding a name that already exists -> 409 BUTTON_ALREADY_EXISTS",
          status == 409 and body["code"] == errors.ERRORS["BUTTON_ALREADY_EXISTS"].wire_code
          and row(sid5)["review_status"] == "PENDING", body)
    status, body = approve(sid5, button_id="HOTSTAR")
    check("correcting to a button not for this type, without add_device_type -> 422",
          status == 422 and body["code"] == errors.ERRORS["INVALID_BUTTON_ID"].wire_code, body)
    status, body = approve(sid5, button_id="HOTSTAR", add_device_type=True)
    check("add_device_type extends HOTSTAR to AC and approves",
          status == 200 and body["data"]["button_decision"] == "DEVICE_TYPE_ADDED"
          and button_row("HOTSTAR")["applicable_device_types"] == ["DTH", "TV", "AC"]
          and button_row("HOTSTAR")["operation_id"] == REVIEW_OPERATION_ID_BASE, body)

    # Bulk skips submissions that need a button decision.
    pending_new = btn_learn("btn-u7", "bt000006", "BT-6", "MYSTERY KEY")
    plain = btn_learn("btn-u8", "bt000007", "BT-6", "TV_POWER")
    status, body = call("POST", "/api/v1/ir/submissions/bulk",
                        body={"action": "approve", "submission_ids": [pending_new, plain]})
    by_sid = {r["submission_id"]: r for r in body["data"]["results"]}
    check("bulk approve: NEW_BUTTON -> BUTTON_DECISION_REQUIRED, the known one approves",
          status == 200 and by_sid[pending_new]["code"] == errors.ERRORS["BUTTON_DECISION_REQUIRED"].wire_code
          and by_sid[plain]["ok"] and row(pending_new)["review_status"] == "PENDING"
          and row(plain) is None, body)
    for field, value in (("button_id", "TV_POWER"), ("new_button", {"display_name": "x"}),
                         ("add_device_type", True)):
        status, body = call("POST", "/api/v1/ir/submissions/bulk",
                            body={"action": "approve", "submission_ids": [pending_new],
                                  field: value})
        check(f"bulk refuses {field}", status == 400
              and body["details"]["field"] == field, body)

    # Two reviewers adding buttons at once: the counter guards the id.
    a_btn = btn_learn("btn-u9", "bt000008", "BT-7", "RACE ONE")
    b_btn = btn_learn("btn-u10", "bt000009", "BT-7", "RACE TWO")
    res.Table("buttons").update_item(
        Key={"button_id": dictionary.COUNTER_PK}, UpdateExpression="SET next_operation_id = :n",
        ExpressionAttributeValues={":n": REVIEW_OPERATION_ID_BASE + 2})
    original = dictionary.new_button_writes

    def stale(*args, **kw):
        op_id, writes = original(*args, **kw)
        res.Table("buttons").update_item(
            Key={"button_id": dictionary.COUNTER_PK},
            UpdateExpression="SET next_operation_id = :n",
            ExpressionAttributeValues={":n": op_id + 1})
        return op_id, writes

    dictionary.new_button_writes = stale
    status, body = approve(a_btn, new_button={"display_name": "Race one", "device_types": ["TV"]})
    dictionary.new_button_writes = original
    check("a lost operation_id race -> 503, nothing written",
          status == 503 and row(a_btn)["review_status"] == "PENDING"
          and button_row("RACE_ONE") is None and master("RACE_ONE", "BT-7") is None, body)
    status, body = approve(a_btn, new_button={"display_name": "Race one", "device_types": ["TV"]})
    status2, body2 = approve(b_btn, new_button={"display_name": "Race two", "device_types": ["TV"]})
    check("retries take distinct ids",
          status == 200 and status2 == 200
          and body["data"]["operation_id"] != body2["data"]["operation_id"], (body, body2))

    # ══ approval-time field corrections ═══════════════════════════════════
    corr_sid = learn("corr-u1", "cc000001", model="RM-COR")["submission_id"]
    status, body = approve(corr_sid, manufacturer="Corp", device_type="PROJECTOR",
                           model_number="PROJ-100", namespace="beta",
                           button_id="PROJECTOR_POWER")
    check("approve applies manufacturer/device_type/model_number/namespace corrections",
          status == 200 and body["data"]["manufacturer"] == "Corp"
          and body["data"]["device_type"] == "PROJECTOR"
          and body["data"]["model_number"] == "PROJ-100"
          and body["data"]["namespace"] == "BETA", body)
    corr_master = repo.get_code("Corp", "PROJECTOR", "PROJ-100", "PROJECTOR_POWER")
    check("corrections write the master at the corrected target, not the original",
          corr_master is not None
          and corr_master["manufacturer"] == "Corp"
          and corr_master["device_type"] == "PROJECTOR"
          and corr_master["model_number"] == "PROJ-100"
          and corr_master["created_by_user_id"] == "corr-u1"
          and corr_master["button_code"]["data"] == "cc000001"
          and repo.get_code("Acme", "TV", "RM-COR", "TV_POWER") is None
          and row(corr_sid) is None, corr_master)
    corr_models, _ = repo.list_models("Corp", "PROJECTOR", 50)
    check("corrected model appears in the catalog, original does not",
          "PROJ-100" in corr_models and "RM-COR" not in corr_models, corr_models)
    corr_audit = [a for a in audits("APPROVED")
                  if a.get("details", {}).get("submission_id") == corr_sid]
    check("audit keeps original values alongside the corrections",
          corr_audit and corr_audit[-1]["details"].get("corrections") == {
              "manufacturer": {"from": "Acme", "to": "Corp"},
              "device_type": {"from": "TV", "to": "PROJECTOR"},
              "model_number": {"from": "RM-COR", "to": "PROJ-100"},
          }, corr_audit[-1] if corr_audit else None)

    bad_sid = learn("corr-u2", "cc000002", model="RM-BAD")["submission_id"]
    for field, value in (("manufacturer", "bad#name"), ("model_number", "bad#model"),
                         ("manufacturer", ""), ("model_number", " ")):
        status, body = approve(bad_sid, **{field: value})
        check(f"approve refuses invalid {field} correction {value!r}",
              status == 400 and body.get("details", {}).get("field") == field, body)
    status, body = approve(bad_sid, device_type="TOASTER")
    check("approve refuses an unsupported corrected device type",
          status == 400 and body.get("code") == errors.ERRORS["DEVICE_TYPE_NOT_FOUND"].wire_code
          and body.get("details", {}).get("field") == "device_type", body)
    check("refused corrections leave the submission pending and no master",
          row(bad_sid)["review_status"] == "PENDING"
          and master("TV_POWER", "RM-BAD") is None)

    target_sid = learn("corr-u3", "aa110001", model="RM-TARGET")["submission_id"]
    status, _ = approve(target_sid)
    check("baseline master at the target model", status == 200
          and master("TV_POWER", "RM-TARGET")["button_code"]["data"] == "aa110001")
    clash_sid = learn("corr-u4", "bb220002", model="RM-WRONG")["submission_id"]
    status, body = approve(clash_sid, model_number="RM-TARGET")
    check("correction that collides with an existing master -> 409, unchanged",
          status == 409 and body["code"] == errors.ERRORS["MASTER_CODE_EXISTS"].wire_code
          and row(clash_sid)["review_status"] == "PENDING"
          and master("TV_POWER", "RM-TARGET")["button_code"]["data"] == "aa110001"
          and master("TV_POWER", "RM-WRONG") is None, body)
    status, body = approve(clash_sid, model_number="RM-TARGET", replace_master=True)
    check("corrected target can replace the master with replace_master",
          status == 200 and body["data"]["master_action"] == "REPLACED"
          and master("TV_POWER", "RM-TARGET")["button_code"]["data"] == "bb220002"
          and row(clash_sid) is None, body)

    # ══ friendly submitter labels ══════════════════════════════════════════
    label_sid = learn("label-u1", "dd000001", model="RM-LABEL")["submission_id"]
    original_directory_labels = review_h.directory.labels
    review_h.directory.labels = lambda subs: {
        s: f"Label {s}" for s in subs if isinstance(s, str)}
    status, body = call("GET", f"/api/v1/ir/submissions/{label_sid}", sid=label_sid)
    check("detail includes submitter labels beside the raw sub ids",
          status == 200
          and body["data"]["submitted_by"] == "label-u1"
          and body["data"]["submitted_by_label"] == "Label label-u1"
          and body["data"]["last_submitted_by_label"] == "Label label-u1"
          and body["data"]["user_id_label"] == "Label label-u1", body)
    status, body = call("GET", "/api/v1/ir/submissions",
                        query={"status": "PENDING", "limit": "100"})
    check("list includes submitter labels on each row",
          status == 200 and body["data"]["submissions"]
          and all(r.get("submitted_by_label") == f"Label {r['submitted_by']}"
                  for r in body["data"]["submissions"]), body)
    review_h.directory.labels = original_directory_labels

    # ══ dashboard stats ════════════════════════════════════════════════════
    import ir_shared.stats as stats_mod
    stats_mod.reset_cache()
    status, body = call("GET", "/api/v1/ir/stats",
                        query={"view": "overview", "range": "30d"})
    stats_data = body.get("data") or {}
    check("stats overview returns 200 with kpis/trends",
          status == 200 and stats_data.get("range") == "30d"
          and "kpis" in stats_data and "trends" in stats_data, body)
    kpis_data = stats_data.get("kpis", {})
    check("stats kpis include pending/catalog/decision metrics",
          all(k in kpis_data for k in (
              "pending_total", "pending_new_buttons", "pending_duplicate_clusters",
              "catalog_codes", "approved_in_range", "rejected_in_range",
              "approval_rate", "rejection_rate", "decisions_today",
              "oldest_pending_hours")), kpis_data)
    trends_data = stats_data.get("trends", {})
    check("stats trends cover the selected 30-day window",
          len(trends_data.get("dates", [])) == 30
          and len(trends_data.get("learned", [])) == 30
          and len(trends_data.get("approved", [])) == 30, trends_data.get("dates"))
    check("stats rejection reasons include stored reasons",
          any(r.get("reason") == "wrong code"
              for r in stats_data.get("rejection_reasons", [])),
          stats_data.get("rejection_reasons"))
    check("stats reviewer activity has rows",
          len(stats_data.get("reviewers", [])) >= 1, stats_data.get("reviewers"))
    check("stats learners respect the minimum sample threshold",
          all(r.get("decisions", 0) >= stats_data.get("learner_min_sample", 10)
              for r in stats_data.get("learners", [])), stats_data.get("learners"))
    overview_tree = stats_data.get("pending_tree") or {}
    check("stats overview embeds the pending drill-down tree",
          overview_tree.get("view") == "pending"
          and overview_tree.get("total") == kpis_data.get("pending_total")
          and any(m.get("name") == "Acme"
                  for m in overview_tree.get("manufacturers", [])),
          overview_tree.get("total"))

    status, body = call("GET", "/api/v1/ir/stats", query={"view": "pending"})
    tree = body.get("data") or {}
    acme_mfr = next((m for m in tree.get("manufacturers", [])
                     if m.get("name") == "Acme"), None)
    check("stats pending tree: manufacturers in one response",
          status == 200 and tree.get("view") == "pending"
          and acme_mfr is not None and acme_mfr.get("count", 0) > 0, body)
    tv_node = next((dt for dt in (acme_mfr or {}).get("device_types", [])
                    if dt.get("name") == "TV"), None)
    check("stats pending tree: nested device types under Acme",
          tv_node is not None and tv_node.get("count", 0) > 0, acme_mfr)
    check("stats pending tree: nested models under Acme/TV",
          bool(tv_node and tv_node.get("models")), tv_node)
    status, body = call("GET", "/api/v1/ir/stats",
                        query={"view": "pending", "refresh": "1"})
    check("stats pending tree supports cache bypass (refresh=1)",
          status == 200 and body["data"]["view"] == "pending", body)
    status, body = call("GET", "/api/v1/ir/stats",
                        query={"view": "overview", "range": "1d"})
    check("stats rejects an unsupported range", status == 400, body)
    status, body = call("GET", "/api/v1/ir/stats", groups="sub-user", sub="u-1")
    check("stats denied for a non-reviewer", status == 403, body)

    # ══ final mapping: integer learn payload ═══════════════════════════════
    def learn_payload(**overrides):
        payload = {
            "manufacturer": int(ACME),
            "device_type": 101,
            "model_number": "INT-1",
            "button_id": 35,
            "button_code": code("12345678"),
        }
        payload.update(overrides)
        return payload

    validated = validators.validate_learn(learn_payload())
    check("integer learn payload resolves manufacturer id, endpoint and button id",
          validated["manufacturer"] == "ACME"
          and validated["device_type"] == "TV"
          and validated["button_id"] == "TV_POWER", validated)
    validated = validators.validate_learn(
        learn_payload(device_type=102, button_id=77))
    check("integer learn payload resolves Amplifier endpoint and irCodeValue",
          validated["device_type"] == "AMPLIFIER"
          and validated["button_id"] == "AMPLIFIER_POWER_ON", validated)
    ac = validators.validate_learn(
        learn_payload(device_type=100, button_id=1))
    fan = validators.validate_learn(
        learn_payload(device_type=104, button_id=1))
    check("shared irCodeValue 1 resolves per device type (AC vs FAN)",
          ac["button_id"] == "AC_TURN_OFF" and fan["button_id"] == "FAN_POWER",
          (ac, fan))
    check("integer learn payload resolves DTH endpoint and irCodeValue",
          validators.validate_learn(
              learn_payload(device_type=105, button_id=40))["button_id"] == "DTH_POWER")

    def learn_error(**overrides):
        try:
            validators.validate_learn(learn_payload(**overrides))
            return None
        except errors.AppError as exc:
            return exc.code

    check("integer learn payload rejects unknown manufacturer id",
          learn_error(manufacturer=999999) == "MANUFACTURER_NOT_FOUND")
    check("integer learn payload rejects unknown endpoint code",
          learn_error(device_type=106) == "DEVICE_TYPE_NOT_FOUND")
    check("integer learn payload rejects irCodeValue outside its device type",
          learn_error(device_type=101, button_id=1) == "INVALID_BUTTON_ID")

    # ══ retention configuration ════════════════════════════════════════════
    check("PENDING never expires", subs.retention_days("PENDING") is None)
    check("REJECTED retention is configurable", subs.retention_days("REJECTED") == 90)
    os.environ["SUBMISSION_RETENTION_DAYS"] = "not json"
    check("bad retention config keeps rows", subs.retention_days("REJECTED") is None)
    os.environ["SUBMISSION_RETENTION_DAYS"] = json.dumps({"REJECTED": 30})
    check("REJECTED retention reads the configured days", subs.retention_days("REJECTED") == 30)
    os.environ["SUBMISSION_RETENTION_DAYS"] = ""
    check("no retention config keeps rows", subs.retention_days("REJECTED") is None)

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
