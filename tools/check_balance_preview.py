#!/usr/bin/env python3
"""Check timing, raw-derived values and disabled outputs of a realtime preview."""

import argparse
import csv
import json
import math
from pathlib import Path
import statistics
import struct
import subprocess
import sys

from hw import limits
from hw.mdd3a import validate_wiring
from src.control.pd import pd_terms
from src.sensing.complementary import ComplementaryPitch, finite_number
from src.sensing.imu_calib import (RAW_FIELDS, UNIT_FIELDS, CORRECTED_FIELDS,
    apply_body_pitch, apply_gyro_bias, convert_sample, validate_body_pitch, validate_gyro_bias)
from src.sensing.mpu6050 import REGISTERS, SAMPLE_RATE_HZ
from tools.preview_balance import FIELDS
from tools.replay_balance import validate_config

ROOT = Path(__file__).resolve().parents[1]


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate metadata key: {key}")
        result[key] = value
    return result


def validate_rows(rows, record):
    """Check after base timing integrity; do not touch devices or output files."""
    expected = {"schema": "balance-realtime-preview-v1", "mode": "motor_disconnected_preview",
        "status": "complete", "reason": "", "rate_hz": SAMPLE_RATE_HZ,
        "sensor_rate_hz": 100.0, "axis_frame": "body_pitch_preview",
        "motor_interface": "memory_only", "i2c_err": 0,
        "max_tilt_deg": limits.MAX_TILT_DEG}
    if not isinstance(record,dict) or not rows:
        raise ValueError("require run metadata and rows")
    if not 0 <= finite_number(record.get("motor_max_duty"), "recorded duty cap") <= 1:
        raise ValueError("invalid recorded duty cap")
    for name,value in expected.items():
        if record.get(name) != value:
            raise ValueError(f"run record {name} mismatch")
    for name,value in {"actuation_enabled":False, "control_ready":False,
                       "fault_latched":False, "mock_closed":True}.items():
        if record.get(name) is not value:
            raise ValueError(f"run record {name} mismatch")
    if "stop_error" in record or "writer_error" in record:
        raise ValueError("run has a stop/writer error")
    seconds = finite_number(record["seconds"],"duration")
    target = math.ceil(seconds*SAMPLE_RATE_HZ)
    if seconds < 2/SAMPLE_RATE_HZ or target != len(rows):
        raise ValueError("full-run sample count mismatch")
    for field in ("target_samples","samples","control_ticks"):
        if type(record.get(field)) is not int or record[field] != target:
            raise ValueError(f"run record {field} mismatch")
    if record.get("mock_write_count") != 4*(target+2):
        raise ValueError("mock writes did not execute at every tick and close")
    bias_state, body_state = record["gyro_bias"],record["body_pitch"]
    if (set(bias_state) != {"applied","config"} or bias_state["applied"] is not True or
            set(body_state) != {"applied","control_ready","config"} or
            body_state["applied"] is not True or body_state["control_ready"] is not False):
        raise ValueError("explicit non-control-ready calibration is required")
    bias = validate_gyro_bias(bias_state["config"])
    body = validate_body_pitch(body_state["config"])
    if bias["bias_dps"] != body["gyro_bias_dps"]:
        raise ValueError("body/gyro bias mismatch")
    analysis = validate_config(record["analysis_config"])
    wiring = validate_wiring(record["wiring_config"])
    tau = finite_number(record["tau_s"],"tau_s")
    if tau not in analysis["tau_candidates_s"]:
        raise ValueError("unknown tau candidate")
    pins = {str(wiring["channels"][name][key]) for name in ("m1","m2")
            for key in ("a_bcm","b_bcm")}
    final = record.get("final_mock_pin_duties")
    if not isinstance(final,dict) or set(final) != pins or any(final.values()):
        raise ValueError("final mock outputs are not all zero")
    regs = {name:value for name,(_,value) in REGISTERS.items()}
    regs["WHO_AM_I"] = 0x68
    for phase in ("registers_start","registers_end"):
        if record.get(phase) != regs:
            raise ValueError(f"{phase} mismatch")
    vbat = record["vbat"]
    if vbat is not None and finite_number(vbat,"vbat") <= 0:
        raise ValueError("invalid pre-run voltage")
    if record["vbat_source"] != ("unmeasured" if vbat is None else "manual_pre_run"):
        raise ValueError("wrong voltage source")
    fusion = ComplementaryPitch(tau,SAMPLE_RATE_HZ)
    gains = analysis["pd"]
    previous = None
    times,computes,requests = [],[],[]
    compared = 0
    def equal(actual,value,label):
        if not math.isclose(finite_number(float(actual),label),value,rel_tol=0,abs_tol=1e-12):
            raise ValueError(f"recomputed value mismatch: {label}")
    for index,row in enumerate(rows):
        if set(row) != set(FIELDS) or int(row["tick"]) != index:
            raise ValueError("unexpected fields or tick")
        if row["valid"] != "1" or row["i2c_err"] != "0" or row["error"] != "":
            raise ValueError("invalid sensor row")
        raw = tuple(int(row[field]) for field in RAW_FIELDS)
        if any(value < -32768 or value > 32767 for value in raw):
            raise ValueError("raw value outside signed range")
        sample = apply_body_pitch(apply_gyro_bias(convert_sample(struct.pack(">7h",*raw)),bias),body)
        for field in (*UNIT_FIELDS,*CORRECTED_FIELDS,"theta_deg","gyro_dps"):
            equal(row[field],sample[field],field)
            compared += 1
        t = finite_number(float(row["t"]),"sample time")
        read = finite_number(float(row["read_s"]),"read duration")
        compute = finite_number(float(row["compute_s"]),"compute duration")
        if (not 0 <= t < seconds or not 0 <= read or not 0 <= compute or
                read+compute >= 1.5/SAMPLE_RATE_HZ or
                (index == 0 and t >= 1.5/SAMPLE_RATE_HZ) or t+compute >= seconds):
            raise ValueError("host deadline violation")
        dt = None if previous is None else t-previous
        filtered = fusion.update(sample["theta_deg"],sample["gyro_dps"],dt)
        if abs(filtered) > limits.MAX_TILT_DEG:
            raise ValueError("tilt cutoff exceeded")
        terms = pd_terms(filtered,sample["gyro_dps"],kp=gains["kp_duty_per_deg"],
                         kd=gains["kd_duty_per_dps"],target_deg=gains["target_deg"])
        for field,value in dict(theta_filtered_deg=filtered,dt_s=0 if dt is None else dt,**terms).items():
            equal(row[field],value,field)
            compared += 1
        if index == 0:
            if row["alpha"] != "":
                raise ValueError("initial alpha must be empty")
        else:
            equal(row["alpha"],fusion.alpha,"alpha")
            compared += 1
        for field in ("u_l","u_r","mock_m1a","mock_m1b","mock_m2a","mock_m2b"):
            equal(row[field],0,field)
            compared += 1
        if row["stopped"] != "1" or row["wheel_l"] != "" or row["wheel_r"] != "":
            raise ValueError("outputs must be stopped and wheels unmeasured")
        if (vbat is None and row["vbat"] != "") or (vbat is not None and float(row["vbat"]) != vbat):
            raise ValueError("pre-run voltage mismatch")
        times.append(t); computes.append(compute); requests.append(terms["u_request"])
        previous = t
    gaps = [b-a for a,b in zip(times,times[1:])]
    for name,value in {"mean_dt_s":statistics.fmean(gaps),"max_dt_s":max(gaps),
                       "max_compute_s":max(computes),
                       "request_span":max(requests)-min(requests)}.items():
        equal(record[name],value,name)
    return {"samples":target,"recomputed_numeric_fields":compared,
            "mean_dt_s":statistics.fmean(gaps),"max_dt_s":max(gaps),
            "max_compute_s":max(computes),"request_span":max(requests)-min(requests),
            "max_abs_output":0.0}


def check_capture(path):
    path = Path(path)
    checked = subprocess.run([sys.executable,"-B",str(ROOT/"tools/check_log.py"),
        str(path),"--rate",str(SAMPLE_RATE_HZ)],cwd=ROOT,capture_output=True,text=True)
    if checked.returncode != 0:
        raise ValueError("timing integrity failed: "+checked.stdout.strip()+checked.stderr.strip())
    with path.open() as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(FIELDS):
            raise ValueError("unexpected/duplicate preview CSV header")
        rows = list(reader)
    with Path(str(path)+".json").open() as stream:
        record = json.load(stream,object_pairs_hook=_unique)
    return validate_rows(rows,record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log",type=Path)
    args = parser.parse_args()
    try:
        result = check_capture(args.log)
    except (OSError,ValueError,KeyError,TypeError,OverflowError,subprocess.SubprocessError) as exc:
        print(f"VOID: {exc}")
        return 1
    print(f"PASS: n={result['samples']} max_gap={1000*result['max_dt_s']:.3f}ms "
          f"request_span={result['request_span']:.6f} applied_max=0 MOCK_ONLY")
    return 0


if __name__ == "__main__":
    sys.exit(main())
