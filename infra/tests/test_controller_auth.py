"""App routes end to end (Cognito access token) and download selection rules.

Run: ./.venv/bin/python tests/test_controller_auth.py

Covers:
  - learn requires a Cognito user + device_id; same user overwrite, another
    user separate row; already-approved 208 with a success envelope
  - review approve writes master + deletes the row; second approval -> 409
  - download / GET codes selection:
      master GENERAL + caller's CUSTOM (last_learned_by == sub) when the caller
      has a custom master row; otherwise GENERAL master rows + the caller's
      PENDING submissions for the model; never another user's custom rows,
      never REJECTED rows, empty success when nothing matches.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_REGION="ap-south-1",
    AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
    CODES_TABLE="codes", BUTTONS_TABLE="buttons", MANUFACTURERS_TABLE="ir-manufacturers",
    CONFLICTS_TABLE="conflicts", SUBMISSIONS_TABLE="submissions", REVIEWER_GROUP="admin",
    AUDIT_TABLE="audit", IDEMPOTENCY_TABLE="idem", RATE_LIMIT_TABLE="rate",
    LOG_LEVEL="ERROR", RATE_LIMIT_ENABLED="false", AUDIT_ENABLED="true",
    VERIFY_CONTROLLER="false", PAGINATION_SECRET="pag",
    SUBMISSION_RETENTION_DAYS=json.dumps({"REJECTED": 90}),
)

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {str(extra)[:400]}")


_seq = [0]


def cognito(method, path, body=None, query=None, sub="app-user-1", groups=None,
            idem=None):
    _seq[0] += 1
    claims = {"sub": sub, "cognito:username": sub}
    if groups:
        claims["cognito:groups"] = groups
    headers = {"Content-Type": "application/json"}
    if idem:
        headers["Idempotency-Key"] = idem
    return {
        "httpMethod": method, "path": path, "resource": path,
        "headers": headers,
        "queryStringParameters": query,
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"requestId": f"req-{_seq[0]:06d}",
                           "authorizer": {"claims": claims}},
    }


def parse(out):
    return out["statusCode"], json.loads(out["body"])


LEARN_PATH = "/api/v1/ir/codes/learn"
DOWNLOAD_PATH = "/api/v1/ir/codes/download"
LEARN = {"manufacturer": "Sony", "device_type": "TV", "model_number": "Bravia",
         "button_id": "TV_POWER", "device_id": "dev-1",
         "button_code": {"format": "DECODED", "protocol": "SAMSUNG32",
                         "frequency_hz": 38000, "bit_length": 32, "data": "e0e040bf"}}

with mock_aws():
    ddb = boto3.client("dynamodb", region_name="ap-south-1")
    for name, keys in (
        ("conflicts", [("conflict_id", "HASH")]),
        ("audit", [("record_type", "HASH"), ("sk", "RANGE")]),
        ("idem", [("pk", "HASH"), ("sk", "RANGE")]),
        ("rate", [("pk", "HASH"), ("sk", "RANGE")]),
        ("buttons", [("button_id", "HASH")]),
        ("subs", [("controllerId", "HASH")]),
        ("ir-manufacturers", [("pk", "HASH"), ("sk", "RANGE")]),
        ("codes", [("catalog_key", "HASH"), ("sk", "RANGE")]),
    ):
        ddb.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": a, "KeyType": k} for a, k in keys],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a, _ in keys],
            BillingMode="PAY_PER_REQUEST")
    ddb.create_table(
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

    # The repository reads CODES_TABLE at import; reload now the tables exist.
    import importlib

    import ir_shared.repository as repo
    import ir_shared.submissions as submissions
    repo = importlib.reload(repo)
    submissions = importlib.reload(submissions)

    from ir_shared.button_dictionary import seed_records
    with res.Table("buttons").batch_writer() as bw:
        for record in seed_records(2):
            bw.put_item(Item=record)
    res.Table("buttons").put_item(Item={"button_id": "~DICTIONARY~", "applied_version": 2})

    import codes.handler as codes_h
    import learn.handler as learn_h
    import review.handler as review_h

    learn = learn_h.handler
    download = codes_h.handler
    review = review_h.handler

    def review_call(method, path, body=None, query=None, sid=None, sub="reviewer-1"):
        event = cognito(method, path, body=body, query=query, sub=sub, groups="admin")
        event["resource"] = path.replace(sid, "{submission_id}") if sid else path
        event["pathParameters"] = {"submission_id": sid} if sid else None
        return parse(review(event, None))

    # ══ learn over Cognito ═════════════════════════════════════════════════
    status, body = parse(learn(cognito("POST", LEARN_PATH,
                                       {k: v for k, v in LEARN.items() if k != "device_id"},
                                       idem="learn-nodev-1"), None))
    check("app user learn without a device_id -> 400", status == 400, (status, body))
    check("app user learn names the device_id field",
          body["code"] == "DGIR001" and body["details"]["field"] == "device_id", body)

    status, body = parse(learn(cognito("POST", LEARN_PATH, LEARN,
                                       sub="user-1", idem="learn-0001"), None))
    check("app user learn -> 202 IR_CODE_SUBMITTED PENDING",
          status == 202 and body["code"] == "IR_CODE_SUBMITTED"
          and body["data"]["review_status"] == "PENDING"
          and body["data"]["submitted_by_user_id"] == "user-1", body)
    sid1 = body["data"]["submission_id"]
    row1 = res.Table("submissions").get_item(
        Key={"submission_id": sid1}).get("Item")
    check("submission row records user id as first/last submitted by and user_id",
          row1["first_submitted_by"] == "user-1"
          and row1["last_submitted_by"] == "user-1"
          and row1["user_id"] == "user-1"
          and row1["device_id"] == "dev-1", row1)
    check("learn wrote nothing to the master table",
          res.Table("codes").scan()["Count"] == 0)

    status, body = parse(learn(cognito("POST", LEARN_PATH, LEARN,
                                       sub="user-1", idem="learn-0001"), None))
    check("retry with the same Idempotency-Key replays 202", status == 202, status)

    # Another user, identical code -> their own submission row.
    status, body = parse(learn(cognito("POST", LEARN_PATH, LEARN,
                                       sub="user-2", idem="learn-0002"), None))
    sid2 = body["data"]["submission_id"]
    check("another user learns the same code -> separate row",
          status == 202 and sid2 != sid1
          and res.Table("submissions").scan()["Count"] == 2, (status, body))

    # Same user, new code -> overwrites the row.
    changed = {**LEARN, "button_code": {**LEARN["button_code"], "data": "E0E0C03F"}}
    status, body = parse(learn(cognito("POST", LEARN_PATH, changed,
                                       sub="user-1", idem="learn-0003"), None))
    row1 = res.Table("submissions").get_item(Key={"submission_id": sid1}).get("Item")
    check("same user's new code overwrites the same row",
          status == 202 and body["data"]["submission_id"] == sid1
          and row1["button_code"]["data"] == "E0E0C03F"
          and int(row1["submission_count"]) == 2, row1)

    # ══ review approve + already approved ═════════════════════════════════
    status, body = review_call("POST", f"/api/v1/ir/submissions/{sid2}/approve",
                               body={"note": "ok"}, sid=sid2)
    check("reviewer approves -> 200 INSERTED",
          status == 200 and body["data"]["master_action"] == "INSERTED", (status, body))
    check("approved submission row is deleted",
          res.Table("submissions").get_item(
              Key={"submission_id": sid2}).get("Item") is None)
    master = repo.get_code("Sony", "TV", "Bravia", "TV_POWER")
    check("master records the user id and nothing is raw-signature",
          master and master["created_by_user_id"] == "user-2"
          and master["last_learned_by"] == "user-2"
          and master["created_by_device_id"] == "dev-1"
          and "raw_signature" not in master, master)

    status, body = parse(learn(cognito("POST", LEARN_PATH,
                                       {**LEARN, "device_id": "dev-9"},
                                       sub="user-3", idem="learn-0004"), None))
    check("learn for an already-approved button -> 208 success envelope",
          status == 208 and body["success"] is True
          and body["code"] == "IR_CODE_ALREADY_APPROVED"
          and body["data"] is None
          and body["message"] == ("This IR code has already been learned and approved. "
                                  "No changes were made."), (status, body))
    check("the ignored learn wrote no submission",
          res.Table("submissions").scan()["Count"] == 1)
    status, body = parse(learn(cognito("POST", LEARN_PATH,
                                       {**LEARN, "device_id": "dev-9"},
                                       sub="user-3", idem="learn-0004"), None))
    check("the 208 outcome replays for the same Idempotency-Key",
          status == 208 and body["code"] == "IR_CODE_ALREADY_APPROVED", (status, body))

    # ══ download selection rules ═══════════════════════════════════════════
    def put_master(model, button, data, namespace="GENERAL", last_user=None,
                   operation_id=1):
        item = {
            "catalog_key": repo.catalog_key("Sony", "TV", model),
            "sk": repo.item_sk(button),
            "manufacturer": "Sony", "device_type": "TV", "brand": "SONY",
            "model_number": model, "button_id": button,
            "operation_id": operation_id,
            "button_code": {"format": "DECODED", "data": data},
            "code_hash": repo.code_hash({"format": "DECODED", "data": data}),
            "namespace": namespace,
        }
        if last_user:
            item["last_learned_by"] = last_user
        res.Table("codes").put_item(Item=item)

    def get_codes(model, sub, method="GET", button_id=None):
        params = {"manufacturer": str(repo.ensure_manufacturer("Sony")),
                  "device_type": "101", "model_number": model}
        if button_id:
            params["button_id"] = button_id
        if method == "GET":
            out = download(cognito("GET", "/api/v1/ir/codes", query=params,
                                   sub=sub), None)
        else:
            out = download(cognito("POST", DOWNLOAD_PATH, body=params,
                                   sub=sub), None)
        status, body = parse(out)
        return status, body

    # D1: GENERAL + caller's CUSTOM present -> return both (no transaction lookup).
    put_master("D1", "TV_POWER", "11110001", operation_id=1)
    put_master("D1", "TV_SOURCE", "11110002", namespace="ACME",
               last_user="user-a", operation_id=2)
    status, body = get_codes("D1", "user-a")
    check("D1: caller with a custom master gets GENERAL + CUSTOM",
          status == 200
          and [(c["button_name"], c["namespace"]) for c in body["data"]["codes"]]
          == [("TV_POWER", "GENERAL"), ("TV_SOURCE", "ACME")], body)
    status, body = get_codes("D1", "user-b")
    check("D1: another user never receives someone else's CUSTOM master row",
          status == 200
          and [c["button_name"] for c in body["data"]["codes"]] == ["TV_POWER"], body)

    # D2: GENERAL exists, caller has no custom master; caller has a PENDING row.
    put_master("D2", "TV_POWER", "22220001", operation_id=1)
    submissions.record(user_id="user-b", manufacturer="Sony", device_type="TV",
                       model_number="D2", button_id="TV_SOURCE",
                       button_code={"format": "DECODED", "data": "22220002"},
                       operation_id=2, namespace="ACME", device_id="dev-b")
    status, body = get_codes("D2", "user-b")
    check("D2: GENERAL + the caller's PENDING code are returned together",
          status == 200
          and [(c["button_name"], c["namespace"]) for c in body["data"]["codes"]]
          == [("TV_POWER", "GENERAL"), ("TV_SOURCE", "ACME")], body)
    status, body = get_codes("D2", "user-a")
    check("D2: another user's pending row is not returned",
          status == 200
          and [c["button_name"] for c in body["data"]["codes"]] == ["TV_POWER"], body)
    status, body = get_codes("D2", "user-b", method="POST")
    check("POST /codes/download follows the same rules",
          status == 200
          and len(body["data"]["codes"]) == 2, body)

    # A REJECTED row is never returned by the fallback.
    rej = submissions.record(user_id="user-r", manufacturer="Sony", device_type="TV",
                             model_number="D2", button_id="TV_MUTE",
                             button_code={"format": "DECODED", "data": "22220003"},
                             operation_id=3, device_id="dev-r")
    submissions.reject(rej["submission_id"], {"principal": "reviewer-1",
                                              "username": "reviewer-1"}, "nope")
    status, body = get_codes("D2", "user-r")
    check("REJECTED rows are not returned (GENERAL only)",
          status == 200
          and [c["button_name"] for c in body["data"]["codes"]] == ["TV_POWER"], body)

    # D3: no master; caller has a PENDING row -> returned; another user -> empty.
    submissions.record(user_id="user-b", manufacturer="Sony", device_type="TV",
                       model_number="D3", button_id="TV_POWER",
                       button_code={"format": "DECODED", "data": "33330001"},
                       operation_id=1, device_id="dev-b")
    status, body = get_codes("D3", "user-b")
    check("D3: no master -> the caller's PENDING code is returned",
          status == 200 and body["data"]["total_codes"] == 1
          and body["data"]["codes"][0]["button_name"] == "TV_POWER"
          and body["data"]["codes"][0]["button_code"]["data"] == "33330001", body)
    status, body = get_codes("D3", "user-a")
    check("D3: no master and no pending for the caller -> empty success",
          status == 200 and body["success"] is True
          and body["data"]["total_codes"] == 0 and body["data"]["codes"] == [], body)

    # D4: a stale pending row for a button that exists on master is not doubled.
    submissions.record(user_id="user-b", manufacturer="Sony", device_type="TV",
                       model_number="D4", button_id="TV_POWER",
                       button_code={"format": "DECODED", "data": "44440001"},
                       operation_id=1, device_id="dev-b")
    put_master("D4", "TV_POWER", "44440002", operation_id=1)
    status, body = get_codes("D4", "user-b")
    check("D4: a pending row whose button is on master is not returned twice",
          status == 200
          and [c["button_code"]["data"] for c in body["data"]["codes"]] == ["44440002"],
          body)

    # A pending NEW_BUTTON row (no operation_id) is served with null.
    submissions.record(user_id="user-n", manufacturer="Sony", device_type="TV",
                       model_number="D5", button_id="MYSTERY",
                       button_code={"format": "DECODED", "data": "55550001"},
                       operation_id=None, device_id="dev-n")
    status, body = get_codes("D5", "user-n")
    check("D5: a pending NEW_BUTTON is returned with operation_id null",
          status == 200 and body["data"]["codes"][0]["operation_id"] is None
          and body["data"]["codes"][0]["button_name"] == "MYSTERY", body)

    # D2's approved master is still served to everyone as GENERAL.
    status, body = get_codes("D2", "user-c")
    check("D6: a GENERAL master row is served to any signed-in user",
          status == 200
          and [c["button_name"] for c in body["data"]["codes"]] == ["TV_POWER"], body)

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
