#!/usr/bin/env python3
"""Regenerate the Postman collection and environment.

    ./.venv/bin/python tools/build_postman.py

Writes postman/digilux-ir-local.postman_collection.json and
..._environment.json. Kept as a generator rather than hand-edited JSON so the
collection stays consistent with the API surface.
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

// Wrap pm.test so assertions wait for the decrypt to finish.
const origTest = pm.test.bind(pm);
const queue = [];
globalThis.pm.test = function (name, fn) { queue.push([name, fn]); };

let body = null;
try { body = pm.response.json(); } catch (e) { body = null; }

let pending;
if (body && body.payload) {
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
        queue.forEach(([name, fn]) => origTest(name, fn));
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


AUTH = hdr(("X-Local-Groups", "{{groups}}"), ("X-Local-Controller", "{{controllerId}}"))


def req(name, method, path, query=None, body=None, extra_headers=None,
        pre=None, tests="", description="", force_wrong_content_type=False):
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

    if force_wrong_content_type:
        headers = hdr(("Content-Type", "text/plain")) + AUTH
    else:
        headers = hdr(("Content-Type", "application/json")) + AUTH
    if extra_headers:
        headers += hdr(*extra_headers)

    item = {
        "name": name,
        "request": {
            "method": method,
            "header": headers,
            "url": url,
            "description": description,
        },
        "event": [],
    }
    if body is not None:
        item["request"]["body"] = {
            "mode": "raw",
            "raw": json.dumps(body, indent=2),
            "options": {"raw": {"language": "json"}},
        }
    if pre:
        item["event"].append({"listen": "prerequest",
                              "script": {"type": "text/javascript",
                                         "exec": pre.strip().splitlines()}})
    item["event"].append({"listen": "test",
                          "script": {"type": "text/javascript",
                                     "exec": (PASS + "\n" + tests).strip().splitlines()}})
    return item


CODES = {
    "manufacturer": "Samsung", "device_type": "TV", "model_number": "UA43AU7700",
}
LEARN_CODE = dict(CODES,
                  button_id="POWER_TOGGLE",
                  button_code={"format": "DECODED", "protocol": "SAMSUNG32",
                               "frequency_hz": 38000, "bit_length": 32,
                               "data": "E0E040BF"})
CONFLICT_CODE = dict(LEARN_CODE, button_code=dict(LEARN_CODE["button_code"],
                                                  data="AABBCCDD"))

folder_tests = """\
// NOTE: read pm.response.json() INSIDE each assertion. Decryption is async,
// so a body captured outside would still be the encrypted envelope.
pm.test('status is 200', () => pm.response.to.have.status(200));
pm.test('success envelope', () => pm.expect(pm.response.json().success).to.eql(true));
"""

items = [
    {
        "name": "1. Catalog",
        "item": [
            req("List manufacturers", "GET", "/api/v1/ir/manufacturers",
                tests=folder_tests + """\
pm.test('returns an array', () => pm.expect(pm.response.json().data.manufacturers).to.be.an('array'));
""", description="All brands that have at least one code."),
            req("List device types", "GET", "/api/v1/ir/device-types",
                query={"manufacturer": "{{manufacturer}}"}, tests=folder_tests + """\
pm.test('has device types', () => pm.expect(pm.response.json().data.device_types).to.be.an('array'));
"""),
            req("List models", "GET", "/api/v1/ir/models",
                query={"manufacturer": "{{manufacturer}}", "device_type": "{{deviceType}}"},
                tests=folder_tests + """\
pm.test('has models', () => pm.expect(pm.response.json().data.models).to.be.an('array'));
"""),
            req("List buttons (dictionary)", "GET", "/api/v1/ir/buttons",
                query={"device_type": "{{deviceType}}", "limit": "10"},
                tests=folder_tests + """\
pm.test('has buttons', () => pm.expect(pm.response.json().data.buttons).to.be.an('array'));
pm.test('versioned dictionary', () => pm.expect(pm.response.json().data.dictionary_version).to.be.a('number'));
pm.test('captures a next token for paging', () => {
    const t = pm.response.json().data.next_token;
    if (t) { pm.environment.set('nextToken', t); }
});
"""),
            req("Next page (token)", "GET", "/api/v1/ir/buttons",
                query={"device_type": "{{deviceType}}", "limit": "10",
                       "next_token": "{{nextToken}}"},
                tests=folder_tests + """\
pm.test('paged response', () => pm.expect(pm.response.json().data.buttons).to.be.an('array'));
""",
                description="Uses the next_token captured by the previous request. "
                            "Tokens are bound to the route and query."),
        ],
    },
    {
        "name": "2. Learn (write)",
        "item": [
            req("Learn a code  [new key]", "POST", "/api/v1/ir/codes/learn",
                body=LEARN_CODE, pre=PRE_LEARN,
                extra_headers=[("Idempotency-Key", "{{idemKey}}")],
                tests="""\
// Accept either a fresh insert or a replay, depending on whether the key is new.
pm.test('accepted', () => pm.expect([201, 200]).to.include(pm.response.code));
pm.test('success envelope', () => pm.expect(pm.response.json().success).to.eql(true));
pm.test('action is reported', () =>
    pm.expect(pm.response.json().data.action).to.be.oneOf(['INSERTED', 'UPDATED']));
""",
                description="Pre-request script mints a unique Idempotency-Key, so each "
                            "run inserts. Run it twice to see the second call replay."),
            req("Replay same key  [idempotent]", "POST", "/api/v1/ir/codes/learn",
                body=LEARN_CODE,
                pre=REPLAY_PRE,
                extra_headers=[("Idempotency-Key", "{{idemKey}}")],
                tests="""\
pm.test('replay succeeds with the stored outcome', () =>
    pm.expect([200, 201]).to.include(pm.response.code));
pm.test('message mentions replay', () =>
    pm.expect(pm.response.json().message.toLowerCase()).to.include('replay'));
""",
                description="Same Idempotency-Key as the previous request: the stored "
                            "outcome is returned and no second write occurs."),
            req("Conflict  [different code, expect 409]", "POST", "/api/v1/ir/codes/learn",
                body=CONFLICT_CODE, pre=PRE_LEARN,
                extra_headers=[("Idempotency-Key", "{{idemKey}}")],
                tests="""\
pm.test('rejected with 409', () => pm.response.to.have.status(409));
pm.test('RED severity', () => pm.expect(pm.response.json().error.details.severity).to.eql('RED'));
pm.test('conflict id present', () => pm.expect(pm.response.json().error.details.conflict_id).to.be.a('string'));
""",
                description="A different code for the same model+button is rejected and "
                            "the authoritative code is preserved."),
            req("Key reuse, different payload  [expect 409]", "POST",
                "/api/v1/ir/codes/learn", body=dict(LEARN_CODE, button_id="POWER_ON"),
                pre=REPLAY_PRE,
                extra_headers=[("Idempotency-Key", "{{idemKey}}")],
                tests="""\
pm.test('key reuse is refused', () => pm.response.to.have.status(409));
pm.test('idempotency conflict code', () =>
    pm.expect(pm.response.json().error.error_code).to.eql('IDEMPOTENCY_KEY_CONFLICT'));
""",
                description="Same key as the replay request but a different payload."),
            req("Invalid button for device  [expect 422]", "POST",
                "/api/v1/ir/codes/learn",
                body=dict(LEARN_CODE, device_type="TV", button_id="TURBO"), pre=PRE_LEARN,
                extra_headers=[("Idempotency-Key", "{{idemKey}}")],
                tests="""\
pm.test('inapplicable button refused', () => pm.response.to.have.status(422));
""",
                description="TURBO is an AC button and cannot be learned for a TV."),
            req("Short idempotency key  [expect 400]", "POST",
                "/api/v1/ir/codes/learn", body=LEARN_CODE,
                extra_headers=[("Idempotency-Key", "short")],
                tests="""\
pm.test('key too short is refused', () => pm.response.to.have.status(400));
""",
                description="Idempotency-Key must be 8-128 characters."),
            req("Opaque code string  [expect 422]", "POST", "/api/v1/ir/codes/learn",
                body=dict(LEARN_CODE, button_code="E0E040BF"), pre=PRE_LEARN,
                extra_headers=[("Idempotency-Key", "{{idemKey}}")],
                tests="""\
pm.test('opaque string refused', () => pm.response.to.have.status(422));
""",
                description="Codes must be structured objects, not bare strings."),
        ],
    },
    {
        "name": "3. Download (read)",
        "item": [
            req("Download all codes for a model", "POST", "/api/v1/ir/codes/download",
                body=CODES, tests="""\
pm.test('status is 200', () => pm.response.to.have.status(200));
pm.test('codes returned', () => pm.expect(pm.response.json().data.codes).to.be.an('array'));
pm.test('captures the code count', () => {
    pm.environment.set('codeCount', pm.response.json().data.codes.length);
});
""", description="Controller-only operation."),
            req("Download as reader  [expect 403]", "POST", "/api/v1/ir/codes/download",
                body=CODES, extra_headers=[("X-Local-Groups", "ir:read")],
                tests="""\
pm.test('readers cannot bulk download', () =>
    pm.expect([403, 503]).to.include(pm.response.code));
""",
                description="With encryption enforced an unprovisioned identity may "
                            "surface as 503 rather than 403."),
            req("Get codes (GET variant)", "GET", "/api/v1/ir/codes",
                query={"manufacturer": "{{manufacturer}}", "device_type": "{{deviceType}}",
                       "model_number": "{{modelNumber}}"},
                extra_headers=[("X-Local-Groups", "ir:read")],
                tests="""\
pm.test('status is 200 or 404', () =>
    pm.expect([200, 404]).to.include(pm.response.code));
""", description="GET stays open to authorized readers."),
            req("Get one code", "GET", "/api/v1/ir/codes",
                query={"manufacturer": "{{manufacturer}}", "device_type": "{{deviceType}}",
                       "model_number": "{{modelNumber}}", "button_id": "POWER_TOGGLE"},
                extra_headers=[("X-Local-Groups", "ir:read")],
                tests="""\
pm.test('single code returned or not found', () =>
    pm.expect([200, 404]).to.include(pm.response.code));
"""),
        ],
    },
    {
        "name": "4. Errors and limits",
        "item": [
            req("Missing required field  [expect 400]", "GET", "/api/v1/ir/models",
                query={"manufacturer": "{{manufacturer}}"},
                tests="""\
pm.test('missing device_type refused', () => pm.response.to.have.status(400));
"""),
            req("Unsupported device type  [expect 400]", "GET", "/api/v1/ir/buttons",
                query={"device_type": "TOASTER"},
                tests="""\
pm.test('unsupported category refused', () => pm.response.to.have.status(400));
"""),
            req("Bad pagination token  [expect 400]", "GET", "/api/v1/ir/manufacturers",
                query={"next_token": "v1.k1.garbage.sig"},
                tests="""\
pm.test('token rejected', () => pm.response.to.have.status(400));
"""),
            req("Limit above maximum  [expect 400]", "GET", "/api/v1/ir/buttons",
                query={"device_type": "{{deviceType}}", "limit": "999"},
                tests="""\
pm.test('limit bounds enforced', () => pm.response.to.have.status(400));
"""),
            req("Wrong content type  [expect 415]", "POST", "/api/v1/ir/codes/learn",
                body=LEARN_CODE,
                force_wrong_content_type=True,
                extra_headers=[("Idempotency-Key", "pm-wrong-ctype-02")],
                tests="""\
pm.test('non-JSON content type refused', () =>
    pm.expect(pm.response.code).to.be.oneOf([415, 400]));
""", description="Sends the body without a JSON content type."),
        ],
    },
]

collection = {
    "info": {
        "_postman_id": uid(),
        "name": "Digilux IR API (local harness)",
        "description": (
            "Exercises the IR code repository API against `tools/local_api.py`.\n\n"
            "**Start the harness first:**\n"
            "```\n./.venv/bin/python tools/local_api.py --encrypt --verify --rate-limit\n```\n\n"
            "Every response is a JWE envelope when `--encrypt` is on. The collection-level "
            "test script decrypts it automatically with the harness seed key, so tests and "
            "`pm.response.json()` see plaintext.\n\n"
            "**Folders:** Catalog (reads), Learn (writes, including replay and conflict), "
            "Download (controller-only), Errors and limits.\n\n"
            "**Run order matters** for the token and learned-code requests."
        ),
        "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
    },
    "item": items,
    "event": [],
    "variable": [],
}

environment = {
    "id": uid(),
    "name": "Digilux IR local",
    "values": [
        {"key": "baseUrl", "value": "http://127.0.0.1:8000", "type": "default", "enabled": True},
        {"key": "groups", "value": "controller:learn", "type": "default", "enabled": True},
        {"key": "controllerId", "value": "demo-controller", "type": "default", "enabled": True},
        {"key": "manufacturer", "value": "Samsung", "type": "default", "enabled": True},
        {"key": "deviceType", "value": "TV", "type": "default", "enabled": True},
        {"key": "modelNumber", "value": "UA43AU7700", "type": "default", "enabled": True},
        {"key": "encryptionKeyB64", "value": "a2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2s", "type": "secret", "enabled": True},
        {"key": "idempotencyKey", "value": "", "type": "default", "enabled": True},
        {"key": "nextToken", "value": "", "type": "default", "enabled": True},
        {"key": "lastDecrypted", "value": "", "type": "default", "enabled": True},
    ],
    "_postman_variable_scope": "environment",
}

out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "postman")
os.makedirs(out, exist_ok=True)
with open(os.path.join(out, "digilux-ir-local.postman_collection.json"), "w") as f:
    json.dump(collection, f, indent=2)
with open(os.path.join(out, "digilux-ir-local.postman_environment.json"), "w") as f:
    json.dump(environment, f, indent=2)
print("wrote collection with", sum(len(f["item"]) for f in items), "requests")
