"""Branch coverage for shared utilities: applog, response sizing, validators,
ir_code validation, crypto admission, and middleware helpers.

Run: ./.venv/bin/python tests/test_shared_branches.py
"""
import decimal
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lambda"))
os.environ.update(
    AWS_DEFAULT_REGION="ap-south-1", AWS_ACCESS_KEY_ID="t", AWS_SECRET_ACCESS_KEY="t",
    CODES_TABLE="a", CONFLICTS_TABLE="b", BUTTONS_TABLE="c", LOG_LEVEL="DEBUG",
    RESPONSE_ENCRYPTION="off", ENCRYPTION_KEY_SECRET="enc", AUDIT_TABLE="audit",
)

import contextlib  # noqa: E402
import io  # noqa: E402

PASS, FAIL = 0, []


def check(name, condition, extra=""):
    global PASS
    if condition:
        PASS += 1
    else:
        FAIL.append(f"{name} {extra}")


def code_of(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "code", type(exc).__name__)
    return None


def capture(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn()
    return buf.getvalue()


import ir_shared.applog as applog  # noqa: E402
import ir_shared.crypto as crypto  # noqa: E402
import ir_shared.errors as errors  # noqa: E402
import ir_shared.ir_code as ir_code  # noqa: E402
import ir_shared.metrics as metrics  # noqa: E402
import ir_shared.middleware as middleware  # noqa: E402
import ir_shared.response as response  # noqa: E402
import ir_shared.validators as validators  # noqa: E402

# ══ applog ════════════════════════════════════════════════════════════════
out = capture(lambda: applog.debug("dbg", a=1))
check("debug is emitted at DEBUG level", '"level": "DEBUG"' in out, out)
out = capture(lambda: applog.info("inf", nested={"secret": "x", "ok": 1}))
check("redaction recurses into nested dicts", '"secret": "<redacted>"' in out, out)
out = capture(lambda: applog.warn("w", items=[{"password": "p"}]))
check("redaction recurses into lists", '"password": "<redacted>"' in out, out)
check("fatal raises after logging", code_of(lambda: applog.fatal("boom")) == "SystemError")
deep = {"l": [[[[[[[[{"x": 1}]]]]]]]]}
out = capture(lambda: applog.info("deep", **deep))
check("deep nesting is truncated rather than recursing forever",
      "<redacted>" in out or '"x": 1' in out, out)
applog._MIN = 100  # suppress everything
check("below-threshold levels are dropped",
      capture(lambda: applog.info("silent")) == "")
applog._MIN = 10

# EMF keys survive redaction
out = capture(lambda: metrics.emit("RequestsCount", 1, Route="learn"))
check("metrics emit a directive", '"_aws"' in out, out[:120])
emf = json.loads(out.strip().splitlines()[-1])["_aws"]["CloudWatchMetrics"][0]
check("metrics publish the {Environment} rollup the alarms watch",
      emf["Dimensions"] == [["Environment"], ["Environment", "Route"]], emf)
out = capture(lambda: metrics.emit("RequestsCount", 1))
emf = json.loads(out.strip().splitlines()[-1])["_aws"]["CloudWatchMetrics"][0]
check("a metric without a route has one dimension set",
      emf["Dimensions"] == [["Environment"]], emf)
check("unknown metric is rejected",
      code_of(lambda: metrics.emit("Nope")) == "ValueError")

# ══ response ══════════════════════════════════════════════════════════════
body = response.ok({"whole": decimal.Decimal("5"),
                    "frac": decimal.Decimal("5.5")}, "C", "m")["body"]
check("Decimal integers serialise as ints", '"whole": 5' in body, body)
check("Decimal fractions serialise as floats", '"frac": 5.5' in body, body)
check("non-Decimal payloads are unchanged",
      json.loads(response.ok({"s": "x"}, "C", "m")["body"])["data"] == {"s": "x"})
plain = response.measure_bytes([{"a": 1}])
enc = response.measure_encrypted_bytes([{"a": 1}])
check("encrypted size exceeds plain size", enc > plain, (plain, enc))
check("measure is deterministic", response.measure_bytes([{"a": 1}]) == plain)

# ══ validators ════════════════════════════════════════════════════════════
check("non-string field rejected",
      code_of(lambda: validators._string({"f": 1}, "f", pattern=validators._IDENT,
                                          max_len=10)) == "INVALID_REQUEST")
check("over-long field rejected",
      code_of(lambda: validators._string({"f": "x" * 200}, "f",
                                          pattern=validators._IDENT,
                                          max_len=10)) == "INVALID_REQUEST")
check("no body passes the size guard", validators.validate_body_size(None) is None)
check("oversized body rejected",
      code_of(lambda: validators.validate_body_size("x" * 400_000)) == "PAYLOAD_TOO_LARGE")
check("missing button_code rejected",
      code_of(lambda: validators.validate_learn({"manufacturer": "S", "device_type": "TV",
                                                 "model_number": "M",
                                                 "button_id": "POWER_ON"}))
      == "INVALID_REQUEST")
check("oversized string code rejected",
      code_of(lambda: validators.validate_learn({
          "manufacturer": "S", "device_type": "TV", "model_number": "M",
          "button_id": "POWER_ON", "button_code": "x" * 9000}))
      == "INVALID_BUTTON_CODE")
check("unknown code format rejected",
      code_of(lambda: validators.validate_learn({
          "manufacturer": "S", "device_type": "TV", "model_number": "M",
          "button_id": "POWER_ON",
          "button_code": {"format": "WAT", "data": "aa"}}))
      == "INVALID_BUTTON_CODE")
check("non-dict non-string code rejected",
      code_of(lambda: validators.validate_learn({
          "manufacturer": "S", "device_type": "TV", "model_number": "M",
          "button_id": "POWER_ON", "button_code": [1, 2]}))
      == "INVALID_BUTTON_CODE")

# ══ ir_code ═══════════════════════════════════════════════════════════════
check("non-object code rejected",
      code_of(lambda: ir_code.validate("raw")) == "INVALID_BUTTON_CODE")
check("missing data rejected",
      code_of(lambda: ir_code.validate({"format": "RAW"})) == "INVALID_BUTTON_CODE")
check("inferred format from a list",
      ir_code.validate({"data": [9000, 4500]})["format"] == "RAW")
check("inferred format from a string",
      ir_code.validate({"data": "aabb"})["format"] == "DECODED")
check("unknown format rejected",
      code_of(lambda: ir_code.validate({"format": "X", "data": [1]}))
      == "INVALID_BUTTON_CODE")
check("missing frequency defaults to 38kHz",
      ir_code.validate({"format": "RAW", "data": [9000, 4500]})["frequency_khz"] == 38)
check("bad frequency unit rejected",
      code_of(lambda: ir_code.validate({"format": "RAW", "data": [1],
                                        "frequency_hz": 38000,
                                        "frequency_unit": "mhz"}))
      == "INVALID_BUTTON_CODE")
check("frequency above range rejected",
      code_of(lambda: ir_code.validate({"format": "RAW", "data": [1],
                                        "frequency_hz": 90000}))
      == "INVALID_BUTTON_CODE")
check("boolean bit_length rejected",
      code_of(lambda: ir_code.validate({"format": "DECODED", "data": "aa",
                                        "bit_length": True}))
      == "INVALID_BUTTON_CODE")
check("data wider than bit_length rejected",
      code_of(lambda: ir_code.validate({"format": "DECODED", "data": "aa",
                                        "bit_length": 6}))
      == "INVALID_BUTTON_CODE")
# Step 2: widths that are not whole hex digits (RC5 13/14, Sony 12/15/20 bits).
rc5 = ir_code.validate({"format": "DECODED", "protocol": "RC5", "frequency_hz": 36000,
                        "bit_length": 13, "data": "1A0C"})
check("RC5 13-bit code accepted", (rc5["bit_length"], rc5["data"]) == (13, "1a0c"), rc5)
check("Sony 15-bit code accepted",
      ir_code.validate({"format": "DECODED", "protocol": "SONY15", "frequency_hz": 40000,
                        "bit_length": 15, "data": "7fff"})["bit_length"] == 15)
check("15-bit code with bit 16 set rejected",
      code_of(lambda: ir_code.validate({"format": "DECODED", "bit_length": 15,
                                        "data": "8000"})) == "INVALID_BUTTON_CODE")
padded = ir_code.validate({"format": "DECODED", "bit_length": 12, "data": "0a90"})
bare = ir_code.validate({"format": "DECODED", "bit_length": 12, "data": "A90"})
check("zero-padded and bare 12-bit codes are one canonical code", padded == bare,
      (padded, bare))
check("32-bit canonical form unchanged by the width rule",
      ir_code.validate({"format": "DECODED", "bit_length": 32, "data": "E0E040BF"})
      == ir_code.validate({"format": "DECODED", "data": "e0e040bf"}))
check("bad protocol name rejected",
      code_of(lambda: ir_code.validate({"format": "DECODED", "data": "aa",
                                        "protocol": "bad name!"}))
      == "INVALID_BUTTON_CODE")
check("too many RAW samples rejected",
      code_of(lambda: ir_code.validate({"format": "RAW",
                                        "data": [1] * 5000}))
      == "INVALID_BUTTON_CODE")
check("bad timing_unit rejected",
      code_of(lambda: ir_code.validate({"format": "RAW", "data": [1],
                                        "timing_unit": "ms"}))
      == "INVALID_BUTTON_CODE")
check("bad starts_with rejected",
      code_of(lambda: ir_code.validate({"format": "RAW", "data": [1],
                                        "starts_with": "MIDDLE"}))
      == "INVALID_BUTTON_CODE")
check("non-list RAW data rejected",
      code_of(lambda: ir_code.validate({"format": "RAW", "data": "aa"}))
      == "INVALID_BUTTON_CODE")

# ══ crypto admission ══════════════════════════════════════════════════════
check("unknown error code is rejected",
      code_of(lambda: errors.AppError("NOPE")) == "ValueError")
check("require_available passes when off",
      crypto.require_available() is None)
crypto.config.RESPONSE_ENCRYPTION = "enforce"
_saved = crypto.AESGCM
crypto.AESGCM = None
check("missing cryptography fails when enforcing",
      code_of(crypto.require_available) == "CONFIGURATION_ERROR")
crypto.AESGCM = _saved
crypto.config.RESPONSE_ENCRYPTION = "off"
check("assert_provisioned with no secret raises",
      code_of(lambda: crypto.assert_provisioned("ctrl-1")) in
      ("CONFIGURATION_ERROR", "SERVICE_UNAVAILABLE"))

# maybe_encrypt modes
env = response.ok({"a": 1}, "C", "m")
crypto.config.RESPONSE_ENCRYPTION = "off"
check("off mode returns the plain envelope",
      crypto.maybe_encrypt(env, controller_id="c", request_id="r") == env)
crypto.config.RESPONSE_ENCRYPTION = "observe"
check("observe without a recipient returns the plain envelope",
      crypto.maybe_encrypt(env, controller_id=None, request_id="r") == env)
crypto.config.RESPONSE_ENCRYPTION = "enforce"
marked = crypto.maybe_encrypt(env, controller_id=None, request_id="r")
check("enforce without a recipient marks the response",
      marked["headers"].get("X-Encryption") == "unavailable", marked["headers"])
crypto.config.RESPONSE_ENCRYPTION = "off"

# ══ middleware helpers ════════════════════════════════════════════════════
check("no headers yields an empty list", middleware._header_names(None) == [])
check("sensitive headers are marked",
      middleware._header_names({"Authorization": "x"}) == ["Authorization:<present>"])
check("no body yields None", middleware._safe_json(None) is None)
check("dict body passes through", middleware._safe_json({"a": 1}) == {"a": 1})
check("unparseable body is marked", middleware._safe_json("{nope") == "<unparseable>")
check("body keys never include values",
      middleware._body_keys(json.dumps({"a": {"secret": 1}})) == ["a"])

print(f"\n{PASS} passed, {len(FAIL)} failed")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
