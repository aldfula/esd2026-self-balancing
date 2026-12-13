#!/usr/bin/env python3
"""Validate software evidence of one M1 scout; physical verdict stays pending."""

import argparse
import csv
import json
import math
from pathlib import Path
import statistics
import struct
import subprocess
import sys

from src.sensing.complementary import finite_number
from src.sensing.imu_calib import (RAW_FIELDS, UNIT_FIELDS, CORRECTED_FIELDS,
    apply_body_pitch, apply_gyro_bias, convert_sample)
from src.sensing.mpu6050 import REGISTERS, SAMPLE_RATE_HZ
from tools.run_motor_scout import FIELDS, ROOT, validate_setup


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate metadata key: {key}")
        result[key] = value
    return result


def validate_rows(rows, record):
    schema = record.get("schema") if isinstance(record, dict) else None
    if schema not in ("m1-single-scout-v1", "m1-single-scout-v2", "m1-single-scout-v3"):
        raise ValueError("unknown scout schema")
    expected = dict(schema=schema, status="complete", reason="",
        rate_hz=SAMPLE_RATE_HZ, sensor_rate_hz=100.0, i2c_err=0,
        command_kind="daemon_ack_not_physical_measurement", motor_interface="pigpio_one_shot_wave",
        physical_verdict="pending_student_observation", baseline_s=1.0, post_s=1.0,
        wave_window_s=0.05)
    if not isinstance(record, dict) or any(record.get(k) != v for k, v in expected.items()):
        raise ValueError("run state/settings mismatch")
    if (record.get("control_ready") is not False or
            record.get("student_arm_confirmed") is not True or record.get("stop_errors") != []):
        raise ValueError("missing supervised setup or stop acknowledgement")
    boot_fields = {"power_sequence", "cold_boot_no_motion_reported", "boot_observation_source",
                   "boot_gpio_waveform_measured", "pre_program_output_limit_verified"}
    preparation_fields = {"start_authorization_kind", "preparation_seconds",
                          "preparation_completed", "preparation_elapsed_s"}
    if schema != "m1-single-scout-v3" and preparation_fields.intersection(record):
        raise ValueError("legacy record cannot contain single-start preparation metadata")
    if schema == "m1-single-scout-v1":
        if record.get("prepared_under_isolation") is not True or boot_fields.intersection(record):
            raise ValueError("legacy isolated-setup contract mismatch")
    elif (record.get("power_sequence") != "cold_boot_connected" or
          record.get("prepared_under_isolation") is not False or
          record.get("cold_boot_no_motion_reported") is not True or
          record.get("boot_observation_source") != "student_report" or
          record.get("boot_gpio_waveform_measured") is not False or
          record.get("pre_program_output_limit_verified") is not False):
        raise ValueError("cold-boot observation/measurement contract mismatch")
    if schema == "m1-single-scout-v3":
        if (record.get("start_authorization_kind") != "student_single_confirmation_before_preparation" or
                record.get("preparation_seconds") != 10 or record.get("preparation_completed") is not True or
                finite_number(record.get("preparation_elapsed_s"), "preparation duration") < 10):
            raise ValueError("single-start preparation contract mismatch")
    bias, body, _ = validate_setup(record["gyro_bias"], record["body_pitch"], record["wiring"])
    caps = record["limits"]
    expected_caps = dict(MOTOR_MAX_DUTY=0.10, MOTOR_TEST_DUTY=0.10,
        MOTOR_TEST_MAX_SECONDS=0.30, MOTOR_TEST_START_TILT_DEG=5.0,
        MOTOR_TEST_MAX_TILT_DEG=10.0, MAX_TILT_DEG=35.0)
    if caps != expected_caps:
        raise ValueError("trial does not match approved limit snapshot")
    if (record.get("seconds") != 2.30 or len(rows) != 69 or
            any(type(record.get(k)) is not int or record[k] != 69
                for k in ("samples", "target_samples", "control_ticks"))):
        raise ValueError("full-run sample count mismatch")
    regs = {k: v for k, (_, v) in REGISTERS.items()}
    regs["WHO_AM_I"] = 0x68
    if any(record.get(k) != regs for k in ("registers_start", "registers_end")):
        raise ValueError("sensor register readback mismatch")
    end = record["driver_end"]
    if (end.get("zero_command_confirmed") is not True or end.get("closed") is not True or
            end.get("armed") is not False or end.get("fault_latched") is not False or
            end.get("stop_errors") != [] or tuple(end.get("last_limited", ())) != (0, 0) or
            tuple(end.get("last_quantized", ())) != (0, 0) or
            end.get("stop_confirmation_kind") != "daemon_command_ack_only"):
        raise ValueError("final stop command not confirmed")
    if record["vbat_source"] != "manual_pre_run" or finite_number(record["vbat"], "vbat") <= 0:
        raise ValueError("manual pre-run voltage missing")
    compared = 0
    def equal(actual, expected, label):
        nonlocal compared
        if not math.isclose(finite_number(float(actual), label), expected, rel_tol=0, abs_tol=1e-12):
            raise ValueError("numeric field mismatch: " + label)
        compared += 1
    if schema == "m1-single-scout-v3":
        probe = record["initial_probe"]
        if (set(probe) != {"sample", "read_convert_s", "angle_gate", "timing_gate"} or
                probe["angle_gate"] != "PASS" or probe["timing_gate"] != "PASS" or
                not 0 <= finite_number(probe["read_convert_s"], "probe duration") < .05):
            raise ValueError("invalid initial probe gate")
        sample = probe["sample"]
        if set(sample) != set((*RAW_FIELDS, *UNIT_FIELDS, *CORRECTED_FIELDS, "theta_deg", "gyro_dps")):
            raise ValueError("initial probe sample fields mismatch")
        raw = [sample[k] for k in RAW_FIELDS]
        if any(type(v) is not int or not -32768 <= v <= 32767 for v in raw):
            raise ValueError("invalid initial probe raw sample")
        expected_probe = apply_body_pitch(apply_gyro_bias(convert_sample(struct.pack(">7h", *raw)), bias), body)
        for field in (*UNIT_FIELDS, *CORRECTED_FIELDS, "theta_deg", "gyro_dps"):
            equal(sample[field], expected_probe[field], "initial " + field)
        if abs(expected_probe["theta_deg"]) > 5:
            raise ValueError("initial starting angle exceeds limit")
    times, sends, ends = [], [], []
    seen_drive = False
    seen_post = False
    phases = {k: 0 for k in ("baseline", "drive", "post")}
    for index, row in enumerate(rows):
        if (set(row) != set(FIELDS) or row["tick"] != str(index) or
                row["valid"] != "1" or row["i2c_err"] != "0" or row["error"] != ""):
            raise ValueError("invalid fields/tick/sensor state")
        raw = [int(row[k]) for k in RAW_FIELDS]
        if any(not -32768 <= v <= 32767 for v in raw):
            raise ValueError("raw sample out of range")
        sample = apply_body_pitch(apply_gyro_bias(convert_sample(struct.pack(">7h", *raw)), bias), body)
        for field in (*UNIT_FIELDS, *CORRECTED_FIELDS, "theta_deg", "gyro_dps"):
            equal(row[field], sample[field], field)
        theta = sample["theta_deg"]
        if abs(theta) > 10:
            raise ValueError("scout tilt cutoff exceeded")
        t, read, compute = (finite_number(float(row[k]), k) for k in ("t", "read_s", "compute_s"))
        if (not 0 <= t < 2.3 or read < 0 or compute < 0 or read+compute >= 0.05 or
                t+compute >= 2.3 or (index == 0 and t >= 0.05) or
                (times and not 0 < t-times[-1] < 0.05)):
            raise ValueError("host timing violation")
        phase = row["phase"]
        if phase not in phases:
            raise ValueError("unknown trial phase")
        phases[phase] += 1
        equal(row["vbat"], record["vbat"], "row voltage")
        if row["wheel_l"] != "" or row["wheel_r"] != "":
            raise ValueError("wheel speed was not measured")
        equal(row["u_r"], 0, "inactive M2")
        if phase == "drive":
            if seen_post or not 1.0 <= t < 1.2 or (not seen_drive and abs(theta) > 5):
                raise ValueError("drive phase/starting angle violation")
            seen_drive = True
            equal(row["u_l"], 0.1, "M1 positive duty")
            send, bound = (finite_number(float(row[k]), k) for k in ("command_t", "wave_end_bound_s"))
            if not t <= send < t+0.05 or bound > 1.3:
                raise ValueError("total waveform duration budget exceeded")
            equal(bound, send+0.05, "finite wave end bound")
            sends.append(send); ends.append(bound)
        else:
            equal(row["u_l"], 0, "inactive M1")
            if row["command_t"] != "" or row["wave_end_bound_s"] != "":
                raise ValueError("stopped row has a waveform")
            if phase == "baseline":
                if seen_drive or seen_post or not t < 1 or abs(theta) > 5:
                    raise ValueError("baseline gate violated")
            else:
                seen_post = True
                if not seen_drive or t < 1.2:
                    raise ValueError("post observation before drive finished")
        times.append(t)
    if (not all(phases.values()) or len(sends) != record["nonzero_commands"] or
            type(record["nonzero_commands"]) is not int):
        raise ValueError("nonzero path/phase count not verified")
    gaps = [b-a for a,b in zip(times, times[1:])]
    equal(record["mean_dt_s"], statistics.fmean(gaps), "mean dt")
    equal(record["max_dt_s"], max(gaps), "max dt")
    return dict(samples=len(rows), recomputed_fields=compared, phases=phases,
        nonzero_commands=len(sends), max_dt_s=max(gaps),
        command_span_bound_s=max(ends)-min(sends),
        physical_verdict="pending_student_observation")


def check_capture(path):
    path = Path(path)
    # Base sample-count/timing integrity is checked before any interpretation.
    checked = subprocess.run([sys.executable, "-B", str(ROOT/"tools/check_log.py"),
        str(path), "--rate", "30"], cwd=ROOT, text=True, capture_output=True)
    if checked.returncode:
        raise ValueError("log integrity failed: " + checked.stdout.strip())
    with path.open() as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(FIELDS):
            raise ValueError("unexpected/duplicate CSV header")
        rows = list(reader)
    with Path(str(path)+".json").open() as stream:
        record = json.load(stream, object_pairs_hook=unique)
    return validate_rows(rows, record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    try:
        result = check_capture(args.log)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.SubprocessError) as exc:
        print(f"VOID: {exc}")
        return 1
    print(f"SOFTWARE_PASS: n={result['samples']} fields={result['recomputed_fields']} "
          f"commands={result['nonzero_commands']} PHYSICAL_MOTION_AND_STOP_PENDING_STUDENT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
