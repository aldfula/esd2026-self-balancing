#!/usr/bin/env python3
"""Replay one validated v3 log through filter candidates and unactuated PD.

No GPIO/I2C library or motor-enable option exists in this program. Candidate
requests are analysis values; applied commands always pass a disabled gate.
"""

import argparse
from copy import deepcopy
import csv
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys

from hw import limits
from src.control.pd import pd_terms
from src.sensing.complementary import ComplementaryPitch, finite_number
from src.sensing.mpu6050 import SAMPLE_RATE_HZ

ROOT = Path(__file__).resolve().parents[1]
FIELDS = ("t", "tick", "dt_s", "theta_accel_deg", "gyro_dps", "theta_filtered_deg",
          "alpha", "p_term", "d_term", "u_request", "u_l", "u_r", "stopped")


def validate_config(config):
    expected = {"schema", "mode", "rate_hz", "tau_candidates_s", "pd", "windows_s", "evidence"}
    if not isinstance(config, dict) or set(config) != expected:
        raise ValueError("invalid replay configuration fields")
    if config["schema"] != "balance-offline-replay-v1" or config["mode"] != "offline_only":
        raise ValueError("replay must be offline_only")
    if finite_number(config["rate_hz"], "rate_hz") != SAMPLE_RATE_HZ:
        raise ValueError("replay rate must match the acquired host rate")
    candidates = config["tau_candidates_s"]
    if not isinstance(candidates, list) or len(candidates) < 2:
        raise ValueError("at least two distinct filter candidates are required")
    for value in candidates:
        ComplementaryPitch(value, config["rate_hz"])
    if len(set(candidates)) != len(candidates):
        raise ValueError("duplicate filter time constants")
    gains = config["pd"]
    if not isinstance(gains, dict) or set(gains) != {
            "kp_duty_per_deg", "kd_duty_per_dps", "ki", "target_deg"}:
        raise ValueError("invalid PD gain fields")
    pd_terms(0.0, 0.0, kp=gains["kp_duty_per_deg"], kd=gains["kd_duty_per_dps"],
             target_deg=gains["target_deg"])
    if finite_number(gains["ki"], "ki") != 0:
        raise ValueError("this replay implements PD only; ki must be zero")
    if gains["kp_duty_per_deg"] == gains["kd_duty_per_dps"] == 0:
        raise ValueError("zero gains cannot verify the PD request path")
    windows = config["windows_s"]
    if not isinstance(windows, list) or not windows:
        raise ValueError("observation windows are required")
    names = set()
    for window in windows:
        if not isinstance(window, dict) or set(window) != {"name", "start", "end"}:
            raise ValueError("invalid observation window")
        name = window["name"]
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("window names must be nonempty and distinct")
        names.add(name)
        start = finite_number(window["start"], "window start")
        end = finite_number(window["end"], "window end")
        if not 0 <= start < end:
            raise ValueError("invalid observation interval")
    evidence = config["evidence"]
    if not isinstance(evidence, dict) or set(evidence) != {"source_log", "source_commit", "scope"}:
        raise ValueError("invalid replay evidence")
    if any(not isinstance(value, str) or not value.strip() for value in evidence.values()):
        raise ValueError("replay evidence requires nonempty strings")
    sha = evidence["source_commit"]
    if len(sha) != 40 or any(x not in "0123456789abcdef" for x in sha):
        raise ValueError("replay source_commit must be a full SHA")
    return deepcopy(config)


def load_config(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate replay configuration key: {key}")
            result[key] = value
        return result
    with open(path) as stream:
        return validate_config(json.load(stream, object_pairs_hook=unique))


def _window_stats(trace, windows):
    result = []
    for window in windows:
        selected = [row for row in trace if window["start"] <= row["t"] < window["end"]]
        if len(selected) < 2:
            raise ValueError(f"not enough samples in window {window['name']}")
        stats = {"name": window["name"], "start": window["start"], "end": window["end"],
                 "samples": len(selected)}
        for field in ("theta_accel_deg", "theta_filtered_deg"):
            values = [row[field] for row in selected]
            stats[field] = {"mean": statistics.fmean(values), "sd": statistics.stdev(values)}
        result.append(stats)
    return result


def replay_rows(rows, record, config):
    """Run a complete validated input; no result files or hardware are touched."""
    config = validate_config(config)
    if (record.get("schema") != "mpu6050-sensor-v3" or record.get("status") != "complete" or
            record.get("samples") != len(rows) or len(rows) < 2 or
            record.get("rate_hz") != config["rate_hz"] or
            record.get("body_pitch", {}).get("control_ready") is not False):
        raise ValueError("replay requires a complete non-control-ready v3 input")
    gains = config["pd"]
    traces, summaries = [], []
    for tau in config["tau_candidates_s"]:
        fusion = ComplementaryPitch(tau, config["rate_hz"])
        trace = []
        previous = None
        for index, row in enumerate(rows):
            if (int(row["tick"]) != index or str(row["valid"]) != "1" or
                    int(row["i2c_err"]) != 0 or row.get("error", "") != ""):
                raise ValueError("invalid input tick or sensor state")
            time = finite_number(float(row["t"]), "sample time")
            if time < 0 or (index == 0 and time >= 1.5 / config["rate_hz"]):
                raise ValueError("invalid first sample time")
            dt = None if previous is None else time - previous
            accel = finite_number(float(row["theta_deg"]), "source theta_deg")
            rate = finite_number(float(row["gyro_dps"]), "source gyro_dps")
            filtered = fusion.update(accel, rate, dt)
            terms = pd_terms(filtered, rate, kp=gains["kp_duty_per_deg"],
                             kd=gains["kd_duty_per_dps"], target_deg=gains["target_deg"])
            left, right, stopped = limits.limit_motor_commands(
                terms["u_request"], terms["u_request"], filtered, sensor_ok=False, enabled=False)
            if left != 0 or right != 0 or stopped is not True:
                raise ValueError("offline motor gate did not stop both outputs")
            trace.append(dict(t=time, tick=index, dt_s=0.0 if dt is None else dt,
                theta_accel_deg=accel, gyro_dps=rate, theta_filtered_deg=filtered,
                alpha="" if fusion.alpha is None else fusion.alpha,
                **terms, u_l=left, u_r=right, stopped=1))
            previous = time
        requests = [row["u_request"] for row in trace]
        span = max(requests) - min(requests)
        if span <= 0:
            raise ValueError("PD request never changed; no meaningful execution")
        summaries.append(dict(tau_s=tau, ticks=len(trace),
            max_abs_theta_deg=max(abs(row["theta_filtered_deg"]) for row in trace),
            max_abs_difference_from_accel_deg=max(abs(
                (row["theta_filtered_deg"]-row["theta_accel_deg"]+180)%360-180) for row in trace),
            u_request_min=min(requests), u_request_max=max(requests), u_request_span=span,
            max_abs_applied_output=max(abs(row[name]) for row in trace for name in ("u_l", "u_r")),
            windows=_window_stats(trace, config["windows_s"])))
        traces.append(trace)
    if all(trace == traces[0] for trace in traces[1:]):
        raise ValueError("different time constants produced identical traces")
    return traces, summaries


def run_replay(source_path, config_path, output_prefix):
    config = load_config(config_path)
    source_path = Path(source_path).resolve()
    expected_source = (ROOT / config["evidence"]["source_log"]).resolve()
    if source_path != expected_source:
        raise ValueError("input does not match the configuration's evidence source")
    checked = subprocess.run([sys.executable, "-B", str(ROOT/"tools/check_log.py"),
        str(source_path), "--rate", str(config["rate_hz"]), "--imu"],
        cwd=ROOT, capture_output=True, text=True)
    if checked.returncode != 0:
        raise ValueError("source integrity failed: " + checked.stdout.strip())
    with source_path.open() as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames is None or len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise ValueError("duplicate or missing source columns")
        rows = list(reader)
    with open(str(source_path)+".json") as stream:
        record = json.load(stream)
    paths = [Path(f"{output_prefix}-tau{i+1:02d}.csv") for i in range(len(config["tau_candidates_s"]))]
    summary_path = Path(f"{output_prefix}-summary.json")
    for path in [*paths, summary_path]:
        if path.exists() or path.is_symlink():
            raise ValueError(f"output already exists: {path}")
    traces, candidates = replay_rows(rows, record, config)
    code_paths = ["src/sensing/complementary.py", "src/control/pd.py", "tools/replay_balance.py",
                  "config/balance_offline_replay.json"]
    code_base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    code_modified = bool(subprocess.check_output(["git", "status", "--porcelain", "--", *code_paths],
                                               cwd=ROOT, text=True).strip())
    times = [float(row["t"]) for row in rows]
    gaps = [b-a for a,b in zip(times,times[1:])]
    report = dict(schema="balance-offline-replay-result-v1", mode="offline_only",
        motor_interface="none", actuation_enabled=False, control_ready=False,
        code_base_commit=code_base, code_working_tree_modified=code_modified,
        source_log=str(source_path), source_commit=config["evidence"]["source_commit"],
        source_samples=len(rows), physical_repeats=0, source_run_count=1,
        source_vbat=record["vbat"], input_integrity_message=checked.stdout.strip(),
        mean_dt_s=statistics.fmean(gaps), max_dt_s=max(gaps),
        source_gyro_bias=record["gyro_bias"], source_body_pitch=record["body_pitch"],
        motor_max_duty_at_replay=limits.MOTOR_MAX_DUTY, replay_config=config,
        candidates=candidates, output_files=[str(path) for path in paths])
    for path, trace in zip(paths, traces):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader(); writer.writerows(trace)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    with summary_path.open("x") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--config", type=Path, default=ROOT/"config/balance_offline_replay.json")
    parser.add_argument("--output-prefix", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = run_replay(args.input, args.config, args.output_prefix)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.SubprocessError) as exc:
        print(f"VOID: {exc}", file=sys.stderr)
        return 1
    print(result["input_integrity_message"])
    for candidate in result["candidates"]:
        final = candidate["windows"][-1]["theta_filtered_deg"]["sd"]
        print(f"tau={candidate['tau_s']:.3f}s ticks={candidate['ticks']} "
              f"final_window_sd={final:.6f}deg "
              f"max_difference={candidate['max_abs_difference_from_accel_deg']:.6f}deg "
              f"request_span={candidate['u_request_span']:.6f} "
              f"applied_max={candidate['max_abs_applied_output']:.6f}")
    print("OFFLINE_ONLY: no GPIO/I2C access; applied motor outputs remain zero.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
