#!/usr/bin/env python3
"""Regenerate the Postman collection and environment.

    ./.venv/bin/python tools/build_postman.py

Writes two collections + environments under postman/:
  digilux-ir-local  everything, against tools/local_api.py (app + controller)
  digilux-ir-dev    the deployed API: the app (Cognito) and a controller
                    (AWS signature from certificate-issued credentials)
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
const env = pm.environment;
const keyB64 = env.get('encryptionKeyB64');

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
                env.set('lastDecrypted', text);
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
if (!pm.environment.get(varName)) {
    pm.environment.set(varName,
        'pm-' + Date.now() + '-' + Math.floor(Math.random() * 1e6));
}
pm.variables.set('idemKey', pm.environment.get(varName));
"""

REPLAY_PRE = """
// Reuse the key minted by "Learn a code  [new key]" so this call is a replay.
const prior = pm.environment.get('idemKey:Learn a code  [new key]');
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
""", description="Any signed-in user may read. No Cognito groups are needed."),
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
    if (t) { pm.environment.set('nextToken', t); }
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
pm.test('accepted', () => pm.expect([201, 200]).to.include(pm.response.code));
pm.test('action is reported', () =>
    pm.expect(pm.response.json().data.action).to.be.oneOf(['INSERTED', 'UPDATED']));
"""


def controller_folders(auth, pm_auth=None):
    kw = dict(auth=auth, pm_auth=pm_auth)
    learn = {"name": "1. Controller: learn", "item": [
        learn_req("Learn a code  [new key]", body=LEARN, tests=LEARN_OK, **kw,
                  description="POST /api/v1/ir/codes/learn, signed by the controller. "
                              "The pre-request script mints a fresh Idempotency-Key."),
        learn_req("Replay same Idempotency-Key  [idempotent]", body=LEARN, pre=REPLAY_PRE,
                  tests="""\
pm.test('replay returns the stored outcome', () =>
    pm.expect([200, 201]).to.include(pm.response.code));
pm.test('message mentions replay', () =>
    pm.expect(pm.response.json().message.toLowerCase()).to.include('replay'));
""", description="A retry after a timeout must never write twice.", **kw),
        learn_req("Conflict  [different code, expect 409]", body=CONFLICT, tests="""\
pm.test('rejected with 409', () => pm.response.to.have.status(409));
pm.test('RED severity', () => pm.expect(pm.response.json().error.details.severity).to.eql('RED'));
""", **kw),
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
    download = {"name": "2. Controller: download", "item": [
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


# ── local collection ──────────────────────────────────────────────────────────
local_items = [
    *controller_folders(LOCAL_CONTROLLER),
    catalog_folder(LOCAL_USER, True),
    {"name": "4. Security", "item": [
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
    {"name": "5. Errors and limits", "item": rest_errors_folder(LOCAL_USER, True)},
]

local_collection = {
    "info": {
        "_postman_id": uid(),
        "name": "Digilux IR (local harness)",
        "description": (
            "Exercises the IR service against `tools/local_api.py`.\n\n"
            "```\n./.venv/bin/python tools/local_api.py --encrypt --verify --rate-limit\n```\n\n"
            "**Two callers, as in production:**\n"
            "- *Controller* (folders 1-2): `POST /codes/learn` and `/codes/download`. "
            "`X-Local-Certificate` names the controller whose certificate signed; the "
            "harness passes the identity API Gateway would, and the real Lambda proves "
            "the certificate maps to that controller. Replies are JWE-encrypted with "
            "`--encrypt`; the collection decrypts them.\n"
            "- *App user* (folder 3): GETs with a signed-in user. No groups.\n\n"
            "Run the folders in order: the learn requests create the data the reads use."
        ),
        "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
    },
    "item": local_items, "event": [], "variable": [],
}
local_env = {
    "id": uid(), "name": "Digilux IR local",
    "values": [
        {"key": "baseUrl", "value": "http://127.0.0.1:8000", "type": "default", "enabled": True},
        {"key": "appUser", "value": "demo-user", "type": "default", "enabled": True},
        {"key": "controllerId", "value": "demo-controller", "type": "default", "enabled": True},
        {"key": "manufacturer", "value": "Samsung", "type": "default", "enabled": True},
        {"key": "deviceType", "value": "TV", "type": "default", "enabled": True},
        {"key": "modelNumber", "value": "UA43AU7700", "type": "default", "enabled": True},
        {"key": "encryptionKeyB64", "value": "a2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2s",
         "type": "secret", "enabled": True},
        {"key": "nextToken", "value": "", "type": "default", "enabled": True},
        {"key": "lastDecrypted", "value": "", "type": "default", "enabled": True},
    ],
    "_postman_variable_scope": "environment",
}

# ── dev collection (deployed REST API) ────────────────────────────────────────
SIGN_IN_TESTS = """\
pm.test('signed in', () => pm.response.to.have.status(200));
pm.test('ID token captured', () => {
    const r = pm.response.json().AuthenticationResult;
    pm.expect(r && r.IdToken).to.be.a('string');
    pm.environment.set('idToken', r.IdToken);
});
"""
sign_in = {
    "name": "Sign in (Cognito) -> idToken",
    "request": {
        "method": "POST",
        "header": hdr(("Content-Type", "application/x-amz-json-1.1"),
                      ("X-Amz-Target", "AWSCognitoIdentityProviderService.InitiateAuth")),
        "url": {"raw": "https://cognito-idp.{{region}}.amazonaws.com/",
                "protocol": "https", "host": ["cognito-idp", "{{region}}", "amazonaws", "com"],
                "path": [""]},
        "body": {"mode": "raw", "raw": json.dumps({
            "AuthFlow": "USER_PASSWORD_AUTH", "ClientId": "{{cognitoClientId}}",
            "AuthParameters": {"USERNAME": "{{username}}", "PASSWORD": "{{password}}"}},
            indent=2)},
        "description": "Uses the platform's `digilux` app client (password sign-in "
                       "enabled, no client secret). Any existing app user works; "
                       "IR needs no groups. Stores the ID token in {{idToken}}.",
    },
    "event": [{"listen": "test", "script": {"type": "text/javascript",
                                            "exec": SIGN_IN_TESTS.strip().splitlines()}}],
}
CREDENTIALS_TESTS = """\
pm.test('credentials issued for the certificate', () => pm.response.to.have.status(200));
pm.test('stored for signing', () => {
    const c = pm.response.json().credentials;
    pm.expect(c && c.accessKeyId).to.be.a('string');
    pm.environment.set('accessKeyId', c.accessKeyId);
    pm.environment.set('secretAccessKey', c.secretAccessKey);
    pm.environment.set('sessionToken', c.sessionToken);
    pm.environment.set('credentialsExpire', c.expiration);
});
"""
get_credentials = {
    "name": "Get controller credentials (certificate)",
    "request": {
        "method": "GET",
        "header": hdr(("x-amzn-iot-thingname", "{{controllerId}}")),
        "url": {"raw": "https://{{credentialsEndpoint}}/role-aliases/{{roleAlias}}/credentials",
                "protocol": "https", "host": ["{{credentialsEndpoint}}"],
                "path": ["role-aliases", "{{roleAlias}}", "credentials"]},
        "description": (
            "Mutual TLS: Postman must present the controller's certificate. In Postman "
            "Settings -> Certificates, add a client certificate for host "
            "`c27s7gu7mesr0.credentials.iot.ap-south-1.amazonaws.com` (CRT = device.crt, "
            "KEY = device.key). Stores short-lived AWS credentials (1 hour) used by the "
            "controller requests' AWS Signature auth."),
    },
    "event": [{"listen": "test", "script": {"type": "text/javascript",
                                            "exec": CREDENTIALS_TESTS.strip().splitlines()}}],
}
dev_controller = controller_folders([], pm_auth=AWS_SIGV4)
dev_controller[0]["name"] = "3. Controller: learn (needs a controller certificate)"
dev_controller[1]["name"] = "4. Controller: download"
dev_items = [
    {"name": "0. Sign in (app)", "item": [sign_in]},
    {"name": "1. Controller credentials", "item": [get_credentials]},
    catalog_folder(DEV_USER, False),
    *dev_controller,
    {"name": "5. Security and errors", "item": [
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
        "_postman_id": uid(),
        "name": "Digilux IR (dev, deployed REST API)",
        "description": (
            "Tests the deployed IR API in the dev account.\n\n"
            "**App** (folders 0, 2): fill `username` / `password` (any existing user of "
            "the platform pool), run *0. Sign in*, then the reads.\n\n"
            "**Controller** (folders 1, 3, 4): needs a registered controller's "
            "certificate. Add it in Postman Settings -> Certificates for the credentials "
            "host, set `controllerId` to its thing name, run *1. Controller "
            "credentials*, then learn/download (signed with Postman's AWS Signature "
            "auth). Responses are encrypted to the controller's key; set "
            "`encryptionKeyB64` to decrypt them.\n\n"
            "The repository starts empty: lists return [] and codes return 404 until a "
            "controller has learned something."
        ),
        "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
    },
    "item": dev_items, "event": [], "variable": [],
}
dev_env = {
    "id": uid(), "name": "Digilux IR dev",
    "values": [
        {"key": "baseUrl", "value": "https://mv3dd0bnf7.execute-api.ap-south-1.amazonaws.com/dev",
         "type": "default", "enabled": True},
        {"key": "region", "value": "ap-south-1", "type": "default", "enabled": True},
        {"key": "cognitoClientId", "value": "q7189jitfkk4ttesepkgls491", "type": "default", "enabled": True},
        {"key": "username", "value": "", "type": "default", "enabled": True},
        {"key": "password", "value": "", "type": "secret", "enabled": True},
        {"key": "idToken", "value": "", "type": "secret", "enabled": True},
        {"key": "manufacturer", "value": "Samsung", "type": "default", "enabled": True},
        {"key": "deviceType", "value": "TV", "type": "default", "enabled": True},
        {"key": "modelNumber", "value": "UA43AU7700", "type": "default", "enabled": True},
        {"key": "nextToken", "value": "", "type": "default", "enabled": True},
        {"key": "credentialsEndpoint",
         "value": "c27s7gu7mesr0.credentials.iot.ap-south-1.amazonaws.com",
         "type": "default", "enabled": True},
        {"key": "roleAlias", "value": "digilux-ir-controller", "type": "default", "enabled": True},
        {"key": "controllerId", "value": "", "type": "default", "enabled": True},
        {"key": "accessKeyId", "value": "", "type": "secret", "enabled": True},
        {"key": "secretAccessKey", "value": "", "type": "secret", "enabled": True},
        {"key": "sessionToken", "value": "", "type": "secret", "enabled": True},
        {"key": "credentialsExpire", "value": "", "type": "default", "enabled": True},
        {"key": "encryptionKeyB64", "value": "", "type": "secret", "enabled": True},
        {"key": "lastDecrypted", "value": "", "type": "default", "enabled": True},
    ],
    "_postman_variable_scope": "environment",
}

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
