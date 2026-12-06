#!/usr/bin/env python3
"""Regenerate the Postman collection and environment.

    ./.venv/bin/python tools/build_postman.py

Writes two collections + environments under postman/:
  digilux-ir-local  everything, against tools/local_api.py (REST + simulated MQTT)
  digilux-ir-dev    the deployed REST API, as a signed-in app user (Cognito)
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
# Local harness: an app user is X-Local-Sub; a controller request goes to the
# simulated MQTT endpoint. Dev: an app user sends the Cognito ID token.
LOCAL_USER = hdr(("X-Local-Sub", "{{appUser}}"))
DEV_USER = hdr(("Authorization", "{{idToken}}"))


def req(name, method, path, query=None, body=None, raw_body=None, auth=None,
        extra_headers=None, pre=None, tests="", description="", decrypt=True):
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


def mqtt(name, operation, body=None, raw_body=None, **kwargs):
    """A controller request through the harness's simulated IoT rule."""
    return req(name, "POST",
               f"/local/mqtt/controllers/{{{{controllerId}}}}/ir/{operation}/request",
               body=body, raw_body=raw_body, **kwargs)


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
""", description="The app reads codes with GET. Bulk download is controller-only (MQTT)."),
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


# ── local collection ──────────────────────────────────────────────────────────
local_items = [
    {"name": "1. Controller: learn (MQTT)", "item": [
        mqtt("Learn a code  [new key]", "learn",
             body=dict({"request_id": "{{idemKey}}"}, **LEARN), pre=PRE_LEARN, tests="""\
pm.test('accepted', () => pm.expect([201, 200]).to.include(pm.response.code));
pm.test('reply on the controller topic', () =>
    pm.expect(pm.response.headers.get('X-Mqtt-Topic')).to.eql(
        'controllers/' + pm.environment.get('controllerId') + '/ir/learn/response'));
pm.test('action is reported', () =>
    pm.expect(pm.response.json().data.action).to.be.oneOf(['INSERTED', 'UPDATED']));
""", description="Published to controllers/{id}/ir/learn/request. request_id is also "
                 "the idempotency key; the pre-request script mints a fresh one."),
        mqtt("Replay same request_id  [idempotent]", "learn",
             body=dict({"request_id": "{{idemKey}}"}, **LEARN), pre=REPLAY_PRE, tests="""\
pm.test('replay returns the stored outcome', () =>
    pm.expect([200, 201]).to.include(pm.response.code));
pm.test('message mentions replay', () =>
    pm.expect(pm.response.json().message.toLowerCase()).to.include('replay'));
""", description="MQTT QoS 1 can redeliver; the same request_id never writes twice."),
        mqtt("Conflict  [different code, expect 409]", "learn",
             body=dict({"request_id": "{{idemKey}}"}, **CONFLICT), pre=PRE_LEARN, tests="""\
pm.test('rejected with 409', () => pm.response.to.have.status(409));
pm.test('RED severity', () => pm.expect(pm.response.json().error.details.severity).to.eql('RED'));
"""),
        mqtt("request_id reuse, different payload  [expect 409]", "learn",
             body=dict({"request_id": "{{idemKey}}"}, **dict(LEARN, button_id="POWER_ON")),
             pre=REPLAY_PRE, tests="""\
pm.test('reuse refused', () => pm.response.to.have.status(409));
pm.test('idempotency conflict code', () =>
    pm.expect(pm.response.json().error.error_code).to.eql('IDEMPOTENCY_KEY_CONFLICT'));
"""),
        mqtt("Invalid button for device  [expect 422]", "learn",
             body=dict({"request_id": "{{idemKey}}"}, **dict(LEARN, button_id="TURBO")),
             pre=PRE_LEARN,
             tests="pm.test('inapplicable button refused', () => pm.response.to.have.status(422));",
             description="TURBO is an AC button and cannot be learned for a TV."),
        mqtt("Opaque code string  [expect 422]", "learn",
             body=dict({"request_id": "{{idemKey}}"}, **dict(LEARN, button_code="E0E040BF")),
             pre=PRE_LEARN,
             tests="pm.test('opaque string refused', () => pm.response.to.have.status(422));"),
        mqtt("Short request_id  [expect 400]", "learn",
             body=dict({"request_id": "short"}, **LEARN),
             tests="pm.test('request_id too short', () => pm.response.to.have.status(400));"),
        mqtt("Message is not JSON  [expect 400]", "learn", raw_body="not json",
             tests="pm.test('non-JSON message refused', () => pm.response.to.have.status(400));"),
    ]},
    {"name": "2. Controller: download (MQTT)", "item": [
        mqtt("Download a model  [first chunk]", "codes",
             body=dict({"request_id": "pm-download-0001"}, **MODEL), tests="""\
pm.test('status is 200', () => pm.response.to.have.status(200));
pm.test('codes returned', () => pm.expect(pm.response.json().data.codes).to.be.an('array'));
pm.test('chunk metadata present', () => {
    const d = pm.response.json().data;
    pm.expect(d.complete).to.be.a('boolean');
    pm.expect(d.total_codes).to.be.a('number');
    pm.environment.set('nextCursor', d.next_after_operation_id === null ? '' : d.next_after_operation_id);
});
pm.test('fits one MQTT message', () =>
    pm.expect(Number(pm.response.headers.get('X-Mqtt-Bytes'))).to.be.below(131072));
""", description="Replies are chunked to fit MQTT's 128 KB limit. Repeat with "
                 "after_operation_id = next_after_operation_id until complete is true."),
        mqtt("Download next chunk  [cursor]", "codes",
             body=dict({"request_id": "pm-download-0002", "after_operation_id": 0}, **MODEL),
             tests="""\
pm.test('cursor accepted', () => pm.expect([200, 404]).to.include(pm.response.code));
""", description="after_operation_id 0 returns from the first code onwards."),
        mqtt("Unknown model  [expect 404]", "codes",
             body={"request_id": "pm-download-0003", "manufacturer": "Nobody",
                   "device_type": "TV", "model_number": "X1"},
             tests="pm.test('not found', () => pm.response.to.have.status(404));"),
    ]},
    catalog_folder(LOCAL_USER, True),
    {"name": "4. Security", "item": [
        mqtt("Learn with another controller's certificate  [no reply]", "learn",
             body=dict({"request_id": "pm-spoof-00001"}, **LEARN),
             extra_headers=[("X-Local-Certificate", "other-controller")], tests="""\
pm.test('dropped without a reply', () => pm.response.to.have.status(202));
pm.test('nothing was published', () => pm.expect(pm.response.json().published).to.eql(false));
""", description="The topic names demo-controller but the certificate belongs to "
                 "other-controller. The device Lambda audits and drops it."),
        mqtt("Non-certificate sender  [no reply]", "learn",
             body=dict({"request_id": "pm-spoof-00002"}, **LEARN),
             extra_headers=[("X-Local-Certificate", "AIDAEXAMPLE:console")], tests="""\
pm.test('dropped without a reply', () => pm.response.to.have.status(202));
""", description="IAM users and the console MQTT client are not controllers."),
        req("REST learn route is gone  [expect 404]", "POST", "/api/v1/ir/codes/learn",
            auth=LOCAL_USER, body=LEARN,
            tests="pm.test('no REST learn', () => pm.response.to.have.status(404));",
            description="Learning is MQTT-only; a user token can never learn."),
        req("REST bulk download is gone  [expect 404]", "POST", "/api/v1/ir/codes/download",
            auth=LOCAL_USER, body=MODEL,
            tests="pm.test('no REST bulk download', () => pm.response.to.have.status(404));"),
    ]},
    {"name": "5. Errors and limits (REST)", "item": rest_errors_folder(LOCAL_USER, True)},
]

local_collection = {
    "info": {
        "_postman_id": uid(),
        "name": "Digilux IR (local harness)",
        "description": (
            "Exercises the IR service against `tools/local_api.py`.\n\n"
            "```\n./.venv/bin/python tools/local_api.py --encrypt --verify --rate-limit\n```\n\n"
            "**Two callers, as in production:**\n"
            "- *Controller* (folders 1-2): MQTT, simulated at "
            "`/local/mqtt/controllers/{id}/ir/{learn|codes}/request`. The harness runs "
            "the real device Lambda, including the certificate-to-controller check. "
            "Replies are JWE-encrypted with `--encrypt`; the collection decrypts them.\n"
            "- *App user* (folder 3): REST GETs with a signed-in user. No groups.\n\n"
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
        {"key": "nextCursor", "value": "", "type": "default", "enabled": True},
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
dev_items = [
    {"name": "0. Sign in", "item": [sign_in]},
    catalog_folder(DEV_USER, False),
    {"name": "2. Security and errors", "item": [
        req("No token  [expect 401]", "GET", "/api/v1/ir/manufacturers", decrypt=False,
            tests="pm.test('API Gateway refuses', () => pm.response.to.have.status(401));"),
        req("REST learn route is gone  [expect 403/404]", "POST", "/api/v1/ir/codes/learn",
            auth=DEV_USER, body=LEARN, decrypt=False,
            tests="pm.test('no REST learn', () => pm.expect([403, 404]).to.include(pm.response.code));",
            description="API Gateway answers 403 'Missing Authentication Token' for an "
                        "undefined route."),
        *rest_errors_folder(DEV_USER, False),
    ]},
]
dev_collection = {
    "info": {
        "_postman_id": uid(),
        "name": "Digilux IR (dev, deployed REST API)",
        "description": (
            "Tests the deployed IR REST API in the dev account as a signed-in app user.\n\n"
            "1. Fill `username` / `password` in the environment (any existing user of the "
            "platform pool).\n2. Run **0. Sign in** — it stores the ID token.\n"
            "3. Run the rest.\n\nThe repository starts empty: lists return [] and codes "
            "return 404 until a controller has learned something over MQTT. Controller "
            "operations (learn, bulk download) are MQTT-only and are not in this collection."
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
