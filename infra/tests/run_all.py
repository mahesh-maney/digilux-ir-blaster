"""Run every test suite and print one summary.

Run: ./.venv/bin/python tests/run_all.py
Each suite runs in its own process (they set environment variables and start
moto at import), and its last line is "<n> passed, <m> failed".
"""
import glob
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
total_pass = total_fail = 0
broken = []
for path in sorted(glob.glob(os.path.join(HERE, "test_*.py"))):
    name = os.path.basename(path)
    proc = subprocess.run([sys.executable, path], capture_output=True, text=True,
                          cwd=os.path.dirname(HERE))
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    match = next((re.match(r"(\d+) passed, (\d+) failed", line) for line in reversed(lines)
                  if re.match(r"\d+ passed, \d+ failed", line)), None)
    if not match:
        broken.append(name)
        print(f"{name:34} CRASHED (exit {proc.returncode})")
        print("    " + (proc.stderr.strip().splitlines() or ["no output"])[-1])
        continue
    passed, failed = int(match[1]), int(match[2])
    total_pass += passed
    total_fail += failed
    print(f"{name:34} {passed:4} passed, {failed} failed")
    if failed:
        broken.append(name)
        for line in lines:
            if line.lstrip().startswith("FAIL:"):
                print("    " + line.strip())

print(f"\n{total_pass} passed, {total_fail} failed, {len(broken)} suite(s) not green")
sys.exit(1 if broken else 0)
