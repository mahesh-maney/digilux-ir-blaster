"""Structured JSON logging with levels and redaction (COM-06, COM-07, COM-11).

Emits one JSON object per line to stdout, which CloudWatch Logs ingests as a
structured event. Includes AWS EMF metric directives when metrics are emitted,
so business and security metrics need no extra API calls (COM-12).

Levels: DEBUG < INFO < WARN < ERROR < FATAL. FATAL raises after logging — it is
for unrecoverable conditions that must never pass silently.
"""
import json
import sys
import time

from . import config

_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40, "FATAL": 50}
_MIN = _LEVELS.get(config.LOG_LEVEL, 20)

_REDACTED = "<redacted>"


def _redact(value, depth=0):
    """Replace values of sensitive keys at any nesting depth."""
    if depth > 6:
        return _REDACTED
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if str(key).lower() in config.REDACT_KEYS:
                out[key] = _REDACTED
            else:
                out[key] = _redact(item, depth + 1)
        return out
    if isinstance(value, list):
        return [_redact(v, depth + 1) for v in value]
    return value


def redact(value):
    return _redact(value)


def emit(level: str, message: str, **fields) -> None:
    if _LEVELS[level] < _MIN:
        return
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z",
        "level": level,
        "message": message,
        **_redact(fields),
    }
    # EMF directives must be top-level and must not be redacted away.
    for key in ("_aws", "_metrics"):
        if key in fields:
            record[key] = fields[key]
    sys.stdout.write(json.dumps(record, default=str) + "\n")
    if level == "FATAL":
        raise SystemError(message)


def debug(message, **fields):
    emit("DEBUG", message, **fields)


def info(message, **fields):
    emit("INFO", message, **fields)


def warn(message, **fields):
    emit("WARN", message, **fields)


def error(message, **fields):
    emit("ERROR", message, **fields)


def fatal(message, **fields):
    emit("FATAL", message, **fields)
