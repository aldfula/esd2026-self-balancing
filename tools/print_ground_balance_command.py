#!/usr/bin/env python3
"""Print the tethered ground-balance scout command for the student to run.

This helper NEVER drives a motor. It only fills in the timestamp (from the
system clock) and a student-entered battery voltage, then PRINTS the command
string. Per AGENTS.md section 3-1, the student runs the motor command by hand
beside the device; this script does not execute it.
"""

import argparse
import subprocess
import sys


def run_tag(number):
    try:
        value = int(number)
    except (TypeError, ValueError):
        raise SystemExit(f"invalid run number {number!r}: enter a positive integer")
    if value < 1:
        raise SystemExit(f"run number must be >= 1, got {value}")
    return f"r{value:02d}"


def read_voltage(prompt_fn=input):
    raw = prompt_fn("Pre-run battery voltage [V] (measured just now): ").strip()
    try:
        vbat = float(raw)
    except ValueError:
        raise SystemExit(f"invalid voltage {raw!r}: enter a positive number")
    if not (vbat > 0):
        raise SystemExit(f"voltage must be positive, got {vbat}")
    return vbat


def timestamp():
    # AGENTS.md section 1-2: timestamps come from an actual date reading.
    return subprocess.check_output(["date", "+%Y-%m-%d-%H%M"], text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", default=1,
                        help="run number for the output filename (default: 1 -> r01)")
    args = parser.parse_args()
    tag = run_tag(args.run)
    stamp = timestamp()
    vbat = read_voltage()
    output = f"logs/experiments/{stamp}-ground-balance-{tag}.csv"
    command = (
        "python3 -B -m tools.run_pd_motor_scout "
        "--candidate ground-balance --cold-boot-connected --student-present "
        f"--vbat {vbat:g} --output {output}"
    )
    print()
    print("Run THIS command yourself, beside the device (AGENTS.md 3-1):")
    print()
    print("  " + command)
    print()
    print(f"timestamp={stamp}  vbat={vbat:g}V  output={output}")
    print("This helper did not run any motor command.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
