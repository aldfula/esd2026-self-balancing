#!/usr/bin/env python3
"""Sensor-only 30 Hz filter/PD preview with memory-only, disabled outputs.

Physical collection must be run by the student with motor supply disconnected.
There is no GPIO backend or motor-enable option. Example gains and the explicit
tau candidate are analysis settings, not approved balancing parameters.
"""

import argparse
from copy import deepcopy
from datetime import datetime
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import time

from hw import limits
from hw.mdd3a import MDD3APreview, load_wiring
from src.control.pd import pd_terms
from src.sensing.complementary import ComplementaryPitch, finite_number
from src.sensing.imu_calib import (CORRECTED_FIELDS, apply_body_pitch, apply_gyro_bias,
    load_body_pitch, load_gyro_bias, validate_body_pitch, validate_gyro_bias)
from src.sensing.mpu6050 import MPU6050, SAMPLE_RATE_HZ
from tools.collect_imu import CSVWriter, FIELDS as SENSOR_FIELDS
from tools.replay_balance import load_config, validate_config

ROOT = Path(__file__).resolve().parents[1]
EXTRA_FIELDS = ("theta_filtered_deg", "dt_s", "alpha", "p_term", "d_term", "u_request",
                "mock_m1a", "mock_m1b", "mock_m2a", "mock_m2b", "stopped", "compute_s")
FIELDS = SENSOR_FIELDS + CORRECTED_FIELDS + EXTRA_FIELDS


class RealtimePreview:
    """Stateful acquisition-time calculations, always with disabled mock output."""

    def __init__(self, bias, body, wiring, analysis_config, tau_s):
        self.bias = validate_gyro_bias(bias)
        self.body = validate_body_pitch(body)
        if self.body["gyro_bias_dps"] != self.bias["bias_dps"]:
            raise ValueError("explicit body and gyro bias must match")
        self.analysis = validate_config(analysis_config)
        tau = finite_number(tau_s, "tau_s")
        if tau not in self.analysis["tau_candidates_s"]:
            raise ValueError("tau must be an explicit analysis candidate")
        self.fusion = ComplementaryPitch(tau, SAMPLE_RATE_HZ)
        self.motor = MDD3APreview(wiring)
        self.previous_t = None
        self.ticks = 0
        self.faulted = False
        self.mock_writes = 0
        self.stop_error = None
        self._check_zero()

    def _check_zero(self):
        report = self.motor._report(True)
        if (not report["mock_zero_confirmed"] or
                any(report["gpio_duties"].values()) or
                any(value != 0 for _, value in self.motor.gpio.events)):
            raise ValueError("preview mock output was not zero")
        self.mock_writes += len(self.motor.gpio.events)
        self.motor.gpio.events.clear()  # Bounded lifetime; counts retain execution evidence.

    def trip(self):
        self.faulted = True
        self.fusion.faulted = True
        try:
            self.motor.stop()
            self._check_zero()
        except Exception as exc:
            self.stop_error = str(exc)

    def close(self):
        self.motor.close()
        self._check_zero()

    def step(self, sample, t_s, read_s):
        if self.faulted or self.motor.closed:
            raise ValueError("realtime preview fault is latched or closed")
        try:
            t = finite_number(t_s, "sample time")
            read = finite_number(read_s, "read duration")
            bound = 1.5 / SAMPLE_RATE_HZ
            if t < 0 or not 0 <= read < bound or (self.previous_t is None and t >= bound):
                raise ValueError("invalid or late first sample/read")
            dt = None if self.previous_t is None else t - self.previous_t
            row = apply_body_pitch(apply_gyro_bias(sample, self.bias), self.body)
            filtered = self.fusion.update(row["theta_deg"], row["gyro_dps"], dt)
            if abs(filtered) > limits.MAX_TILT_DEG:
                raise ValueError("preview tilt cutoff")
            gains = self.analysis["pd"]
            terms = pd_terms(filtered, row["gyro_dps"], kp=gains["kp_duty_per_deg"],
                             kd=gains["kd_duty_per_dps"], target_deg=gains["target_deg"])
            # The common request is only a numeric candidate, not a verified
            # forward-to-M1/M2 polarity mapping. Enable is never offered.
            report = self.motor.update(terms["u_request"], terms["u_request"], filtered,
                                       sensor_ok=True, enabled=False)
            if report["stopped"] is not True or report["signed_inputs"] != (0, 0):
                raise ValueError("preview motor gate did not stop both outputs")
            self._check_zero()
            self.previous_t = t
            self.ticks += 1
            return dict(row, theta_filtered_deg=filtered, dt_s=0 if dt is None else dt,
                        alpha="" if self.fusion.alpha is None else self.fusion.alpha,
                        **terms, u_l=0.0, u_r=0.0, mock_m1a=0.0, mock_m1b=0.0,
                        mock_m2a=0.0, mock_m2b=0.0, stopped=1)
        except Exception:
            self.trip()
            raise


def run_preview(sensor, stream, *, bias, body, wiring, analysis_config, tau_s,
                seconds=30.0, vbat=None, clock=time.monotonic, sleep=time.sleep,
                metadata=None):
    seconds = finite_number(seconds, "duration")
    if seconds < 2 / SAMPLE_RATE_HZ:
        raise ValueError("duration must allow two samples")
    if vbat is not None and finite_number(vbat, "vbat") <= 0:
        raise ValueError("manual battery voltage must be positive")
    runtime = RealtimePreview(bias, body, wiring, analysis_config, tau_s)
    record = metadata if metadata is not None else {}
    if "schema" in record:
        raise ValueError("metadata already contains run state")
    record.update(schema="balance-realtime-preview-v1", mode="motor_disconnected_preview",
        status="running", reason="", rate_hz=SAMPLE_RATE_HZ, sensor_rate_hz=100.0,
        seconds=seconds, target_samples=math.ceil(seconds*SAMPLE_RATE_HZ), samples=0,
        axis_frame="body_pitch_preview", motor_interface="memory_only",
        actuation_enabled=False, control_ready=False, i2c_err=0,
        gyro_bias={"applied": True, "config": deepcopy(runtime.bias)},
        body_pitch={"applied": True, "control_ready": False, "config": deepcopy(runtime.body)},
        analysis_config=deepcopy(runtime.analysis), tau_s=runtime.fusion.tau_s,
        wiring_config=deepcopy(runtime.motor._config),
        motor_max_duty=limits.MOTOR_MAX_DUTY, max_tilt_deg=limits.MAX_TILT_DEG,
        vbat=vbat, vbat_source="manual_pre_run" if vbat is not None else "unmeasured")
    writer = CSVWriter(stream, diagnostics=True, fields=FIELDS)
    times, computes, requests = [], [], []
    try:
        record["registers_start"] = sensor.configure(sleep=sleep)
        start = clock()
        for tick in range(record["target_samples"]):
            delay = start + tick/SAMPLE_RATE_HZ - clock()
            if delay > 0:
                sleep(delay)
            before = clock()
            row = dict(tick=tick, vbat=vbat, i2c_err=record["i2c_err"], valid=1,
                       error="", u_l=0.0, u_r=0.0, mock_m1a=0.0, mock_m1b=0.0,
                       mock_m2a=0.0, mock_m2b=0.0, stopped=1)
            try:
                sample = sensor.read()
                acquired = clock()
                row.update(sample, t=acquired-start, read_s=acquired-before)
                row.update(runtime.step(sample, row["t"], row["read_s"]))
                finished = clock()
                row["compute_s"] = finished-acquired
                if (not 0 <= row["compute_s"] or finished < before or
                        finished-before >= 1.5/SAMPLE_RATE_HZ or finished-start >= seconds):
                    raise ValueError("host processing deadline violation")
                times.append(row["t"])
                computes.append(row["compute_s"])
                requests.append(row["u_request"])
            except Exception as exc:
                runtime.trip()
                if isinstance(exc, OSError):
                    record["i2c_err"] += 1
                now = clock()
                row.setdefault("t", now-start)
                row.setdefault("read_s", now-before)
                row.update(valid=0, i2c_err=record["i2c_err"],
                           error=f"{type(exc).__name__}: {exc}")
            writer.put(row)
            if row["valid"] != 1:
                raise ValueError(row["error"])
        record["registers_end"] = sensor.verify_settings()
        record["status"] = "complete"
    except KeyboardInterrupt:
        runtime.trip()
        record.update(status="void", reason="interrupted by user")
    except Exception as exc:
        runtime.trip()
        record.update(status="void", reason=f"{type(exc).__name__}: {exc}")
    finally:
        try:
            runtime.close()
        except Exception as exc:
            record.setdefault("stop_error", str(exc))
            if record["status"] != "void":
                record.update(status="void", reason=f"mock stop failed: {exc}")
        try:
            writer.close()
        except OSError as exc:
            if record["status"] != "void":
                record.update(status="void", reason=str(exc))
            record["writer_error"] = str(exc)
        gaps = [b-a for a,b in zip(times,times[1:])]
        record.update(samples=writer.rows, control_ticks=runtime.ticks,
            fault_latched=runtime.faulted, mock_write_count=runtime.mock_writes,
            final_mock_pin_duties=dict(runtime.motor.gpio.duties),
            mock_closed=runtime.motor.closed, writer_diagnostics=writer.report(),
            mean_dt_s=statistics.fmean(gaps) if gaps else None,
            max_dt_s=max(gaps) if gaps else None,
            max_compute_s=max(computes) if computes else None,
            request_span=max(requests)-min(requests) if requests else None)
        if runtime.stop_error:
            record["stop_error"] = runtime.stop_error
            record["status"] = "void"
            if not record["reason"]:
                record["reason"] = "mock stop not confirmed"
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--gyro-bias", type=Path, required=True)
    parser.add_argument("--body-pitch", type=Path, required=True)
    parser.add_argument("--wiring", type=Path, required=True)
    parser.add_argument("--analysis-config", type=Path, required=True)
    parser.add_argument("--tau-s", type=float, required=True)
    parser.add_argument("--seconds", type=float, default=30.0)
    parser.add_argument("--vbat", type=float)
    parser.add_argument("--bus", type=int, default=1)
    parser.add_argument("--address", type=lambda value:int(value,0), choices=(0x68,0x69), default=0x68)
    args = parser.parse_args()
    try:
        if (args.output.suffix != ".csv" or args.bus < 0 or
                finite_number(args.seconds, "duration") < 2/SAMPLE_RATE_HZ):
            raise ValueError("require .csv, nonnegative bus and at least two samples")
        if args.vbat is not None and finite_number(args.vbat, "vbat") <= 0:
            raise ValueError("manual voltage must be positive")
        bias = load_gyro_bias(args.gyro_bias)
        body = load_body_pitch(args.body_pitch)
        wiring = load_wiring(args.wiring)
        analysis = load_config(args.analysis_config)
        RealtimePreview(bias, body, wiring, analysis, args.tau_s).close()
        sidecar_path = Path(str(args.output)+".json")
        if any(p.exists() or p.is_symlink() for p in (args.output,sidecar_path)):
            raise ValueError("output already exists; no overwrite")
    except (OSError, ValueError, OverflowError, TypeError) as exc:
        parser.error(str(exc))
    record = dict(started_at=datetime.now().astimezone().isoformat(), bus=args.bus,
        address=args.address, config_paths={name:str(getattr(args,name)) for name in
            ("gyro_bias","body_pitch","wiring","analysis_config")})
    try:
        from smbus2 import SMBus
        record["code_base_commit"] = subprocess.check_output(
            ["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip()
        code_paths = ["tools/preview_balance.py", "tools/check_balance_preview.py",
            "tools/collect_imu.py", "src/sensing", "src/control", "hw",
            *record["config_paths"].values()]
        record["code_working_tree_modified"] = bool(subprocess.check_output(
            ["git","status","--porcelain","--",*code_paths],cwd=ROOT,text=True).strip())
        args.output.parent.mkdir(parents=True,exist_ok=True)
        with args.output.open("x",newline="") as stream, sidecar_path.open("x") as sidecar:
            json.dump(record,sidecar,indent=2); sidecar.flush()
            try:
                with SMBus(args.bus) as bus:
                    run_preview(MPU6050(bus,args.address),stream,bias=bias,body=body,
                        wiring=wiring,analysis_config=analysis,tau_s=args.tau_s,
                        seconds=args.seconds,vbat=args.vbat,metadata=record)
            except Exception as exc:
                record.update(status="void",reason=f"{type(exc).__name__}: {exc}")
            sidecar.seek(0); json.dump(record,sidecar,indent=2,allow_nan=False)
            sidecar.write("\n"); sidecar.truncate()
    except (ImportError,OSError,ValueError,subprocess.SubprocessError) as exc:
        print(f"VOID: {exc}",file=sys.stderr)
        return 1
    print(f"{record['status'].upper()}: {args.output} samples={record.get('samples',0)} "
          f"reason={record.get('reason','')} MOTOR_DISCONNECTED_PREVIEW_ONLY")
    return 0 if record["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
