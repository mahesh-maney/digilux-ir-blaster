"""Branch coverage for shared utilities: applog, response sizing, validators,
ir_code validation, error codes, and middleware helpers.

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
    CODES_TABLE="a", CONFLICTS_TABLE="b", BUTTONS_TABLE="c", MANUFACTURERS_TABLE="ir-manufacturers", LOG_LEVEL="DEBUG",
    AUDIT_TABLE="audit",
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
                                                 "button_name": "TV_POWER"}))
      == "INVALID_REQUEST")
check("non-object code rejected",
      code_of(lambda: validators.validate_learn({
          "manufacturer": "S", "device_type": "TV", "model_number": "M",
          "button_name": "TV_POWER", "button_code": [1, 2]}))
      == "INVALID_REQUEST")
check("empty object code rejected",
      code_of(lambda: validators.validate_learn({
          "manufacturer": "S", "device_type": "TV", "model_number": "M",
          "button_name": "TV_POWER", "button_code": {}}))
      == "INVALID_REQUEST")
check("any non-empty object passes validation unchanged",
      validators.validate_learn({
          "manufacturer": "S", "device_type": "TV", "model_number": "M",
          "button_name": "TV_POWER",
          "button_code": {"format": "WAT", "data": "x", "metadata": {"a": [1]}}}
      )["button_code"] == {"format": "WAT", "data": "x", "metadata": {"a": [1]}})

# ══ ir_code: opaque payload ═══════════════════════════════════════════════
check("non-object code rejected by ir_code.validate",
      code_of(lambda: ir_code.validate("raw")) == "INVALID_REQUEST")
check("missing data is not checked",
      ir_code.validate({"format": "RAW"}) == {"format": "RAW"})
check("vendor format accepted",
      ir_code.validate({"format": "X", "data": [1], "frequency_hz": 0})
      == {"format": "X", "data": [1], "frequency_hz": 0})
check("identity covers every field including metadata",
      ir_code.identity_code({"a": 1, "metadata": {"b": 2}})
      == {"a": 1, "metadata": {"b": 2}})

# ══ error codes ═══════════════════════════════════════════════════════════
check("unknown error code is rejected",
      code_of(lambda: errors.AppError("NOPE")) == "ValueError")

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
