#!/usr/bin/env python3
"""Read-only diagnosis of a (possibly VOID) PD motor-scout run.

Reports the run verdict and reconstructs the first anomaly in time order
(AGENTS.md 5-1): the sidecar status/reason plus the last CSV row, which the
scout marks valid=0 with an error string when a tick trips. Touches no sensor
or actuator; it only reads the CSV and its .csv.json sidecar.

Run from the repository root:
  python3 -B -m tools.diagnose_scout_void logs/experiments/<run>.csv
"""

import argparse
import csv
import json
from pathlib import Path
import sys


COUNTERS = ("samples", "control_ticks", "pd_ticks", "drive_updates",
            "nonzero_commands", "applied_command_changes", "i2c_err",
            "mean_dt_s", "max_dt_s", "fault_latched")


def load_sidecar(csv_path):
    sidecar = Path(str(csv_path) + ".json")
    if not sidecar.exists():
        raise SystemExit(f"sidecar not found: {sidecar}")
    with sidecar.open() as stream:
        return json.load(stream)


def read_rows(csv_path):
    with Path(csv_path).open(newline="") as stream:
        return list(csv.DictReader(stream))


def first_invalid(rows):
    for row in rows:
        if row.get("valid") not in ("1", 1):
            return row
    return None


def fmt(value):
    return "<none>" if value is None else value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="scout CSV (its .csv.json must sit beside it)")
    args = parser.parse_args()
    if args.csv.suffix != ".csv":
        raise SystemExit("pass the .csv file (the sidecar is read automatically)")
    if not args.csv.exists():
        raise SystemExit(f"CSV not found: {args.csv}")

    record = load_sidecar(args.csv)
    rows = read_rows(args.csv)

    print(f"== run: {args.csv.name}")
    print(f"schema      : {fmt(record.get('schema'))}")
    print(f"mode        : {fmt(record.get('mode'))}")
    print(f"status      : {fmt(record.get('status'))}")
    print(f"reason      : {fmt(record.get('reason'))}")
    stop_errors = record.get("stop_errors") or []
    print(f"stop_errors : {stop_errors if stop_errors else '<none>'}")

    print("-- counters")
    for key in COUNTERS:
        print(f"  {key:<24}: {fmt(record.get(key))}")

    print("-- first anomaly (time order, AGENTS.md 5-1)")
    bad = first_invalid(rows)
    if bad is None:
        print("  no invalid row in the CSV")
    else:
        print(f"  tick    : {fmt(bad.get('tick'))}")
        print(f"  t_s     : {fmt(bad.get('t'))}")
        print(f"  phase   : {fmt(bad.get('phase'))}")
        print(f"  theta   : {fmt(bad.get('theta_deg'))}")
        print(f"  filtered: {fmt(bad.get('theta_filtered_deg'))}")
        print(f"  i2c_err : {fmt(bad.get('i2c_err'))}")
        print(f"  error   : {fmt(bad.get('error'))}")

    moved = (record.get("drive_updates") or 0) and (record.get("nonzero_commands") or 0)
    print("-- summary")
    print(f"  motor command path executed (nonzero drive): {'YES' if moved else 'NO'}")
    print(f"  CSV rows read: {len(rows)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
