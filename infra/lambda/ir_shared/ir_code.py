"""IR code schema, canonicalisation and RAW normalisation (LRN-10, LRN-11).

Two accepted shapes, both schema-validated before normalisation:

DECODED  {"protocol": str, "frequency_hz": int, "bit_length": int (any width,
          1-2048; hex padded to whole digits), "data": hex string,
          optional "repeat_count": int}
RAW      {"protocol": str, "frequency_hz": int, "timing_unit": "us",
          "starts_with": "MARK"|"SPACE", "data": [int, ...],
          optional "repeat_count": int}

Canonical form (what gets hashed and stored):
- decoded: lowercase hex at exactly ceil(bit_length / 4) digits, explicit
           defaults for optional fields
- raw:     carrier frequency rounded to the nearest kHz, and durations
           tolerance-quantised so capture jitter does not create false
           conflicts (LRN-11). Quantisation is deterministic: a duration is
           bucketed into RAW_UNIT_US slots, at a tolerance that scales with
           pulse length (short pulses need tighter tolerance than gaps).

This is NOT full protocol-aware matching — it removes jitter, not genuinely
different encodings. Anything beyond that still surfaces as a conflict, which
is the safe direction: a conflict is visible, a silent merge is not.
"""
import re

from . import errors

_HEX = re.compile(r"^[0-9a-fA-F]{2,512}$")
MAX_RAW_SAMPLES = 4096
# #8: a single mark longer than two seconds is not an IR timing.
MAX_RAW_US = 2_000_000
MIN_FREQ_HZ, MAX_FREQ_HZ = 20_000, 60_000

# Tolerance: up to 4% of the pulse length, floored at 10us and capped at 100us.
# Quantising to half the tolerance keeps round-trip error within tolerance.
MIN_TOL_US = 10
MAX_TOL_US = 100
RAW_UNIT_US = 5


def _int_field(code: dict, name: str, *, required=True, lo=None, hi=None):
    value = code.get(name)
    if value is None:
        if required:
            raise errors.AppError("INVALID_BUTTON_CODE", f"{name} is required")
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise errors.AppError("INVALID_BUTTON_CODE", f"{name} must be an integer")
    if lo is not None and value < lo:
        raise errors.AppError("INVALID_BUTTON_CODE", f"{name} must be >= {lo}")
    if hi is not None and value > hi:
        raise errors.AppError("INVALID_BUTTON_CODE", f"{name} must be <= {hi}")
    return value


def validate(code) -> dict:
    """Validate and return a canonical dict. Raises INVALID_BUTTON_CODE."""
    if not isinstance(code, dict):
        raise errors.AppError(
            "INVALID_BUTTON_CODE",
            "button_code must be an object; opaque strings are not accepted",
        )

    if "data" not in code:
        raise errors.AppError("INVALID_BUTTON_CODE", "button_code.data is required")

    fmt = code.get("format")
    if fmt is None:
        fmt = "RAW" if isinstance(code.get("data"), list) else "DECODED"
    fmt = str(fmt).upper()
    if fmt not in ("RAW", "DECODED"):
        raise errors.AppError("INVALID_BUTTON_CODE", f"Unsupported format: {fmt}")

    # #8: reject an explicit zero or negative carrier, and accept kHz or Hz.
    unit = str(code.get("frequency_unit") or "hz").lower()
    if unit not in ("hz", "khz"):
        raise errors.AppError("INVALID_BUTTON_CODE", "frequency_unit must be hz or khz")
    raw_freq = _int_field(code, "frequency_hz", required=False)
    if raw_freq is None:
        raw_freq = _int_field(code, "frequency_khz", required=False)
        if raw_freq is not None:
            unit = "khz"
    if raw_freq is None:
        freq = 38000
    elif raw_freq <= 0:
        raise errors.AppError("INVALID_BUTTON_CODE", "frequency must be positive")
    else:
        freq = raw_freq * 1000 if unit == "khz" else raw_freq
    if not MIN_FREQ_HZ <= freq <= MAX_FREQ_HZ:
        raise errors.AppError(
            "INVALID_BUTTON_CODE",
            f"frequency_hz must be between {MIN_FREQ_HZ} and {MAX_FREQ_HZ}",
        )
    repeat = _int_field(code, "repeat_count", required=False, lo=0, hi=100) or 0

    if fmt == "DECODED":
        data = code.get("data")
        if not isinstance(data, str) or not _HEX.match(data.strip()):
            raise errors.AppError(
                "INVALID_BUTTON_CODE", "DECODED data must be a hex string",
            )
        bits = _int_field(code, "bit_length", required=False, lo=1, hi=2048)
        hex_text = data.strip().lower()
        if bits is None:
            bits = len(hex_text) * 4
        else:
            # Protocols such as Philips RC5 (13-14 bits) and Sony SIRC (12, 15,
            # 20 bits) are not whole hex digits: the value sits in the low
            # `bits` bits, the leading hex digit padded with zeros.
            # #12: a value wider than the declared bit_length is a malformed
            # code, not a detail to normalise away.
            if int(hex_text, 16).bit_length() > bits:
                raise errors.AppError(
                    "INVALID_BUTTON_CODE",
                    f"data does not fit in bit_length {bits}",
                )
            # Canonical width = exactly the digits `bits` needs, so "0a90" and
            # "a90" at 12 bits are one code, not a false conflict.
            hex_text = format(int(hex_text, 16), f"0{(bits + 3) // 4}x")
        protocol = str(code.get("protocol") or "UNKNOWN").upper()
        if not re.match(r"^[A-Z0-9_]{1,32}$", protocol):
            raise errors.AppError("INVALID_BUTTON_CODE", "protocol has an invalid name")
        return {
            "format": "DECODED",
            "protocol": protocol,
            "frequency_hz": freq,
            "bit_length": bits,
            "data": hex_text,
            "repeat_count": repeat,
        }

    # RAW
    data = code.get("data")
    # #8: an empty array and a non-list are distinct failures with clear text.
    if not isinstance(data, list):
        raise errors.AppError("INVALID_BUTTON_CODE", "RAW data must be a list of integers")
    if not data:
        raise errors.AppError("INVALID_BUTTON_CODE", "RAW data must not be empty")
    if len(data) > MAX_RAW_SAMPLES:
        raise errors.AppError(
            "INVALID_BUTTON_CODE", f"RAW data exceeds {MAX_RAW_SAMPLES} samples",
        )
    # Type-check BEFORE any comparison: a non-integer sample here previously
    # raised TypeError (a 500) instead of a validation error.
    if isinstance(data[-1], int) and not isinstance(data[-1], bool) and data[-1] < 0:
        # A trailing gap may be -1 in some formats; strip exactly that marker.
        if data[-1] != -1:
            raise errors.AppError(
                "INVALID_BUTTON_CODE", "trailing sample may only be -1")
        data = data[:-1]
        if not data:
            raise errors.AppError(
                "INVALID_BUTTON_CODE", "RAW data must not be empty")
    for index, sample in enumerate(data):
        # #8: bool is an int subclass in Python; it is never a valid timing.
        if isinstance(sample, bool) or not isinstance(sample, int):
            raise errors.AppError(
                "INVALID_BUTTON_CODE",
                f"RAW sample {index} is not an integer",
                details={"index": index, "type": type(sample).__name__})
        if sample < 0:
            raise errors.AppError(
                "INVALID_BUTTON_CODE", f"RAW sample {index} is negative",
                details={"index": index})
        if sample > MAX_RAW_US:
            raise errors.AppError(
                "INVALID_BUTTON_CODE", f"RAW sample {index} exceeds {MAX_RAW_US}us",
                details={"index": index})
    unit = str(code.get("timing_unit") or "us").lower()
    if unit != "us":
        raise errors.AppError("INVALID_BUTTON_CODE", "timing_unit must be 'us'")
    starts = str(code.get("starts_with") or "MARK").upper()
    if starts not in ("MARK", "SPACE"):
        raise errors.AppError("INVALID_BUTTON_CODE", "starts_with must be MARK or SPACE")
    return {
        "format": "RAW",
        "protocol": "RAW",
        "frequency_khz": round(freq / 1000),
        "timing_unit": "us",
        "starts_with": starts,
        "data": [quantise(d) for d in data],
        "repeat_count": repeat,
    }


def tolerance_us(duration: int) -> int:
    """Tolerance scales with pulse length, floored and capped."""
    return max(MIN_TOL_US, min(MAX_TOL_US, int(duration * 0.04)))


def quantise(duration: int) -> int:
    """Bucket a duration so capture jitter does not change the canonical form."""
    step = max(RAW_UNIT_US, tolerance_us(duration) // 2)
    return int(round(duration / step) * step)
