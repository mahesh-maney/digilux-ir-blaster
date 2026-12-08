#!/usr/bin/env python3
"""Regenerate the Postman collection and environment.

    ./.venv/bin/python tools/build_postman.py

Writes two collections + environments under postman/:
  digilux-ir-local  everything, against tools/local_api.py (app user,
                    reviewer and controller, simulated by headers)
  digilux-ir-dev    the deployed API: app user and reviewer (Cognito) and a
                    controller (AWS signature from certificate-issued credentials)
Kept as a generator rather than hand-edited JSON so the collections stay
consistent with the API surface. Edit this file, not the JSON.
"""
import os
import json
import uuid

def uid():
    return str(uuid.uuid4())

PASS = """
// Automatic decryption for --encrypt mode.
//
// CryptoJS (bundled with Postman) has NO GCM support, so AES-GCM must go
// through WebCrypto, which Postman's sandbox provides as `crypto.subtle`.
// WebCrypto is async, so this runs as a promise and the assertions are queued
// after it settles.
//
// JWE compact: protected . encrypted_key(empty) . iv . ciphertext . tag
// Additional authenticated data is the protected-header segment AS TEXT.
const keyB64 = pm.variables.get('encryptionKeyB64');

function b64urlToBytes(s) {
    let t = s.replace(/-/g, '+').replace(/_/g, '/');
    while (t.length % 4) { t += '='; }
    const bin = atob(t);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) { out[i] = bin.charCodeAt(i); }
    return out;
}

function concat(a, b) {
    const out = new Uint8Array(a.length + b.length);
    out.set(a, 0); out.set(b, a.length);
    return out;
}

// Assertions are written as t(name, fn) and queued; they are registered with
// pm.test only after decryption settles. pm.test itself is never replaced
// (newman's runner depends on its internals).
const queue = [];
const t = (name, fn) => queue.push([name, fn]);

let body = null;
try { body = pm.response.json(); } catch (e) { body = null; }

let pending;
if (body && body.payload && typeof crypto === 'undefined') {
    // newman's sandbox has no WebCrypto. Use the Postman app for encrypted
    // runs, or run the harness without --encrypt under newman.
    pending = Promise.reject(new Error(
        'WebCrypto is unavailable in this runner; cannot decrypt the JWE reply'));
} else if (body && body.payload) {
    const segs = body.payload.split('.');
    if (segs.length !== 5 || segs[1] !== '') {
        pending = Promise.resolve();
    } else {
        const iv = b64urlToBytes(segs[2]);
        const ct = b64urlToBytes(segs[3]);
        const tag = b64urlToBytes(segs[4]);
        pending = crypto.subtle
            .importKey('raw', b64urlToBytes(keyB64), { name: 'AES-GCM' }, false, ['decrypt'])
            .then(key => crypto.subtle.decrypt(
                { name: 'AES-GCM', iv: iv,
                  additionalData: new TextEncoder().encode(segs[0]),
                  tagLength: 128 },
                key, concat(ct, tag)))
            .then(buf => {
                const text = new TextDecoder().decode(buf);
                const plain = JSON.parse(text);
                pm.response.json = () => plain;
                pm.collectionVariables.set('lastDecrypted', text);
                console.log('decrypted ->', plain.code);
            });
    }
} else {
    pending = Promise.resolve();
}

pending
    .catch(err => {
        queue.push(['response decrypts', () => { throw new Error('decrypt failed: ' + err.message); }]);
    })
    .then(() => {
        queue.forEach(([name, fn]) => pm.test(name, fn));
    });
"""

PRE_LEARN = """
// Mint a unique Idempotency-Key for THIS request. Stored under a per-request
// variable so the replay test can deliberately reuse it.
const name = pm.info.requestName || 'req';
const varName = 'idemKey:' + name;
if (!pm.collectionVariables.get(varName)) {
    pm.collectionVariables.set(varName,
        'pm-' + Date.now() + '-' + Math.floor(Math.random() * 1e6));
}
pm.variables.set('idemKey', pm.collectionVariables.get(varName));
"""

REPLAY_PRE = """
// Reuse the key minted by "Learn a code  [new key]" so this call is a replay.
const prior = pm.collectionVariables.get('idemKey:Learn a code  [new key]');
pm.variables.set('idemKey', prior || 'no-prior-key');
"""


def hdr(*pairs, disabled=False):
    return [{"key": k, "value": v, "type": "text", "disabled": disabled} for k, v in pairs]


def test(name, script):
    return [{
        "listen": "test",
        "script": {"type": "text/javascript", "exec": script.strip().splitlines()},
    }]


# ── request builder ───────────────────────────────────────────────────────────
# Local harness: an app user is X-Local-Sub; a controller is the certificate
# named by X-Local-Certificate. Dev: an app user sends the Cognito ID token; a
# controller signs with AWS Signature V4 (Postman's built-in "AWS Signature").
LOCAL_USER = hdr(("X-Local-Sub", "{{appUser}}"))
LOCAL_CONTROLLER = hdr(("X-Local-Certificate", "{{controllerId}}"))
DEV_USER = hdr(("Authorization", "{{idToken}}"))
AWS_SIGV4 = {"type": "awsv4", "awsv4": [
    {"key": "accessKey", "value": "{{accessKeyId}}", "type": "string"},
    {"key": "secretKey", "value": "{{secretAccessKey}}", "type": "string"},
    {"key": "sessionToken", "value": "{{sessionToken}}", "type": "string"},
    {"key": "region", "value": "{{region}}", "type": "string"},
    {"key": "service", "value": "execute-api", "type": "string"},
]}
IDEM = [("Idempotency-Key", "{{idemKey}}")]


def req(name, method, path, query=None, body=None, raw_body=None, auth=None,
        extra_headers=None, pre=None, tests="", description="", decrypt=True,
        pm_auth=None):
    qs = ""
    if query:
        # Do NOT urlencode: Postman variables ({{x}}) must survive verbatim in
        # the raw URL, and Postman encodes real values itself when sending.
        qs = "?" + "&".join(f"{k}={v}" for k, v in query.items())
    url = {
        "raw": "{{baseUrl}}" + path + qs,
        "host": ["{{baseUrl}}"],
        "path": path.strip("/").split("/"),
    }
    if query:
        url["query"] = [{"key": k, "value": v, "description": None}
                        for k, v in query.items()]
    headers = hdr(("Content-Type", "application/json")) + (auth or [])
    if extra_headers:
        headers += hdr(*extra_headers)
    item = {"name": name,
            "request": {"method": method, "header": headers, "url": url,
                        "description": description},
            "event": []}
    if pm_auth:
        item["request"]["auth"] = pm_auth
        # Temporary credentials need their session token on the request, or
        # API Gateway answers "The security token included in the request is
        # invalid". Some Postman versions' AWS Signature helper leaves it out;
        # set explicitly, it is signed with the rest (the helper only adds the
        # header when it is absent, so it is never sent twice).
        item["request"]["header"] = headers + hdr(("X-Amz-Security-Token", "{{sessionToken}}"))
    if body is not None or raw_body is not None:
        item["request"]["body"] = {
            "mode": "raw",
            "raw": raw_body if raw_body is not None else json.dumps(body, indent=2),
            "options": {"raw": {"language": "json"}},
        }
    if pre:
        item["event"].append({"listen": "prerequest",
                              "script": {"type": "text/javascript",
                                         "exec": pre.strip().splitlines()}})
    # With decryption, assertions go through the queue helper t(...).
    script = (PASS + "\n" + tests.replace("pm.test(", "t(")) if decrypt else tests
    item["event"].append({"listen": "test",
                          "script": {"type": "text/javascript",
                                     "exec": script.strip().splitlines()}})
    return item


def learn_req(name, body=None, raw_body=None, auth=LOCAL_CONTROLLER, pre=PRE_LEARN,
              headers=IDEM, **kwargs):
    """POST /codes/learn as a controller (Idempotency-Key minted per request)."""
    return req(name, "POST", "/api/v1/ir/codes/learn", body=body, raw_body=raw_body,
               auth=auth, pre=pre, extra_headers=headers, **kwargs)


def download_req(name, body, auth=LOCAL_CONTROLLER, **kwargs):
    return req(name, "POST", "/api/v1/ir/codes/download", body=body, auth=auth, **kwargs)


MODEL = {"manufacturer": "{{manufacturer}}", "device_type": "{{deviceType}}",
         "model_number": "{{modelNumber}}"}
LEARN = dict(MODEL, button_id="POWER_TOGGLE",
             button_code={"format": "DECODED", "protocol": "SAMSUNG32",
                          "frequency_hz": 38000, "bit_length": 32, "data": "E0E040BF"})
CONFLICT = dict(LEARN, button_code=dict(LEARN["button_code"], data="AABBCCDD"))

OK = """\
// NOTE: read pm.response.json() INSIDE each assertion. Decryption is async,
// so a body captured outside would still be the encrypted envelope.
pm.test('status is 200', () => pm.response.to.have.status(200));
pm.test('success envelope', () => pm.expect(pm.response.json().success).to.eql(true));
"""


def catalog_folder(auth, decrypt):
    return {"name": "App: catalog (REST, signed-in user)", "item": [
        req("List manufacturers", "GET", "/api/v1/ir/manufacturers", auth=auth,
            decrypt=decrypt, tests=OK + """\
pm.test('returns an array', () => pm.expect(pm.response.json().data.manufacturers).to.be.an('array'));
pm.test('user responses are TLS-only (not JWE)', () =>
    pm.expect(pm.response.json().format).to.be.undefined);
""", description="Any signed-in user may read; only approved codes are listed. "
                        "No Cognito group is needed to read (reviewing needs admin)."),
        req("List manufacturers for a device type", "GET", "/api/v1/ir/manufacturers",
            auth=auth, decrypt=decrypt, query={"device_type": "{{deviceType}}"},
            tests=OK + """\
pm.test('filtered by device type', () =>
    pm.expect(pm.response.json().data.device_type).to.eql(pm.variables.get('deviceType').toUpperCase()));
pm.test('returns an array', () => pm.expect(pm.response.json().data.manufacturers).to.be.an('array'));
""", description="For an app that asks for the device type first: only manufacturers "
                 "with codes for that device type."),
        req("List device types", "GET", "/api/v1/ir/device-types", auth=auth,
            decrypt=decrypt, query={"manufacturer": "{{manufacturer}}"}, tests=OK + """\
pm.test('has device types', () => pm.expect(pm.response.json().data.device_types).to.be.an('array'));
"""),
        req("List models", "GET", "/api/v1/ir/models", auth=auth, decrypt=decrypt,
            query={"manufacturer": "{{manufacturer}}", "device_type": "{{deviceType}}"},
            tests=OK + """\
pm.test('has models', () => pm.expect(pm.response.json().data.models).to.be.an('array'));
"""),
        req("List buttons (dictionary)", "GET", "/api/v1/ir/buttons", auth=auth,
            decrypt=decrypt, query={"device_type": "{{deviceType}}", "limit": "10"},
            tests=OK + """\
pm.test('has buttons', () => pm.expect(pm.response.json().data.buttons).to.be.an('array'));
pm.test('versioned dictionary', () => pm.expect(pm.response.json().data.dictionary_version).to.be.a('number'));
pm.test('captures a next token for paging', () => {
    const t = pm.response.json().data.next_token;
    if (t) { pm.collectionVariables.set('nextToken', t); }
});
"""),
        req("Next page (token)", "GET", "/api/v1/ir/buttons", auth=auth, decrypt=decrypt,
            query={"device_type": "{{deviceType}}", "limit": "10",
                   "next_token": "{{nextToken}}"},
            tests=OK + """\
pm.test('paged response', () => pm.expect(pm.response.json().data.buttons).to.be.an('array'));
""", description="Uses the next_token captured by the previous request."),
        req("Get codes for a model", "GET", "/api/v1/ir/codes", auth=auth, decrypt=decrypt,
            query={"manufacturer": "{{manufacturer}}", "device_type": "{{deviceType}}",
                   "model_number": "{{modelNumber}}"},
            tests="""\
pm.test('200, or 404 when nothing has been learned yet', () =>
    pm.expect([200, 404]).to.include(pm.response.code));
""", description="The app reads codes with GET. Bulk download is POST and controller-only."),
    ]}


def rest_errors_folder(auth, decrypt):
    return [
        req("Missing required field  [expect 400]", "GET", "/api/v1/ir/models",
            auth=auth, decrypt=decrypt, query={"manufacturer": "{{manufacturer}}"},
            tests="pm.test('missing device_type refused', () => pm.response.to.have.status(400));"),
        req("Unsupported device type  [expect 400]", "GET", "/api/v1/ir/buttons",
            auth=auth, decrypt=decrypt, query={"device_type": "TOASTER"},
            tests="pm.test('unsupported category refused', () => pm.response.to.have.status(400));"),
        req("Bad pagination token  [expect 400]", "GET", "/api/v1/ir/manufacturers",
            auth=auth, decrypt=decrypt, query={"next_token": "v1.k1.garbage.sig"},
            tests="pm.test('token rejected', () => pm.response.to.have.status(400));"),
        req("Limit above maximum  [expect 400]", "GET", "/api/v1/ir/buttons",
            auth=auth, decrypt=decrypt, query={"device_type": "{{deviceType}}", "limit": "999"},
            tests="pm.test('limit bounds enforced', () => pm.response.to.have.status(400));"),
    ]


# ── controller folders (shared by local and dev) ──────────────────────────────
LEARN_OK = """\
pm.test('accepted for review (202)', () => pm.response.to.have.status(202));
pm.test('recorded as a submission', () => {
    const d = pm.response.json().data;
    pm.expect(d.action).to.eql('SUBMITTED');
    pm.expect(d.review_status).to.be.oneOf(['PENDING', 'APPROVED']);
    pm.collectionVariables.set('submissionId', d.submission_id);
});
"""

LEARN_OTHER_OK = """\
pm.test('accepted for review (202)', () => pm.response.to.have.status(202));
pm.test('a separate submission, waiting for review', () => {
    const d = pm.response.json().data;
    pm.expect(d.review_status).to.eql('PENDING');
    pm.expect(d.submission_id).to.not.eql(pm.collectionVariables.get('submissionId'));
    pm.collectionVariables.set('otherSubmissionId', d.submission_id);
});
"""


def controller_folders(auth, pm_auth=None):
    kw = dict(auth=auth, pm_auth=pm_auth)
    learn = {"name": "1. Controller: learn", "item": [
        learn_req("Learn a code  [new key]", body=LEARN, tests=LEARN_OK, **kw,
                  description="POST /api/v1/ir/codes/learn, signed by the controller. "
                              "The pre-request script mints a fresh Idempotency-Key."),
        learn_req("Replay same Idempotency-Key  [idempotent]", body=LEARN, pre=REPLAY_PRE,
                  tests="""\
pm.test('replay returns the stored outcome', () => pm.response.to.have.status(202));
pm.test('message mentions replay', () =>
    pm.expect(pm.response.json().message.toLowerCase()).to.include('replay'));
""", description="A retry after a timeout must never write twice.", **kw),
        learn_req("Different code for the same button  [202, own submission]", body=CONFLICT,
                  tests=LEARN_OTHER_OK, **kw,
                  description="Nothing is rejected at learn time: the different code "
                              "waits for a reviewer next to the first one."),
        learn_req("Key reuse, different payload  [expect 409]",
                  body=dict(LEARN, button_id="POWER_ON"), pre=REPLAY_PRE, tests="""\
pm.test('reuse refused', () => pm.response.to.have.status(409));
pm.test('idempotency conflict code', () =>
    pm.expect(pm.response.json().error.error_code).to.eql('IDEMPOTENCY_KEY_CONFLICT'));
""", **kw),
        learn_req("Invalid button for device  [expect 422]", body=dict(LEARN, button_id="TURBO"),
                  tests="pm.test('inapplicable button refused', () => pm.response.to.have.status(422));",
                  description="TURBO is an AC button and cannot be learned for a TV.", **kw),
        learn_req("Opaque code string  [expect 422]", body=dict(LEARN, button_code="E0E040BF"),
                  tests="pm.test('opaque string refused', () => pm.response.to.have.status(422));",
                  **kw),
        learn_req("Missing Idempotency-Key  [expect 400]", body=LEARN, pre=None, headers=None,
                  tests="pm.test('key required', () => pm.response.to.have.status(400));", **kw),
    ]}
    download = {"name": "3. Controller: download", "item": [
        download_req("Download a model", MODEL, tests="""\
pm.test('status is 200', () => pm.response.to.have.status(200));
pm.test('codes returned', () => pm.expect(pm.response.json().data.codes).to.be.an('array'));
pm.test('counts reported', () => pm.expect(pm.response.json().data.total_codes).to.be.a('number'));
""", description="POST /api/v1/ir/codes/download, signed by the controller. "
                 "Encrypted to the controller's key when encryption is on.", **kw),
        download_req("Download after a cursor", dict(MODEL, after_operation_id=0), tests="""\
pm.test('cursor accepted', () => pm.response.to.have.status(200));
""", description="after_operation_id returns only codes after it (resume a download).", **kw),
        download_req("Unknown model  [expect 404]",
                     {"manufacturer": "Nobody", "device_type": "TV", "model_number": "X1"},
                     tests="pm.test('not found', () => pm.response.to.have.status(404));", **kw),
    ]}
    return [learn, download]


# ── reviewer folder (shared by local and dev) ─────────────────────────────────
def sub_req(name, method, suffix, auth, body=None, tests="", description=""):
    return req(name, method, "/api/v1/ir/submissions" + suffix, body=body, auth=auth,
               tests=tests, description=description, decrypt=False)


def review_folder(auth):
    return {"name": "2. Reviewer: approve or reject", "description": (
        "Learned codes wait here until a reviewer decides. Only users in the "
        "Cognito group `admin` may call these routes; anyone else gets 403 "
        "REVIEWER_NOT_AUTHORIZED. Approve writes the code to the master table; "
        "until then download and the catalog do not show it."), "item": [
        sub_req("List pending submissions", "GET", "?status=PENDING", auth, tests="""\
pm.test('status is 200', () => pm.response.to.have.status(200));
pm.test('the different code is waiting', () => {
    const ids = pm.response.json().data.submissions.map(s => s.submission_id);
    pm.expect(ids).to.include(pm.collectionVariables.get('otherSubmissionId'));
});
"""),
        sub_req("Submission detail", "GET", "/{{otherSubmissionId}}", auth, tests="""\
pm.test('status is 200', () => pm.response.to.have.status(200));
pm.test('shows the code and how it compares to the master', () => {
    const d = pm.response.json().data;
    pm.expect(d.button_code).to.be.an('object');
    pm.expect(d.master_comparison).to.be.oneOf(
        ['NO_MASTER', 'SAME_AS_MASTER', 'DIFFERS_FROM_MASTER']);
});
"""),
        sub_req("Approve the learned code", "POST", "/{{submissionId}}/approve", auth,
                body={"note": "verified with the remote"}, tests="""\
// 409 on a re-run: the same code was approved by an earlier run.
pm.test('approved, or already approved earlier', () =>
    pm.expect([200, 409]).to.include(pm.response.code));
pm.test('written to the master table', () => {
    const b = pm.response.json();
    if (pm.response.code === 200) {
        pm.expect(b.data.review_status).to.eql('APPROVED');
        pm.expect(b.data.master_action).to.be.oneOf(['INSERTED', 'ALREADY_MASTER']);
    } else {
        pm.expect(b.error.error_code).to.eql('SUBMISSION_ALREADY_REVIEWED');
    }
});
""", description="Approve copies the code into the master table and the catalog."),
        sub_req("Approve a different code over the master  [expect 409]", "POST",
                "/{{otherSubmissionId}}/approve", auth, body={}, tests="""\
pm.test('refused with 409', () => pm.response.to.have.status(409));
pm.test('MASTER_CODE_EXISTS, with both codes', () => {
    const e = pm.response.json().error;
    pm.expect(e.error_code).to.eql('MASTER_CODE_EXISTS');
    pm.expect(e.details.master_code).to.be.an('object');
    pm.expect(e.details.submitted_code).to.be.an('object');
});
""", description="Replacing a master needs \"replace_master\": true. Without it the "
                 "reviewer sees both codes and decides."),
        sub_req("Reject without a reason  [expect 400]", "POST",
                "/{{otherSubmissionId}}/reject", auth, body={}, tests="""\
pm.test('reason required', () => pm.response.to.have.status(400));
"""),
        sub_req("Reject the different code", "POST", "/{{otherSubmissionId}}/reject", auth,
                body={"reason": "wrong button captured"}, tests="""\
pm.test('status is 200', () => pm.response.to.have.status(200));
pm.test('rejected', () =>
    pm.expect(pm.response.json().data.review_status).to.eql('REJECTED'));
""", description="The master is untouched. Learning the same code again puts it back "
                 "in the queue."),
        sub_req("Unknown submission  [expect 404]", "GET", "/" + "0" * 32, auth, tests="""\
pm.test('not found', () => pm.response.to.have.status(404));
pm.test('SUBMISSION_NOT_FOUND', () =>
    pm.expect(pm.response.json().error.error_code).to.eql('SUBMISSION_NOT_FOUND'));
"""),
    ]}


NOT_REVIEWER = """\
pm.test('refused with 403', () => pm.response.to.have.status(403));
pm.test('REVIEWER_NOT_AUTHORIZED', () =>
    pm.expect(pm.response.json().error.error_code).to.eql('REVIEWER_NOT_AUTHORIZED'));
"""


# ── local collection ──────────────────────────────────────────────────────────
LOCAL_REVIEWER = hdr(("X-Local-Sub", "{{reviewerUser}}"), ("X-Local-Groups", "admin"))
_local_learn, _local_download = controller_folders(LOCAL_CONTROLLER)
_local_catalog = catalog_folder(LOCAL_USER, True)
_local_catalog["name"] = "4. App: catalog (REST, signed-in user)"
local_items = [
    _local_learn,
    review_folder(LOCAL_REVIEWER),
    _local_download,
    _local_catalog,
    {"name": "5. Security", "item": [
        sub_req("App user (not a reviewer) lists submissions  [expect 403]", "GET", "",
                LOCAL_USER, tests=NOT_REVIEWER),
        learn_req("Signed with another IAM role  [expect 401]", body=LEARN,
                  headers=IDEM + [("X-Local-Role", "digilux-iot-device-role")], tests="""\
pm.test('refused', () => pm.response.to.have.status(401));
""", description="Only the IR controller role counts, whatever else may invoke the API."),
        learn_req("Signer is not a certificate  [expect 401]", body=LEARN,
                  auth=hdr(("X-Local-Certificate", "console-user")),
                  tests="pm.test('refused', () => pm.response.to.have.status(401));"),
        learn_req("Unsigned request  [expect 403]", body=LEARN, auth=[],
                  tests="pm.test('API Gateway refuses', () => pm.response.to.have.status(403));"),
        learn_req("App user tries to learn  [expect 403]", body=LEARN, auth=LOCAL_USER,
                  tests="pm.test('API Gateway refuses', () => pm.response.to.have.status(403));",
                  description="A Cognito token is not an AWS signature; the route refuses it."),
        download_req("App user tries bulk download  [expect 403]", MODEL, auth=LOCAL_USER,
                     tests="pm.test('API Gateway refuses', () => pm.response.to.have.status(403));"),
    ]},
    {"name": "6. Errors and limits", "item": rest_errors_folder(LOCAL_USER, True)},
]

local_collection = {
    "info": {
        "name": "Digilux IR (local harness)",
        "description": (
            "Exercises the IR service against `tools/local_api.py`.\n\n"
            "```\n./.venv/bin/python tools/local_api.py --encrypt --verify --rate-limit\n```\n\n"
            "**Three callers, as in production:**\n"
            "- *Controller* (folders 1, 3): `POST /codes/learn` (202, waits for review) "
            "and `/codes/download` (approved codes only). "
            "`X-Local-Certificate` names the controller whose certificate signed; the "
            "harness passes the identity API Gateway would, and the real Lambda proves "
            "the certificate maps to that controller. Replies are JWE-encrypted with "
            "`--encrypt`; the collection decrypts them in the Postman app (newman has "
            "no WebCrypto, so run newman without `--encrypt`).\n"
            "- *Reviewer* (folder 2): approves or rejects learned codes. "
            "`X-Local-Groups: admin` stands for the token's group claim.\n"
            "- *App user* (folder 4): GETs with a signed-in user.\n\n"
            "Run the folders in order: learn creates submissions, folder 2 approves "
            "one, and only then do download and the catalog return it."
        ),
        "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
    },
    "item": local_items, "event": [], "variable": [],
}
local_env = {
    "name": "Digilux IR local",
    "values": [
        {"key": "baseUrl", "value": "http://127.0.0.1:8000", "type": "default", "enabled": True},
        {"key": "appUser", "value": "demo-user", "type": "default", "enabled": True},
        {"key": "reviewerUser", "value": "demo-reviewer", "type": "default", "enabled": True},
        {"key": "controllerId", "value": "demo-controller", "type": "default", "enabled": True},
        {"key": "manufacturer", "value": "Samsung", "type": "default", "enabled": True},
        {"key": "deviceType", "value": "TV", "type": "default", "enabled": True},
        {"key": "modelNumber", "value": "UA43AU7700", "type": "default", "enabled": True},
        {"key": "encryptionKeyB64", "value": "a2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2s",
         "type": "secret", "enabled": True},
    ],
    "_postman_variable_scope": "environment",
}

# No fixed ids anywhere: Postman refuses an import whose id is already in the
# workspace (an earlier import) or repeated within one import. Without ids,
# every import is a fresh item; delete the older copy in Postman.
# ── dev collection (deployed API) ─────────────────────────────────────────────
# Runs with no manual steps: a collection-level pre-request script signs the app
# user in (Cognito) and fetches controller credentials (IoT credentials
# provider) whenever a request needs them and what is stored has expired.
AUTO_AUTH = """
// Automatic authentication for every request in this collection.
//   app requests (Authorization: {{idToken}})  -> Cognito sign-in with
//       username/password, cached until the ID token is near expiry
//   controller requests (AWS Signature auth)    -> AWS credentials from the
//       IoT credentials provider, cached until near expiry. Fetching them needs
//       the controller certificate: either configured in Postman (Settings ->
//       Certificates) or pre-filled by tools/dev_test_controller.py postman-env.
const get = (k) => pm.variables.get(k);
const store = (k, v) => {
    if (pm.environment && pm.environment.name) { pm.environment.set(k, v); }
    else { pm.collectionVariables.set(k, v); }
};
const SKEW_MS = 2 * 60 * 1000;

function jwtExpiryMs(token) {
    try {
        let part = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
        while (part.length % 4) { part += '='; }
        return JSON.parse(atob(part)).exp * 1000;
    } catch (e) { return 0; }
}

const isController = !!(pm.request.auth && pm.request.auth.type === 'awsv4');
const authHeader = pm.request.headers.get('Authorization') || '';
// Reviewer requests carry {{reviewerIdToken}} (a login in the "admin" group);
// other app requests carry {{idToken}}.
const login = isController ? null
    : authHeader.indexOf('reviewerIdToken') >= 0
        ? { token: 'reviewerIdToken', user: 'reviewerUsername', pass: 'reviewerPassword' }
    : authHeader.indexOf('idToken') >= 0
        ? { token: 'idToken', user: 'username', pass: 'password' } : null;

if (login) {
    const token = get(login.token);
    if (!token || jwtExpiryMs(token) - Date.now() < SKEW_MS) {
        if (!get(login.user) || !get(login.pass)) {
            throw new Error('This request needs a login: set ' + login.user + ' and '
                + login.pass + ' (collection Variables tab, or the environment).');
        }
        pm.sendRequest({
            url: 'https://cognito-idp.' + get('region') + '.amazonaws.com/',
            method: 'POST',
            header: { 'Content-Type': 'application/x-amz-json-1.1',
                      'X-Amz-Target': 'AWSCognitoIdentityProviderService.InitiateAuth' },
            body: { mode: 'raw', raw: JSON.stringify({
                AuthFlow: 'USER_PASSWORD_AUTH', ClientId: get('cognitoClientId'),
                AuthParameters: { USERNAME: get(login.user), PASSWORD: get(login.pass) } }) }
        }, (err, res) => {
            const r = !err && res.code === 200 && res.json().AuthenticationResult;
            if (r && r.IdToken) { store(login.token, r.IdToken); console.log('signed in as', get(login.user)); }
            else { console.error('Cognito sign-in failed', err || res.code, res && res.text()); }
        });
    }
}

if (isController) {
    const expires = Date.parse(get('credentialsExpire') || '') || 0;
    if (!get('accessKeyId') || expires - Date.now() < SKEW_MS) {
        pm.sendRequest({
            url: 'https://' + get('credentialsEndpoint') + '/role-aliases/' + get('roleAlias') + '/credentials',
            method: 'GET',
            header: { 'x-amzn-iot-thingname': get('controllerId') }
        }, (err, res) => {
            if (!err && res.code === 200) {
                const c = res.json().credentials;
                store('accessKeyId', c.accessKeyId);
                store('secretAccessKey', c.secretAccessKey);
                store('sessionToken', c.sessionToken);
                store('credentialsExpire', c.expiration);
                console.log('controller credentials refreshed until', c.expiration);
            } else {
                console.error('Controller credentials unavailable (' + (err || res.code) + '). '
                    + 'Configure the controller certificate for ' + get('credentialsEndpoint')
                    + ' in Postman Settings -> Certificates, or re-run '
                    + 'tools/dev_test_controller.py postman-env and re-import the environment.');
            }
        });
    }
}
"""

DEV_DEFAULTS = [
    ("baseUrl", "https://mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com/dev", "default"),
    ("region", "ap-south-1", "default"),
    ("cognitoClientId", "q7189jitfkk4ttesepkgls491", "default"),
    ("username", "", "default"),
    ("password", "", "secret"),
    ("idToken", "", "secret"),
    # A login in the Cognito group "admin" (the reviewer group), for folder 2.
    ("reviewerUsername", "", "default"),
    ("reviewerPassword", "", "secret"),
    ("reviewerIdToken", "", "secret"),
    ("credentialsEndpoint", "c27s7gu7mesr0.credentials.iot.ap-south-1.amazonaws.com", "default"),
    ("roleAlias", "digilux-ir-controller", "default"),
    ("controllerId", "ir-test-controller", "default"),
    ("accessKeyId", "", "secret"),
    ("secretAccessKey", "", "secret"),
    ("sessionToken", "", "secret"),
    ("credentialsExpire", "", "default"),
    ("encryptionKeyB64", "", "secret"),
    # A clearly-test model, so dev runs never touch real catalog entries.
    ("manufacturer", "DigiluxTest", "default"),
    ("deviceType", "TV", "default"),
    ("modelNumber", "IR-POSTMAN-1", "default"),
]

DEV_REVIEWER = hdr(("Authorization", "{{reviewerIdToken}}"))
learn_folder, download_folder = controller_folders([], pm_auth=AWS_SIGV4)
app_folder = catalog_folder(DEV_USER, False)
app_folder["name"] = "4. App: catalog (Cognito, signed-in user)"

dev_items = [
    learn_folder,
    review_folder(DEV_REVIEWER),
    download_folder,
    app_folder,
    {"name": "5. Security and errors", "item": [
        sub_req("App user (not a reviewer) lists submissions  [expect 403]", "GET", "",
                DEV_USER, tests=NOT_REVIEWER,
                description="The `username` login must NOT be in the admin group."),
        req("No token  [expect 401]", "GET", "/api/v1/ir/manufacturers", decrypt=False,
            tests="pm.test('API Gateway refuses', () => pm.response.to.have.status(401));"),
        learn_req("App token on the learn route  [expect 403]", body=LEARN, auth=DEV_USER,
                  decrypt=False,
                  tests="pm.test('API Gateway refuses', () => pm.response.to.have.status(403));",
                  description="Learn needs an AWS signature; a Cognito token is refused "
                              "by API Gateway before any code runs."),
        download_req("App token on bulk download  [expect 403]", MODEL, auth=DEV_USER,
                     decrypt=False,
                     tests="pm.test('API Gateway refuses', () => pm.response.to.have.status(403));"),
        *rest_errors_folder(DEV_USER, False),
    ]},
]
dev_collection = {
    "info": {
        "name": "Digilux IR (dev)",
        "description": (
            "The deployed IR API in the dev account. **Import and run**: "
            "authentication is automatic.\n\n"
            "- **App requests** (folders 4, 5): set `username` / `password` once "
            "(an app user who is NOT in the `admin` group) in the collection's "
            "Variables tab. The collection signs in and renews the token itself.\n"
            "- **Reviewer requests** (folder 2): set `reviewerUsername` / "
            "`reviewerPassword` to a user in the Cognito group `admin`.\n"
            "- **Controller requests** (folders 1, 3): signed with AWS credentials "
            "issued for the controller certificate. Easiest: run "
            "`tools/dev_test_controller.py postman-env` and import the environment it "
            "writes (it also fills the app login and the decryption key). Or add the "
            "controller certificate in Postman Settings -> Certificates for host "
            "`c27s7gu7mesr0.credentials.iot.ap-south-1.amazonaws.com` and the "
            "collection fetches credentials itself.\n\n"
            "Response encryption is off in dev, so responses are plain JSON. If it is "
            "switched on, controller responses are encrypted to the controller's key "
            "and, with `encryptionKeyB64` set, decrypted before the tests run.\n\n"
            "Run order: folders 1 -> 5. A learned code reaches download only after "
            "folder 2 approves it."
        ),
        "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
    },
    "item": dev_items,
    "event": [{"listen": "prerequest",
               "script": {"type": "text/javascript", "exec": AUTO_AUTH.strip().splitlines()}}],
    "variable": [{"key": k, "value": v, "type": "string"} for k, v, _ in DEV_DEFAULTS],
}
dev_env = {
    "name": "Digilux IR dev",
    "values": [{"key": k, "value": v, "type": t, "enabled": True} for k, v, t in DEV_DEFAULTS],
    "_postman_variable_scope": "environment",
}

# The local collection also carries its defaults, so it runs with no environment.
local_collection["variable"] = [{"key": e["key"], "value": e["value"], "type": "string"}
                                for e in local_env["values"]]

out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "postman")
os.makedirs(out, exist_ok=True)
for stem, coll, env in (("digilux-ir-local", local_collection, local_env),
                        ("digilux-ir-dev", dev_collection, dev_env)):
    with open(os.path.join(out, f"{stem}.postman_collection.json"), "w") as f:
        json.dump(coll, f, indent=2)
    with open(os.path.join(out, f"{stem}.postman_environment.json"), "w") as f:
        json.dump(env, f, indent=2)
    count = sum(len(folder["item"]) for folder in coll["item"])
    print(f"wrote {stem}: {count} requests")
