"""Encoder tests against IRremoteESP8266's own reference vectors.

Two kinds of check, both from IRremoteESP8266 (data/raw/IRremoteESP8266/test):
  - parameters -> wire bits: its encodeX() expectations (e.g. Samsung
    address 0x07 / command 0x99 -> 0xE0E09966)
  - wire bits -> timings: its sendX() output strings, copied below so this
    test runs without the data/ checkout. Durations must agree within 10%
    (our timings follow the IRP definitions; IRremoteESP8266 uses slightly
    different constants, e.g. a 1725 us JVC "1" space against IRP's 1575 us).

Run: python3 scripts/tests/test_ir_encoders.py
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ir_encoders as E  # noqa: E402

PASSED, FAILED = 0, 0


def check(name, ok, detail=""):
    global PASSED, FAILED
    if ok:
        PASSED += 1
    else:
        FAILED += 1
        print(f"  FAIL: {name} {detail}")


ESP = {
    'sendNEC(0xAA00FF55)':
        'f38000d33m8960s4480m560s1680m560s560m560s1680m560s560m560s1680m560s560m560s1680m560s560m560s560m560s560m560s560m560s560m560s560m560s560m560s560m560s560m560s1680m560s1680m560s1680m560s1680m560s1680m560s1680m560s1680m560s1680m560s560m560s1680m560s560m560s1680m560s560m560s1680m560s560m560s1680m560s40320',
    'sendSAMSUNG(0xE0E09966)':
        'f38000d33m4480s4480m560s1680m560s1680m560s1680m560s560m560s560m560s560m560s560m560s560m560s1680m560s1680m560s1680m560s560m560s560m560s560m560s560m560s560m560s1680m560s560m560s560m560s1680m560s1680m560s560m560s560m560s1680m560s560m560s1680m560s1680m560s560m560s560m560s1680m560s1680m560s560m560s47040',
    'sendSony(0x240C, kSony20Bits)':
        'f40000d33m2400s600m600s600m600s600m600s600m600s600m600s600m600s600m1200s600m600s600m600s600m1200s600m600s600m600s600m600s600m600s600m600s600m600s600m1200s600m1200s600m600s600m600s16200m2400s600m600s600m600s600m600s600m600s600m600s600m600s600m1200s600m600s600m600s600m1200s600m600s600m600s600m600s600m600s600m600s600m600s600m1200s600m1200s600m600s600m600s16200m2400s600m600s600m600s600m600s600m600s600m600s600m600s600m1200s600m600s600m600s600m1200s600m600s600m600s600m600s600m600s600m600s600m600s600m1200s600m1200s600m600s600m600s16200',
    'sendSony(0x240C, kSony15Bits)':
        'f40000d33m2400s600m600s600m1200s600m600s600m600s600m1200s600m600s600m600s600m600s600m600s600m600s600m600s600m1200s600m1200s600m600s600m600s22200m2400s600m600s600m1200s600m600s600m600s600m1200s600m600s600m600s600m600s600m600s600m600s600m600s600m1200s600m1200s600m600s600m600s22200m2400s600m600s600m1200s600m600s600m600s600m1200s600m600s600m600s600m600s600m600s600m600s600m600s600m1200s600m1200s600m600s600m600s22200',
    'sendRC5(0x175, kRC5Bits)':
        'f36000d25m889s889m1778s889m889s889m889s1778m1778s1778m889s889m889s889m1778s1778m1778s1778m889s89775',
    'sendRC6(0x0)':
        'f36000d33m2664s888m444s888m444s444m444s444m444s888m888s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s83028',
    'sendRC6(0x1FFFF)':
        'f36000d33m2664s888m444s888m444s444m444s444m1332s888m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s444m444s83472',
    'sendRC6(0x15555)':
        'f36000d33m2664s888m444s888m444s444m444s444m1332s1332m888s888m888s888m888s888m888s888m888s888m888s888m888s888m888s83472',
    'sendJVC(0xC2B8)':
        'f38000d33m8400s4200m525s1725m525s1725m525s525m525s525m525s525m525s525m525s1725m525s525m525s1725m525s525m525s1725m525s1725m525s1725m525s525m525s525m525s525m525s21675',
    'sendPanasonic64(0x40040190ED7C)':
        'f36700d50m3456s1728m432s432m432s1296m432s432m432s432m432s432m432s432m432s432m432s432m432s432m432s432m432s432m432s432m432s432m432s1296m432s432m432s432m432s432m432s432m432s432m432s432m432s432m432s432m432s432m432s1296m432s1296m432s432m432s432m432s1296m432s432m432s432m432s432m432s432m432s1296m432s1296m432s1296m432s432m432s1296m432s1296m432s432m432s1296m432s432m432s1296m432s1296m432s1296m432s1296m432s1296m432s432m432s432m432s102384'
}


def esp_durations(text):
    """'f38000d33m8960s4480...' -> durations without the final gap."""
    vals = [int(n) for kind, n in re.findall(r"([ms])(\d+)", text)]
    return vals[:-1] if re.findall(r"([ms])\d+", text)[-1] == "s" else vals


def close(ours, ref, tol=0.10):
    if len(ours) != len(ref):
        return False, f"{len(ours)} durations vs {len(ref)}"
    worst = max(abs(a - b) / b for a, b in zip(ours, ref))
    return worst <= tol, f"worst deviation {worst:.1%}"


def hex_of(bits):
    return E.bits_to_hex(bits)


# ── parameters -> bits (IRremoteESP8266 encodeX vectors) ─────────────────────
check("NEC (1, 2)", hex_of(E.nec_bits(1, ~1 & 0xFF, 2)) == "807F40BF")
check("NEC (0x59, 0x16)", hex_of(E.nec_bits(0x59, ~0x59 & 0xFF, 0x16)) == "9A656897")
check("NEC extended (0x159, 0x16) via Flipper NECext",
      E.encode_flipper("NECext", "59 01 00 00", "16 E9 00 00").bits_hex == "9A806897")
check("Flipper NEC = NEC (1, 2)",
      E.encode_flipper("NEC", "01 00 00 00", "02 00 00 00").bits_hex == "807F40BF")
check("IRDB NEC1 default subdevice = ~device",
      E.encode_irdb("NEC1", 1, -1, 2).bits_hex == "807F40BF")
for (a, c), want in (((0x07, 0x99), "E0E09966"), ((0x05, 0x33), "A0A0CC33"),
                     ((0x1F, 0xA0), "F8F805FA"), ((0x01, 0x01), "8080807F")):
    check(f"Samsung32 ({a:#x}, {c:#x})", hex_of(E.samsung32_bits(a, c)) == want)
check("Samsung32 power is E0E040BF", hex_of(E.samsung32_bits(0x07, 0x02)) == "E0E040BF")
for (n, f, d, s), want in (((12, 21, 1, 0), "A90"), ((12, 0x7F, 0x1F, 0), "FFF"),
                           ((15, 21, 1, 0), "5480"), ((15, 21, 0xAA, 0), "5455"),
                           ((20, 1, 1, 1), "81080"), ((20, 0x56, 0x1A, 0xE2), "6AB47")):
    check(f"Sony{n} ({f}, {d}, {s})", hex_of(E.sony_bits(n, f, d, s)) == want,
          hex_of(E.sony_bits(n, f, d, s)))
check("RC5 (1, 1) address+command bits", hex_of(E.rc5_bits(1, 1)[3:]) == "041")
check("RC5 (0x1F, 0x3F)", hex_of(E.rc5_bits(0x1F, 0x3F)[3:]) == "7FF")
check("Panasonic layout and checksum",
      hex_of(E.panasonic_bits(0x80, 0x09, 0xB7)) == "40040190ED7C")

# ── bits -> timings (IRremoteESP8266 sendX output) ───────────────────────────
cases = [
    ("NEC 0xAA00FF55", E.nec_timings(E._msb(0xAA00FF55, 32)), "sendNEC(0xAA00FF55)"),
    ("Samsung32 0xE0E09966", E.samsung32_timings(E._msb(0xE0E09966, 32)),
     "sendSAMSUNG(0xE0E09966)"),
    ("Sony20 0x240C x3", E.sony_timings(E._msb(0x240C, 20)), "sendSony(0x240C, kSony20Bits)"),
    ("Sony15 0x240C x3", E.sony_timings(E._msb(0x240C, 15)), "sendSony(0x240C, kSony15Bits)"),
    ("RC5 D=5 F=53", E.rc5_timings(E.rc5_bits(5, 53)), "sendRC5(0x175, kRC5Bits)"),
    ("RC6 0x0", E.rc6_timings(E.rc6_bits(0, 0)), "sendRC6(0x0)"),
    ("RC6 toggle FF FF", E.rc6_timings(E.rc6_bits(0xFF, 0xFF, toggle=1)), "sendRC6(0x1FFFF)"),
    ("RC6 toggle 55 55", E.rc6_timings(E.rc6_bits(0x55, 0x55, toggle=1)), "sendRC6(0x15555)"),
    ("JVC 0xC2B8", E.jvc_timings(E._msb(0xC2B8, 16)), "sendJVC(0xC2B8)"),
    ("Panasonic 0x40040190ED7C", E.panasonic_timings(E._msb(0x40040190ED7C, 48)),
     "sendPanasonic64(0x40040190ED7C)"),
]
for name, ours, ref in cases:
    ok, detail = close(ours, esp_durations(ESP[ref]))
    check(f"timings {name}", ok, detail)
    print(f"  {name:28} {detail}")

# ── shape rules the IR API relies on ─────────────────────────────────────────
for name, enc in (("NEC", E.encode_irdb("NEC", 4, -1, 8)),
                  ("RC5", E.encode_irdb("RC5", 0, -1, 12)),
                  ("Sony12", E.encode_irdb("Sony12", 1, -1, 21))):
    check(f"{name}: odd count (starts and ends with a mark)", len(enc.durations) % 2 == 1)
    check(f"{name}: all positive", all(d > 0 for d in enc.durations))
try:
    E.encode_irdb("Proton", 1, -1, 1)
    check("unknown protocol raises Unsupported", False)
except E.Unsupported:
    check("unknown protocol raises Unsupported", True)

print(f"{PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
