"""Protocol encoders: turn a protocol command into RAW pulse timings.

Public IR databases describe most codes as a protocol plus numbers
(Flipper: "NECext, address=10 E7 00 00, command=00 FF 00 00"; IRDB: "NEC1,
device=4, subdevice=-1, function=8"). The IR repository stores RAW timings,
which every controller can replay without knowing the protocol. This module
does that conversion.

Each encoder has two steps:
  1. parameters -> the bits on the wire, in transmission order
  2. bits       -> mark/space durations in microseconds

The timings follow the protocols' IRP definitions (as published with
IrpTransmogrifier). Both steps are tested against the reference vectors in
IRremoteESP8266's own test suite (scripts/tests/test_ir_encoders.py).

Output: (frequency_hz, durations, repeat_count). durations starts with a mark
and ends with a mark; a protocol that must send several frames (Sony) has
them inline, separated by the inter-frame gap.
"""
from dataclasses import dataclass


class Unsupported(Exception):
    """The protocol, or this variant of it, has no encoder."""


def _lsb(value: int, nbits: int) -> list[int]:
    return [(value >> i) & 1 for i in range(nbits)]


def _msb(value: int, nbits: int) -> list[int]:
    return [(value >> (nbits - 1 - i)) & 1 for i in range(nbits)]


def bits_to_hex(bits: list[int]) -> str:
    """Bits in transmission order as hex (first bit = most significant).

    This is the convention of IRremoteESP8266 and LIRC, and the one in the
    IR API examples: Samsung32 address 0x07, command 0x02 -> "E0E040BF".
    """
    value = 0
    for b in bits:
        value = (value << 1) | b
    return format(value, f"0{(len(bits) + 3) // 4}X")


def _merge(levels: list[tuple[bool, int]]) -> list[int]:
    """(is_mark, duration) halves -> alternating durations starting with a mark."""
    out: list[list] = []
    for mark, dur in levels:
        if out and out[-1][0] == mark:
            out[-1][1] += dur
        else:
            out.append([mark, dur])
    while out and not out[0][0]:      # an idle line before the first mark
        out.pop(0)
    while out and not out[-1][0]:     # trailing silence is the gap, not data
        out.pop()
    return [d for _, d in out]


def _pulse_distance(bits, header, zero, one, stop_mark):
    """NEC-style: a fixed mark, then a short (0) or long (1) space."""
    levels = [(True, header[0]), (False, header[1])]
    for b in bits:
        mark, space = one if b else zero
        levels += [(True, mark), (False, space)]
    levels.append((True, stop_mark))
    return _merge(levels)


# ── NEC family and Samsung32 ──────────────────────────────────────────────────
NEC_UNIT = 564


def nec_bits(d: int, s: int, f: int, f2: int | None = None) -> list[int]:
    """D, S, F, ~F (or F2), each byte LSB first."""
    f2 = (~f & 0xFF) if f2 is None else f2
    return _lsb(d, 8) + _lsb(s, 8) + _lsb(f, 8) + _lsb(f2, 8)


def nec_timings(bits, *, short_header=False):
    u = NEC_UNIT
    header = (8 * u, 8 * u) if short_header else (16 * u, 8 * u)
    return _pulse_distance(bits, header, (u, u), (u, 3 * u), u)


def samsung32_bits(address: int, command: int) -> list[int]:
    return nec_bits(address, address, command)


SAMSUNG_UNIT = 548


def samsung32_timings(bits):
    u = SAMSUNG_UNIT
    return _pulse_distance(bits, (8 * u, 8 * u), (u, u), (u, 3 * u), u)


# ── JVC ───────────────────────────────────────────────────────────────────────
JVC_UNIT = 525


def jvc_bits(d: int, f: int) -> list[int]:
    return _lsb(d, 8) + _lsb(f, 8)


def jvc_timings(bits):
    u = JVC_UNIT
    return _pulse_distance(bits, (16 * u, 8 * u), (u, u), (u, 3 * u), u)


# ── Panasonic (Kaseikyo, manufacturer 0x2002) ─────────────────────────────────
PANASONIC_UNIT = 432


def panasonic_bits(d: int, s: int, f: int) -> list[int]:
    return (_lsb(2, 8) + _lsb(32, 8) + _lsb(d, 8) + _lsb(s, 8) + _lsb(f, 8)
            + _lsb(d ^ s ^ f, 8))


def panasonic_timings(bits):
    u = PANASONIC_UNIT
    return _pulse_distance(bits, (8 * u, 4 * u), (u, u), (u, 3 * u), u)


# ── Sony SIRC 12 / 15 / 20 ────────────────────────────────────────────────────
SONY_UNIT = 600
SONY_FRAME_US = 45_000
SONY_FRAMES = 3   # Sony receivers expect the frame at least three times


def sony_bits(nbits: int, f: int, d: int, s: int = 0) -> list[int]:
    if nbits == 12:
        return _lsb(f, 7) + _lsb(d, 5)
    if nbits == 15:
        return _lsb(f, 7) + _lsb(d, 8)
    if nbits == 20:
        return _lsb(f, 7) + _lsb(d, 5) + _lsb(s, 8)
    raise Unsupported(f"Sony{nbits}")


def sony_timings(bits, frames: int = SONY_FRAMES):
    u = SONY_UNIT
    frame = [4 * u, u]
    for b in bits:
        frame += [2 * u if b else u, u]
    frame = frame[:-1]                       # the last space becomes the gap
    gap = SONY_FRAME_US - sum(frame)
    out: list[int] = []
    for i in range(frames):
        if i:
            out.append(gap)
        out += frame
    return out


# ── Philips RC5 and RC6 (bi-phase) ────────────────────────────────────────────
RC5_UNIT = 889
RC6_UNIT = 444


def rc5_bits(d: int, f: int, toggle: int = 0) -> list[int]:
    """Start bit, field bit (inverted F bit 6, for RC5X), toggle, D:5, F:6."""
    if d > 31 or f > 127:
        raise Unsupported("RC5 address > 31 or command > 127")
    field = 0 if f > 63 else 1
    return [1, field, toggle & 1] + _msb(d, 5) + _msb(f & 0x3F, 6)


def rc5_timings(bits):
    u = RC5_UNIT
    levels = []
    for b in bits:                     # 1 = space then mark, 0 = mark then space
        levels += [(False, u), (True, u)] if b else [(True, u), (False, u)]
    return _merge(levels)


def rc6_bits(d: int, f: int, toggle: int = 0) -> list[int]:
    """Mode 0: start bit, mode 000, toggle, D:8, F:8 (toggle is double width)."""
    if d > 255 or f > 255:
        raise Unsupported("RC6 mode 0 address or command > 255")
    return [1, 0, 0, 0, toggle & 1] + _msb(d, 8) + _msb(f, 8)


def rc6_timings(bits):
    u = RC6_UNIT
    levels = [(True, 6 * u), (False, 2 * u)]
    for i, b in enumerate(bits):       # 1 = mark then space, 0 = space then mark
        w = 2 * u if i == 4 else u     # the toggle bit is twice as long
        levels += [(True, w), (False, w)] if b else [(False, w), (True, w)]
    return _merge(levels)


# ── dispatch ──────────────────────────────────────────────────────────────────
@dataclass
class Encoded:
    frequency_hz: int
    durations: list[int]
    bits_hex: str        # transmission-order hex, for a future DECODED form
    bit_length: int


def _enc(freq, bits, timings) -> Encoded:
    return Encoded(freq, timings(bits), bits_to_hex(bits), len(bits))


def encode_irdb(protocol: str, device: int, subdevice: int, function: int) -> Encoded:
    """IRDB rows: protocol name, device (D), subdevice (S, -1 = default), function (F)."""
    p = protocol.strip().upper()
    d, s, f = device, subdevice, function
    if p in ("NEC", "NEC1", "NEC2"):
        s = (~d & 0xFF) if s < 0 else s
        return _enc(38000, nec_bits(d, s, f), nec_timings)
    if p in ("NECX1", "NECX2"):
        s = d if s < 0 else s
        return _enc(38000, nec_bits(d, s, f), lambda b: nec_timings(b, short_header=True))
    if p == "RC5":
        return _enc(36000, rc5_bits(d, f), rc5_timings)
    if p == "RC6":
        return _enc(36000, rc6_bits(d, f), rc6_timings)
    if p in ("SONY12", "SONY15", "SONY20"):
        n = int(p[4:])
        s = 0 if s < 0 else s
        return _enc(40000, sony_bits(n, f, d, s), sony_timings)
    if p == "JVC":
        return _enc(38000, jvc_bits(d, f), jvc_timings)
    if p == "PANASONIC":
        s = 0 if s < 0 else s
        return _enc(37000, panasonic_bits(d, s, f), panasonic_timings)
    raise Unsupported(protocol)


def _flipper_bytes(text: str) -> list[int]:
    return [int(x, 16) for x in text.split()]


def encode_flipper(protocol: str, address: str, command: str) -> Encoded:
    """Flipper parsed signals: address and command are 4 little-endian bytes."""
    p = protocol.strip().upper()
    a, c = _flipper_bytes(address), _flipper_bytes(command)
    if p == "NEC":
        return _enc(38000, nec_bits(a[0], ~a[0] & 0xFF, c[0]), nec_timings)
    if p == "NECEXT":
        return _enc(38000, nec_bits(a[0], a[1], c[0], c[1]), nec_timings)
    if p == "SAMSUNG32":
        return _enc(38000, samsung32_bits(a[0], c[0]), samsung32_timings)
    if p in ("RC5", "RC5X"):
        return _enc(36000, rc5_bits(a[0], c[0]), rc5_timings)
    if p == "RC6":
        return _enc(36000, rc6_bits(a[0], c[0]), rc6_timings)
    if p == "SIRC":
        return _enc(40000, sony_bits(12, c[0], a[0]), sony_timings)
    if p == "SIRC15":
        return _enc(40000, sony_bits(15, c[0], a[0]), sony_timings)
    if p == "SIRC20":
        addr = a[0] | (a[1] << 8)
        return _enc(40000, sony_bits(20, c[0], addr & 0x1F, addr >> 5), sony_timings)
    raise Unsupported(protocol)
