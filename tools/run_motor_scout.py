#!/usr/bin/env python3
"""Student-operated, one-run M1-positive scout. Import/help never touch devices.

Requires wheels clear, fixed support, battery protection, reachable power
cutoff and exclusive local pigpio use. Software acknowledgements are not wheel
motion or physical stop measurements. No direction/duty/duration override exists.
"""

import argparse
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import statistics
import subprocess
import sys
import time

from hw import limits
from hw.mdd3a_gpio import MDD3AGPIO, command_deadline_s, load_gpio_config
from src.sensing.complementary import finite_number
from src.sensing.imu_calib import (CORRECTED_FIELDS, apply_body_pitch, apply_gyro_bias,
    load_body_pitch, load_gyro_bias, validate_body_pitch, validate_gyro_bias)
from src.sensing.mpu6050 import MPU6050, SAMPLE_RATE_HZ
from tools.collect_imu import CSVWriter, FIELDS as SENSOR_FIELDS

ROOT = Path(__file__).resolve().parents[1]
BASELINE_S = 1.0
POST_S = 1.0
PREPARATION_SECONDS = 10
FIELDS = SENSOR_FIELDS + CORRECTED_FIELDS + (
    "phase", "command_t", "wave_end_bound_s", "compute_s")


def trial_limits():
    return {name: finite_number(getattr(limits, name), name) for name in (
        "MOTOR_MAX_DUTY", "MOTOR_TEST_DUTY", "MOTOR_TEST_MAX_SECONDS",
        "MOTOR_TEST_START_TILT_DEG", "MOTOR_TEST_MAX_TILT_DEG", "MAX_TILT_DEG")}


def validate_setup(bias, body, config):
    bias, body = validate_gyro_bias(bias), validate_body_pitch(body)
    if bias["schema"] != "mpu6050-gyro-bias-v1" or bias["bias_dps"] != body["gyro_bias_dps"]:
        raise ValueError("require matching adopted gyro/body calibration")
    if tuple(config["channels"][c][k] for c in ("m1", "m2")
             for k in ("a_bcm", "b_bcm")) != (27, 17, 24, 23) or config["pwm_hz"] != 1000:
        raise ValueError("require the approved wiring and PWM setting")
    values = trial_limits()
    if (not 0 < values["MOTOR_TEST_DUTY"] <= values["MOTOR_MAX_DUTY"] <= 0.10 or
            not 2*command_deadline_s() < values["MOTOR_TEST_MAX_SECONDS"] <= 0.30 or
            not 0 < values["MOTOR_TEST_START_TILT_DEG"] <= 5 or
            not values["MOTOR_TEST_START_TILT_DEG"] <= values["MOTOR_TEST_MAX_TILT_DEG"] <= 10 or
            values["MOTOR_TEST_MAX_TILT_DEG"] > values["MAX_TILT_DEG"]):
        raise ValueError("trial limits exceed the approved scout")
    return bias, body, values


def run_trial(sensor, stream, *, bias, body, config, vbat, driver_factory,
              confirm, clock=time.monotonic, sleep=time.sleep, metadata=None,
              power_sequence="isolated_setup", cold_boot_no_motion_reported=False,
              single_start_confirmed=False, countdown_notify=print):
    """Dependency-injected acquisition; tests supply FakePi and fake I2C only."""
    bias, body, caps = validate_setup(bias, body, config)
    if power_sequence not in ("isolated_setup", "cold_boot_connected"):
        raise ValueError("unknown power sequence")
    cold_boot = power_sequence == "cold_boot_connected"
    if type(single_start_confirmed) is not bool or (single_start_confirmed and not cold_boot):
        raise ValueError("single-start authorization requires the cold-boot sequence")
    if ((cold_boot and cold_boot_no_motion_reported is not True) or
            (not cold_boot and cold_boot_no_motion_reported is not False)):
        raise ValueError("explicit cold-boot stationary observation is required")
    if finite_number(vbat, "pre-run battery voltage") <= 0:
        raise ValueError("positive manual pre-run voltage is required")
    duration = caps["MOTOR_TEST_MAX_SECONDS"]
    seconds = BASELINE_S + duration + POST_S
    target = round(seconds*SAMPLE_RATE_HZ)
    record = metadata if metadata is not None else {}
    record.update(schema="m1-single-scout-v1", status="running", reason="",
        rate_hz=SAMPLE_RATE_HZ, sensor_rate_hz=100.0, seconds=seconds,
        target_samples=target, samples=0, i2c_err=0, control_ticks=0,
        baseline_s=BASELINE_S, post_s=POST_S, limits=caps,
        command_kind="daemon_ack_not_physical_measurement", motor_interface="pigpio_one_shot_wave",
        physical_verdict="pending_student_observation", control_ready=False,
        vbat=vbat, vbat_source="manual_pre_run", wiring=deepcopy(config),
        gyro_bias=deepcopy(bias), body_pitch=deepcopy(body), nonzero_commands=0,
        wave_window_s=command_deadline_s(), prepared_under_isolation=False,
        student_arm_confirmed=False, stop_errors=[])
    if cold_boot:
        record.update(schema="m1-single-scout-v2", power_sequence=power_sequence,
            cold_boot_no_motion_reported=True, boot_observation_source="student_report",
            boot_gpio_waveform_measured=False, pre_program_output_limit_verified=False)
    if single_start_confirmed:
        record.update(schema="m1-single-scout-v3", student_arm_confirmed=True,
            start_authorization_kind="student_single_confirmation_before_preparation",
            preparation_seconds=PREPARATION_SECONDS, preparation_completed=False,
            preparation_elapsed_s=None)
    writer = CSVWriter(stream, diagnostics=True, fields=FIELDS)
    driver = None
    times = []
    previous = None
    try:
        if cold_boot:
            # Already powered: request Low before slower sensor configuration.
            # This cannot establish the GPIO state before this program started.
            driver = driver_factory()
            record["driver_start"] = driver.snapshot()
        record["registers_start"] = sensor.configure(sleep=sleep)
        if single_start_confirmed:
            preparation_start = clock()
            try:
                for remaining in range(PREPARATION_SECONDS, 0, -1):
                    countdown_notify(remaining)
                    sleep(1.0)
            finally:
                elapsed = finite_number(clock()-preparation_start, "preparation duration")
                record["preparation_elapsed_s"] = elapsed
            if elapsed < PREPARATION_SECONDS:
                raise ValueError("preparation interval was not completed")
            record["preparation_completed"] = True
        # The legacy isolated setup validates the IMU before touching GPIO.
        before = clock()
        probe = apply_body_pitch(apply_gyro_bias(sensor.read(), bias), body)
        probe_elapsed = clock()-before
        angle_ok = abs(probe["theta_deg"]) <= caps["MOTOR_TEST_START_TILT_DEG"]
        timing_ok = 0 <= probe_elapsed < command_deadline_s()
        record["initial_probe"] = dict(sample=deepcopy(probe), read_convert_s=probe_elapsed,
            angle_gate="PASS" if angle_ok else "FAIL", timing_gate="PASS" if timing_ok else "FAIL")
        if not angle_ok or not timing_ok:
            failed = ", ".join(name for name, ok in (("starting angle", angle_ok),
                                                      ("read/correction time", timing_ok)) if not ok)
            raise ValueError(f"initial gate rejected ({failed}): theta_deg={probe['theta_deg']:.6f}, "
                             f"read_convert_ms={1000*probe_elapsed:.6f}")
        if not cold_boot:
            driver = driver_factory()
            record["prepared_under_isolation"] = True
            record["driver_start"] = driver.snapshot()
        if not single_start_confirmed and confirm() is not True:
            raise ValueError("student declined the single M1-positive arm")
        record["student_arm_confirmed"] = True
        # The probe consumed DATA_RDY; schedule a new epoch for the next sample.
        start = clock() + 1/SAMPLE_RATE_HZ
        deadline = start + BASELINE_S + duration
        # Reserve both the driver's sample-to-send budget and finite wave tail.
        last_sample = deadline - 2*command_deadline_s()
        drive_finished = False
        for tick in range(target):
            delay = start + tick/SAMPLE_RATE_HZ - clock()
            if delay > 0:
                sleep(delay)
            before = clock()
            row = dict(tick=tick, vbat=vbat, i2c_err=record["i2c_err"], valid=1,
                error="", u_l=0.0, u_r=0.0, command_t="", wave_end_bound_s="")
            try:
                try:
                    sample = sensor.read()
                except OSError:
                    record["i2c_err"] += 1
                    raise
                acquired = clock()
                t = acquired-start
                row.update(apply_body_pitch(apply_gyro_bias(sample, bias), body),
                           t=t, read_s=acquired-before)
                if (not 0 <= row["read_s"] < command_deadline_s() or
                        not 0 <= t < seconds or
                        (previous is None and t >= command_deadline_s()) or
                        (previous is not None and not 0 < acquired-previous < command_deadline_s())):
                    raise ValueError("sensor/host timing violation")
                theta = finite_number(row["theta_deg"], "relative pitch")
                if abs(theta) > caps["MOTOR_TEST_MAX_TILT_DEG"]:
                    raise ValueError("scout tilt cutoff exceeded")
                if t < BASELINE_S:
                    row["phase"] = "baseline"
                    if abs(theta) > caps["MOTOR_TEST_START_TILT_DEG"]:
                        raise ValueError("baseline starting angle outside limit")
                elif not drive_finished and acquired < last_sample:
                    row["phase"] = "drive"
                    if not driver.armed:
                        if abs(theta) > caps["MOTOR_TEST_START_TILT_DEG"]:
                            raise ValueError("starting angle outside limit")
                        driver.arm(student_present=True)
                    state = driver.update(caps["MOTOR_TEST_DUTY"], 0.0, theta,
                                          sample_time_s=acquired, sensor_ok=True)
                    sent = clock()
                    if (tuple(state["last_limited"]) != (caps["MOTOR_TEST_DUTY"], 0.0) or
                            tuple(state["last_quantized"]) != (caps["MOTOR_TEST_DUTY"], 0.0) or
                            sent + command_deadline_s() > deadline):
                        raise ValueError("command gate or total waveform budget violation")
                    row.update(u_l=state["last_quantized"][0], u_r=state["last_quantized"][1],
                               command_t=sent-start, wave_end_bound_s=sent-start+command_deadline_s())
                    record["nonzero_commands"] += 1
                else:
                    row["phase"] = "post"
                    if not drive_finished:
                        driver.disarm()
                        drive_finished = True
                finished = clock()
                row["compute_s"] = finished-acquired
                if (not 0 <= row["compute_s"] or finished-before >= command_deadline_s() or
                        finished-start >= seconds):
                    raise ValueError("processing deadline violation")
                previous = acquired
                times.append(t)
                record["control_ticks"] += 1
            except Exception as exc:
                # Stop before handing an error row to the writer.
                try:
                    driver.disarm()
                except Exception as stop_exc:
                    record["stop_errors"].append(str(stop_exc))
                row.setdefault("t", clock()-start)
                row.update(valid=0, i2c_err=record["i2c_err"], error=f"{type(exc).__name__}: {exc}")
            writer.put(row)
            if row["valid"] != 1:
                raise ValueError(row["error"])
        if not drive_finished or record["nonzero_commands"] == 0:
            raise ValueError("nonzero M1 path did not execute")
        record["registers_end"] = sensor.verify_settings()
        record["status"] = "complete"
    except KeyboardInterrupt:
        record.update(status="void", reason="interrupted by student")
    except Exception as exc:
        record.update(status="void", reason=f"{type(exc).__name__}: {exc}")
    finally:
        if driver is not None:
            try:
                driver.close()
            except Exception as exc:
                record["stop_errors"].append(str(exc))
                record.update(status="void", reason="stop command not confirmed")
            record["driver_end"] = driver.snapshot()
        try:
            writer.close()
        except Exception as exc:
            record.update(status="void", reason=f"CSV writer: {exc}")
        gaps = [b-a for a,b in zip(times, times[1:])]
        record.update(samples=writer.rows, writer_diagnostics=writer.report(),
            mean_dt_s=statistics.fmean(gaps) if gaps else None,
            max_dt_s=max(gaps) if gaps else None)
    return record


def confirm_single_start(input_fn=input, print_fn=print):
    """One explicit authorization before preparation; never an inferred input."""
    print_fn("All wiring must have been completed with ALL power off. Wheels clear, "
             "body fixed, battery protection and reachable power cutoff required. "
             "External fuse absent; battery overcurrent cutoff rating unverified. "
             "If either motor moved during boot, cut power and stop; do not continue.")
    print_fn("Keep wiring unchanged while powered. Report boot-to-now stationary observation; "
             "this program cannot guarantee or measure GPIO before it starts.")
    print_fn("Authorize ONE M1 electrical +10% scout, <=0.3s. After this confirmation you get "
             "10 seconds to hold the body upright, wheels clear. There is no further typing. "
             "Sensor/angle/timing gates must pass before any nonzero command.")
    return input_fn("Confirm setup, boot observation and this single run; type START_M1_ONCE: ") == "START_M1_ONCE"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--vbat", type=float, required=True)
    parser.add_argument("--student-present", action="store_true")
    parser.add_argument("--cold-boot-connected", action="store_true",
                        help="wiring completed with all power off, then booted under student observation")
    args = parser.parse_args()
    try:
        if not args.student_present:
            raise ValueError("explicit --student-present required")
        if not args.cold_boot_connected:
            raise ValueError("explicit --cold-boot-connected required; do not reconnect live wiring")
        if args.output.suffix != ".csv" or finite_number(args.vbat, "vbat") <= 0:
            raise ValueError("require .csv output and positive pre-run voltage")
        sidecar = Path(str(args.output)+".json")
        if any(p.exists() or p.is_symlink() for p in (args.output, sidecar)):
            raise ValueError("output pair already exists; never overwrite")
        bias = load_gyro_bias(ROOT/"config/imu_gyro_bias.json")
        body = load_body_pitch(ROOT/"config/imu_body_pitch_preview.json")
        config = load_gpio_config(ROOT/"config/mdd3a_gpio.json")
        validate_setup(bias, body, config)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print("Require exclusive daemon use and no other motor program.")
    if not confirm_single_start():
        print("CANCELLED: no devices opened")
        return 1
    record = dict(started_at=datetime.now().astimezone().isoformat())
    try:
        from smbus2 import SMBus
        record["code_base_commit"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        record["code_working_tree_modified"] = bool(subprocess.check_output(
            ["git", "status", "--porcelain", "--", "hw", "src/sensing", "tools/run_motor_scout.py",
             "tools/check_motor_scout.py", "config"], cwd=ROOT, text=True).strip())
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", newline="") as stream, sidecar.open("x") as meta:
            json.dump(record, meta, indent=2); meta.flush()
            try:
                with SMBus(1) as bus:
                    run_trial(MPU6050(bus), stream, bias=bias, body=body, config=config,
                        vbat=args.vbat, confirm=None, metadata=record,
                        driver_factory=lambda: MDD3AGPIO(config, student_present=True),
                        power_sequence="cold_boot_connected", cold_boot_no_motion_reported=True,
                        single_start_confirmed=True,
                        countdown_notify=lambda remaining: print(f"READY_IN: {remaining}", flush=True))
            except Exception as exc:
                record.update(status="void", reason=f"{type(exc).__name__}: {exc}")
            meta.seek(0); json.dump(record, meta, indent=2, allow_nan=False)
            meta.write("\n"); meta.truncate()
    except (ImportError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"VOID: {exc}", file=sys.stderr)
        return 1
    print(f"{record['status'].upper()}: {args.output} samples={record.get('samples', 0)} "
          "PHYSICAL_MOTION_AND_STOP_PENDING_STUDENT")
    if "initial_probe" in record:
        probe = record["initial_probe"]
        print(f"INITIAL_THETA_DEG: {probe['sample']['theta_deg']:.6f} "
              f"ANGLE_GATE: {probe['angle_gate']} "
              f"READ_CONVERT_MS: {1000*probe['read_convert_s']:.6f} "
              f"TIMING_GATE: {probe['timing_gate']}")
    print("Keep wheels clear and wiring unchanged. Before changing wiring, shut down Pi and "
          "cut all power. Cut power immediately on unexpected motion. Report actual "
          "wheel/direction/stop; do not increase or repeat automatically.")
    return 0 if record["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
