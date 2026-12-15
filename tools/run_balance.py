#!/usr/bin/env python3
"""Student-operated continuous balance loop: complementary filter + PD.

The student runs this beside the robot (AGENTS.md 3-1). Import and --help are
inert. The loop runs at 30 Hz until one of these stops it, then commands zero:
  - filtered tilt beyond BALANCE_STOP_TILT_DEG from the upright target
    (the raw accelerometer angle jumps during wheel acceleration, so it is
    logged but only gated by the driver's MAX_TILT_DEG final cutoff)
  - Ctrl+C
  - BALANCE_MAX_SECONDS elapsed
  - any sensor, timing, filter or driver fault
Unless |u| < Kp * BALANCE_DEADBAND_DEG, a PD request u becomes
sign(u) * (min_duty + |u|), clipped to MOTOR_GROUND_BALANCE_MAX_DUTY.
min_duty is chosen per run with --min-duty, at most BALANCE_MIN_DUTY.
Each pigpio command is a finite one-shot wave that ends Low, so the motors also
stop within one wave window if this process stalls. This is a look-and-see run,
not a pre-registered experiment; do not cite it as a performance result.

Run from the repository root:
  python3 -B -m tools.run_balance --kp 0.03 --kd 0.001 --ki 0.02 --min-duty 0.2 --tau 0.5
"""

import argparse
from copy import deepcopy
from datetime import datetime
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

from hw import limits
from hw.mdd3a_gpio import MDD3AGPIO, load_gpio_config
from src.control.pd import pd_terms
from src.control.pd_motor_scout import load_config
from src.sensing.complementary import ComplementaryPitch, finite_number
from src.sensing.imu_calib import (apply_body_pitch, apply_gyro_bias, load_body_pitch,
                                   load_gyro_bias, validate_body_pitch, validate_gyro_bias)
from src.sensing.mpu6050 import SAMPLE_RATE_HZ
from tools.collect_imu import CSVWriter

ROOT = Path(__file__).resolve().parents[1]
REFERENCE_CONFIG = ROOT / 'config/pd_motor_scout_ground_balance.json'
COUNTDOWN_SECONDS = 5
SCHEMA = 'balance-continuous-v1'
TOKEN = 'START_BALANCE'
FIELDS = ('t', 'tick', 'theta_deg', 'gyro_dps', 'wheel_l', 'wheel_r', 'u_l', 'u_r',
          'vbat', 'i2c_err', 'valid', 'error', 'read_s', 'compute_s',
          'theta_filtered_deg', 'rel_deg', 'dt_s', 'p_term', 'd_term',
          'i_term', 'u_request', 'u_comp', 'u_limited', 'accel_g', 'accel_gated',
          'v_est', 'target_shift_deg', 'p_extra', 'd_extra')


def validate_ki(ki):
    ki = finite_number(ki, 'ki')
    if not 0 <= ki <= limits.BALANCE_MAX_KI:
        raise ValueError(f'ki must be in [0, {limits.BALANCE_MAX_KI}], got {ki}')
    return ki


def integrate(i_term, ki, rel_deg, dt_s):
    """Clamped integral contribution in duty units (anti-windup by clamping)."""
    cap = limits.BALANCE_MAX_I_DUTY
    if not 0 < cap <= limits.MOTOR_GROUND_BALANCE_MAX_DUTY:
        raise ValueError('invalid integral duty cap')
    value = finite_number(i_term, 'i_term') + validate_ki(ki) * finite_number(rel_deg, 'rel_deg') * \
        finite_number(dt_s, 'dt_s')
    return min(max(value, -cap), cap)


def validate_gains(kp, kd):
    kp = finite_number(kp, 'kp')
    kd = finite_number(kd, 'kd')
    if not 0 < kp <= limits.BALANCE_MAX_KP:
        raise ValueError(f'kp must be in (0, {limits.BALANCE_MAX_KP}], got {kp}')
    if not 0 <= kd <= limits.BALANCE_MAX_KD:
        raise ValueError(f'kd must be in [0, {limits.BALANCE_MAX_KD}], got {kd}')
    return kp, kd


def validate_loop_rate(value):
    value = finite_number(value, 'rate_hz')
    if value not in limits.BALANCE_RATES_HZ or value > limits.BALANCE_MAX_RATE_HZ:
        raise ValueError(f'rate must be one of {limits.BALANCE_RATES_HZ} Hz, got {value}')
    return value


def validate_target_offset(value):
    value = finite_number(value, 'target_offset_deg')
    if not abs(value) <= limits.BALANCE_MAX_TARGET_OFFSET_DEG:
        raise ValueError(f'target offset must be within +-{limits.BALANCE_MAX_TARGET_OFFSET_DEG} deg, '
                         f'got {value}')
    return value


def validate_accel_gate(value):
    value = finite_number(value, 'accel_gate_g')
    if not 0 <= value <= limits.BALANCE_MAX_ACCEL_GATE_G:
        raise ValueError(f'accel gate must be in [0, {limits.BALANCE_MAX_ACCEL_GATE_G}] g, got {value}')
    return value


def accel_magnitude(sample):
    return math.sqrt(sum(finite_number(sample[f'a{axis}_g'], 'accel') ** 2 for axis in 'xyz'))


def validate_speed_feedback(kv, v_tau):
    kv = finite_number(kv, 'kv')
    v_tau = finite_number(v_tau, 'v_tau_s')
    low, high = limits.BALANCE_V_TAU_RANGE_S
    if not 0 <= kv <= limits.BALANCE_MAX_KV_DEG:
        raise ValueError(f'kv must be in [0, {limits.BALANCE_MAX_KV_DEG}] deg per duty, got {kv}')
    if not low <= v_tau <= high:
        raise ValueError(f'v_tau must be in [{low}, {high}] s, got {v_tau}')
    return kv, v_tau


def speed_step(v_est, applied_duty, dt_s, v_tau):
    """First-order low-pass of the applied duty: a command-based wheel speed proxy."""
    dt = finite_number(dt_s, 'dt_s')
    v = finite_number(v_est, 'v_est')
    if dt <= 0:
        return v
    return v + (finite_number(applied_duty, 'duty') - v) * min(dt / v_tau, 1.)


def target_shift(kv, v_est):
    cap = limits.BALANCE_MAX_SPEED_TILT_DEG
    return min(max(-kv * v_est, -cap), cap)


def validate_gain_schedule(kp, kp_far, knee):
    kp_far = finite_number(kp_far, 'kp_far')
    knee = finite_number(knee, 'kp_knee_deg')
    low, high = limits.BALANCE_KP_KNEE_RANGE_DEG
    if kp_far != 0 and not kp <= kp_far <= limits.BALANCE_MAX_KP_FAR:
        raise ValueError(f'kp_far must be 0 (off) or in [kp, {limits.BALANCE_MAX_KP_FAR}], got {kp_far}')
    if not low <= knee <= high:
        raise ValueError(f'kp_knee must be in [{low}, {high}] deg, got {knee}')
    return kp_far, knee


def scheduled_extra(error_deg, kp, kp_far, knee):
    """Extra P beyond the knee so the slope there is kp_far; zero inside or when off."""
    if kp_far == 0:
        return 0.
    excess = abs(finite_number(error_deg, 'error_deg')) - knee
    if excess <= 0:
        return 0.
    return math.copysign((kp_far - kp) * excess, error_deg)


def validate_kd_far(kd, kd_far):
    kd_far = finite_number(kd_far, 'kd_far')
    if kd_far != 0 and not kd <= kd_far <= limits.BALANCE_MAX_KD_FAR:
        raise ValueError(f'kd_far must be 0 (off) or in [kd, {limits.BALANCE_MAX_KD_FAR}], got {kd_far}')
    return kd_far


def scheduled_d_extra(error_deg, gyro_dps, kd, kd_far, knee):
    """Extra D beyond the knee, ramped in over BALANCE_KD_FAR_RAMP_DEG; zero when off."""
    if kd_far == 0:
        return 0.
    excess = abs(finite_number(error_deg, 'error_deg')) - knee
    weight = min(max(excess / limits.BALANCE_KD_FAR_RAMP_DEG, 0.), 1.)
    return weight * (kd_far - kd) * finite_number(gyro_dps, 'gyro_dps')


def sensor_divider(rate_hz):
    """IMU SMPLRT_DIV for a loop rate: at least two fresh samples per control tick."""
    return 4 if validate_loop_rate(rate_hz) > 50 else 9


MIN_TAU_S = 0.1  # the validated ground PD reference value


def validate_tau(value):
    value = finite_number(value, 'tau_s')
    if not MIN_TAU_S <= value <= limits.BALANCE_MAX_TAU_S:
        raise ValueError(f'tau must be in [{MIN_TAU_S}, {limits.BALANCE_MAX_TAU_S}] s, got {value}')
    return value


def validate_min_duty(value):
    value = finite_number(value, 'min_duty')
    if not 0 <= value <= limits.BALANCE_MIN_DUTY:
        raise ValueError(f'min_duty must be in [0, {limits.BALANCE_MIN_DUTY}], got {value}')
    return value


def validate_min_ramp(value):
    value = finite_number(value, 'min_ramp')
    if not 0 <= value <= limits.BALANCE_MAX_MIN_RAMP:
        raise ValueError(f'min_ramp must be in [0, {limits.BALANCE_MAX_MIN_RAMP}], got {value}')
    return value


def compensate(u_request, kp, min_duty=limits.BALANCE_MIN_DUTY, min_ramp=0.):
    """Deadband on the PD request, then a minimum moving duty under it.

    The deadband is the request a pure Kp * BALANCE_DEADBAND_DEG tilt would make,
    so a fast rotation through upright (large D term) still drives the wheels.
    With min_ramp > 0 the minimum duty is added gradually over min_ramp of extra
    request beyond the deadband instead of as a step.
    """
    u = finite_number(u_request, 'u_request')
    kp = finite_number(kp, 'kp')
    low, cap = validate_min_duty(min_duty), limits.MOTOR_GROUND_BALANCE_MAX_DUTY
    if not 0 <= low < cap <= 1 or limits.BALANCE_DEADBAND_DEG < 0 or kp <= 0:
        raise ValueError('invalid balance duty constants')
    band = kp * limits.BALANCE_DEADBAND_DEG
    if abs(u) < band or u == 0:
        return 0.
    ramp = validate_min_ramp(min_ramp)
    weight = 1. if ramp == 0 else min((abs(u) - band) / ramp, 1.)
    return math.copysign(min(low * weight + abs(u), cap), u)


def reference():
    """Upright target and filter constant from the validated ground config."""
    config = load_config(REFERENCE_CONFIG)
    return config['pd']['target_deg'], config['tau_s']


def run_balance(sensor, stream, *, bias, body, kp, kd, target_deg, tau_s, vbat, min_duty, ki=0.,
                rate_hz=SAMPLE_RATE_HZ, target_offset_deg=0., accel_gate_g=0., kv=0., v_tau_s=.3,
                kp_far=0., kp_knee_deg=2., kd_far=0., min_ramp=0.,
                driver_factory, clock=time.monotonic, sleep=time.sleep, notify=print,
                metadata=None, max_seconds=None, countdown_seconds=COUNTDOWN_SECONDS):
    """All device dependencies are injected; PC tests pass fakes only."""
    bias, body = validate_gyro_bias(bias), validate_body_pitch(body)
    if bias['bias_dps'] != body['gyro_bias_dps']:
        raise ValueError('body/gyro bias mismatch')
    kp, kd = validate_gains(kp, kd)
    ki = validate_ki(ki)
    rate_hz = validate_loop_rate(rate_hz)
    min_duty = validate_min_duty(min_duty)
    tau_s = validate_tau(tau_s)
    reference_deg = finite_number(target_deg, 'target_deg')
    target_offset_deg = validate_target_offset(target_offset_deg)
    accel_gate_g = validate_accel_gate(accel_gate_g)
    kv, v_tau_s = validate_speed_feedback(kv, v_tau_s)
    kp_far, kp_knee_deg = validate_gain_schedule(kp, kp_far, kp_knee_deg)
    kd_far = validate_kd_far(kd, kd_far)
    min_ramp = validate_min_ramp(min_ramp)
    target_deg = reference_deg + target_offset_deg
    if finite_number(vbat, 'vbat') <= 0:
        raise ValueError('positive manual pre-run voltage required')
    seconds = limits.BALANCE_MAX_SECONDS if max_seconds is None else finite_number(max_seconds, 'seconds')
    if not 0 < seconds <= limits.BALANCE_MAX_SECONDS:
        raise ValueError('run time exceeds BALANCE_MAX_SECONDS')
    stop_tilt = limits.BALANCE_STOP_TILT_DEG
    if not limits.MOTOR_TEST_START_TILT_DEG < stop_tilt < limits.MAX_TILT_DEG:
        raise ValueError('balance stop tilt must lie between the start gate and MAX_TILT_DEG')
    start_tilt = limits.MOTOR_TEST_START_TILT_DEG
    fusion = ComplementaryPitch(tau_s, rate_hz)
    record = metadata if metadata is not None else {}
    record.update(schema=SCHEMA, status='running', reason='', balance_validated=False,
        kp_duty_per_deg=kp, kd_duty_per_dps=kd, ki_duty_per_deg_s=ki,
        reference_target_deg=reference_deg, target_offset_deg=target_offset_deg,
        accel_gate_g=accel_gate_g, accel_gated_ticks=0, kv_deg_per_duty=kv, v_tau_s=v_tau_s,
        speed_tilt_cap_deg=limits.BALANCE_MAX_SPEED_TILT_DEG, v_source='applied_duty_low_pass_no_encoder',
        kp_far_duty_per_deg=kp_far, kp_knee_deg=kp_knee_deg, kd_far_duty_per_dps=kd_far,
        kd_far_ramp_deg=limits.BALANCE_KD_FAR_RAMP_DEG, min_ramp=min_ramp,
        i_duty_cap=limits.BALANCE_MAX_I_DUTY, target_deg=target_deg, tau_s=fusion.tau_s,
        rate_hz=rate_hz, sensor_rate_hz=1000. / (1 + sensor_divider(rate_hz)),
        sensor_smplrt_div=sensor_divider(rate_hz), max_seconds=seconds, stop_tilt_deg=stop_tilt,
        start_tilt_deg=start_tilt, stop_tilt_basis='filtered_only', duty_cap=limits.MOTOR_GROUND_BALANCE_MAX_DUTY,
        min_duty=min_duty, min_duty_ceiling=limits.BALANCE_MIN_DUTY,
        min_duty_source='student_selected_per_run_unmeasured',
        deadband_deg=limits.BALANCE_DEADBAND_DEG, deadband_basis='pd_request_vs_kp_times_deg',
        deadband_request=kp * limits.BALANCE_DEADBAND_DEG,
        final_tilt_cutoff_deg=limits.MAX_TILT_DEG, vbat=vbat, vbat_source='manual_pre_run',
        gyro_bias=deepcopy(bias), body_pitch=deepcopy(body),
        control_ticks=0, nonzero_commands=0, i2c_err=0, max_abs_rel_deg=0., stop_t=None, stop_errors=[])
    writer = CSVWriter(stream, diagnostics=True, fields=FIELDS)
    driver = None
    times = []

    def read():
        try:
            return sensor.read()
        except OSError:
            record['i2c_err'] += 1
            raise

    def corrected(sample):
        return apply_body_pitch(apply_gyro_bias(sample, bias), body)

    try:
        driver = driver_factory()
        record['registers_start'] = sensor.configure(sleep=sleep)
        applied_div = record['registers_start'].get('SMPLRT_DIV')
        if applied_div is not None and applied_div != sensor_divider(rate_hz):
            raise ValueError(f'IMU SMPLRT_DIV {applied_div} does not match the {rate_hz:g} Hz loop')
        for remaining in range(countdown_seconds, 0, -1):
            notify(f'READY_IN: {remaining}  (hold the body upright)')
            sleep(1.)
        probe = corrected(read())
        start_rel = probe['theta_deg'] - target_deg
        record['start_rel_deg'] = start_rel
        if abs(start_rel) > start_tilt:
            raise ValueError(f'start angle {start_rel:+.2f} deg is outside +-{start_tilt:g} deg')
        driver.arm(student_present=True)
        notify('BALANCE_RUNNING: release the support. Ctrl+C stops.')
        # The probe read cleared DATA_RDY; wait one control period for a fresh sample.
        epoch = clock() + 1 / rate_hz
        previous = None
        i_term = 0.
        v_est = 0.
        for tick in range(round(seconds * rate_hz)):
            delay = epoch + tick / rate_hz - clock()
            if delay > 0:
                sleep(delay)
            before = clock()
            row = dict(tick=tick, vbat=vbat, i2c_err=record['i2c_err'], valid=1, error='',
                       wheel_l='', wheel_r='', u_l=0., u_r=0.)
            try:
                sample = corrected(read())
                acquired = clock()
                row.update(t=acquired - epoch, read_s=acquired - before,
                           theta_deg=sample['theta_deg'], gyro_dps=sample['gyro_dps'])
                dt = None if previous is None else acquired - previous
                magnitude = accel_magnitude(sample)
                gated = accel_gate_g > 0 and dt is not None and abs(magnitude - 1.) > accel_gate_g
                row.update(accel_g=magnitude, accel_gated=int(gated))
                filtered = fusion.update(sample['theta_deg'], sample['gyro_dps'], dt,
                                         accel_trusted=not gated)
                if gated:
                    record['accel_gated_ticks'] += 1
                rel = filtered - target_deg
                row.update(theta_filtered_deg=filtered, rel_deg=rel, dt_s=0. if dt is None else dt)
                record['max_abs_rel_deg'] = max(record['max_abs_rel_deg'], abs(rel))
                raw_rel = sample['theta_deg'] - target_deg
                if abs(rel) > stop_tilt:
                    record.update(status='stopped_tilt',
                                  reason=f'filtered tilt beyond +-{stop_tilt:g} deg '
                                         f'(raw {raw_rel:+.2f}, filtered {rel:+.2f})')
                    row['compute_s'] = clock() - acquired
                    times.append(row['t'])
                    writer.put(row)
                    break
                shift = target_shift(kv, v_est)
                control_target = target_deg + shift
                terms = pd_terms(filtered, sample['gyro_dps'], kp=kp, kd=kd, target_deg=control_target)
                extra = scheduled_extra(filtered - control_target, kp, kp_far, kp_knee_deg)
                terms = dict(terms, p_term=terms['p_term'] + extra, u_request=terms['u_request'] + extra)
                d_extra = scheduled_d_extra(filtered - control_target, sample['gyro_dps'], kd, kd_far,
                                            kp_knee_deg)
                terms = dict(terms, d_term=terms['d_term'] + d_extra, u_request=terms['u_request'] + d_extra)
                row['p_extra'] = extra
                row['d_extra'] = d_extra
                i_term = integrate(i_term, ki, filtered - control_target, row['dt_s'])
                terms = dict(terms, i_term=i_term, u_request=terms['u_request'] + i_term)
                command = compensate(terms['u_request'], kp, min_duty, min_ramp)
                state = driver.update(command, command, sample['theta_deg'],
                                      sample_time_s=acquired, sensor_ok=True)
                q = tuple(finite_number(x, 'quantized command') for x in state['last_quantized'])
                row.update(terms, u_comp=command, u_limited=state['last_limited'][0], u_l=q[0], u_r=q[1],
                           v_est=v_est, target_shift_deg=shift, compute_s=clock() - acquired)
                v_est = speed_step(v_est, q[0], row['dt_s'], v_tau_s)
                if any(q):
                    record['nonzero_commands'] += 1
                previous = acquired
                record['control_ticks'] += 1
                times.append(row['t'])
            except Exception as exc:
                row.setdefault('t', clock() - epoch)
                row.update(valid=0, i2c_err=record['i2c_err'], error=f'{type(exc).__name__}: {exc}')
                writer.put(row)
                raise
            writer.put(row)
        else:
            record.update(status='stopped_time', reason=f'{seconds:g} s elapsed')
    except KeyboardInterrupt:
        record.update(status='stopped_by_student', reason='Ctrl+C')
    except Exception as exc:
        record.update(status='void', reason=f'{type(exc).__name__}: {exc}')
    finally:
        if driver is not None:
            try:
                record['driver_end'] = driver.close()
            except Exception as exc:
                record['stop_errors'].append(str(exc))
                record.update(status='void', reason=f'stop not confirmed: {exc}')
            record['stop_t'] = clock()
        try:
            writer.close()
        except Exception as exc:
            record.update(status='void', reason=f'CSV writer: {exc}')
        gaps = [b - a for a, b in zip(times, times[1:])]
        record.update(samples=writer.rows, run_seconds=times[-1] if times else 0.,
            mean_dt_s=statistics.fmean(gaps) if gaps else None,
            max_dt_s=max(gaps) if gaps else None, writer_diagnostics=writer.report())
    return record


def next_output(directory, stamp, kp, kd, min_duty, tau_s, ki=0., rate_hz=SAMPLE_RATE_HZ, offset=0.,
                gate=0., kv=0., kp_far=0., kd_far=0., min_ramp=0.):
    for number in range(1, 100):
        path = directory / f'{stamp}-balance-kp{kp:g}-kd{kd:g}-ki{ki:g}-min{min_duty:g}-tau{tau_s:g}-{rate_hz:g}hz-off{offset:g}-gate{gate:g}-kv{kv:g}-kf{kp_far:g}-kdf{kd_far:g}-mr{min_ramp:g}-r{number:02d}.csv'
        sidecar = Path(str(path) + '.json')
        if not path.exists() and not sidecar.exists():
            return path
    raise ValueError('no free output name')


def read_voltage(input_fn=input):
    raw = input_fn('Battery voltage measured just now [V]: ').strip()
    try:
        vbat = float(raw)
    except ValueError:
        raise ValueError(f'invalid voltage {raw!r}')
    if not vbat > 0:
        raise ValueError('voltage must be positive')
    return vbat


PRESETS = {
    # Best exploratory run of 2026-12-15 (1408: 20.3 s to 10 deg, n = 1, not confirmed).
    'best': dict(kp=.03, kd=.001, ki=.02, min_duty=.15, tau=1., kp_far=.15, kp_knee=2., kd_far=.003,
                 kv=2., v_tau=.3, accel_gate=0., target_offset=.25, rate=50., seconds=600., min_ramp=0.),
}
TUNING = ('kp', 'kd', 'ki', 'min_duty', 'tau', 'kp_far', 'kp_knee', 'kd_far', 'kv', 'v_tau',
          'accel_gate', 'target_offset', 'rate', 'seconds', 'min_ramp')
DEFAULTS = dict(ki=0., kp_far=0., kp_knee=2., kd_far=0., kv=0., v_tau=.3, accel_gate=0.,
                target_offset=0., rate=SAMPLE_RATE_HZ, seconds=limits.BALANCE_MAX_SECONDS, min_ramp=0.)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--preset', choices=sorted(PRESETS),
                        help='use a stored setting; cannot be combined with tuning options')
    parser.add_argument('--no-log', action='store_true',
                        help='write no CSV or sidecar (demo only; not usable as an experiment record)')
    parser.add_argument('--kp', type=float, help=f'duty per deg, 0 < kp <= {limits.BALANCE_MAX_KP}')
    parser.add_argument('--ki', type=float,
                        help=f'duty per deg*s, 0 <= ki <= {limits.BALANCE_MAX_KI} (default 0); '
                             f'integral contribution clamped to +-{limits.BALANCE_MAX_I_DUTY}')
    parser.add_argument('--kd', type=float, help=f'duty per deg/s, 0 <= kd <= {limits.BALANCE_MAX_KD}')
    parser.add_argument('--min-duty', type=float,
                        help=f'minimum moving duty outside the deadband, 0 <= value <= {limits.BALANCE_MIN_DUTY}')
    parser.add_argument('--min-ramp', type=float,
                        help=f'add the minimum duty gradually over this much request beyond the deadband, '
                             f'0 = step (default), at most {limits.BALANCE_MAX_MIN_RAMP}')
    parser.add_argument('--tau', type=float,
                        help=f'complementary filter time constant [s], {MIN_TAU_S} <= tau <= {limits.BALANCE_MAX_TAU_S}')
    parser.add_argument('--kp-far', type=float,
                        help=f'P slope beyond --kp-knee, 0 = off (default), Kp..{limits.BALANCE_MAX_KP_FAR}')
    parser.add_argument('--kp-knee', type=float,
                        help=f'tilt where --kp-far starts [deg], within {limits.BALANCE_KP_KNEE_RANGE_DEG}')
    parser.add_argument('--kd-far', type=float,
                        help=f'D gain beyond --kp-knee (ramped over {limits.BALANCE_KD_FAR_RAMP_DEG:g} deg), '
                             f'0 = off (default), Kd..{limits.BALANCE_MAX_KD_FAR}')
    parser.add_argument('--kv', type=float,
                        help=f'speed feedback: target tilt shift per unit of low-passed duty [deg], '
                             f'0 = off (default), at most {limits.BALANCE_MAX_KV_DEG}')
    parser.add_argument('--v-tau', type=float,
                        help=f'speed proxy low-pass time constant [s], within {limits.BALANCE_V_TAU_RANGE_S}')
    parser.add_argument('--accel-gate', type=float,
                        help=f'skip the accel correction when ||a|-1 g| exceeds this [g], '
                             f'0 = off (default), at most {limits.BALANCE_MAX_ACCEL_GATE_G}')
    parser.add_argument('--target-offset', type=float,
                        help=f'shift of the upright target from the reference [deg], '
                             f'within +-{limits.BALANCE_MAX_TARGET_OFFSET_DEG} (default 0)')
    parser.add_argument('--rate', type=float,
                        help=f'control loop rate [Hz], one of {limits.BALANCE_RATES_HZ} (default {SAMPLE_RATE_HZ:g})')
    parser.add_argument('--seconds', type=float,
                        help=f'run time, at most {limits.BALANCE_MAX_SECONDS:g} s')
    return parser


def resolve_settings(args):
    """Return validated settings from a preset or from explicit options, never a mix."""
    given = {name: getattr(args, name) for name in TUNING if getattr(args, name) is not None}
    if args.preset is not None:
        if given:
            raise ValueError('--preset cannot be combined with ' + ', '.join(sorted(given)))
        raw = dict(PRESETS[args.preset])
    else:
        missing = [name for name in ('kp', 'kd', 'min_duty', 'tau') if name not in given]
        if missing:
            raise ValueError('missing required options: ' + ', '.join('--' + m.replace('_', '-') for m in missing))
        raw = dict(DEFAULTS, **given)
    kp, kd = validate_gains(raw['kp'], raw['kd'])
    kp_far, knee = validate_gain_schedule(kp, raw['kp_far'], raw['kp_knee'])
    kv, v_tau = validate_speed_feedback(raw['kv'], raw['v_tau'])
    seconds = finite_number(raw['seconds'], 'seconds')
    if not 0 < seconds <= limits.BALANCE_MAX_SECONDS:
        raise ValueError('seconds exceeds BALANCE_MAX_SECONDS')
    return dict(preset=args.preset, kp=kp, kd=kd, ki=validate_ki(raw['ki']),
                min_duty=validate_min_duty(raw['min_duty']), tau_s=validate_tau(raw['tau']),
                kp_far=kp_far, knee=knee, kd_far=validate_kd_far(kd, raw['kd_far']), kv=kv, v_tau=v_tau,
                gate=validate_accel_gate(raw['accel_gate']), offset=validate_target_offset(raw['target_offset']),
                rate_hz=validate_loop_rate(raw['rate']), seconds=seconds,
                min_ramp=validate_min_ramp(raw['min_ramp']))


def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        c = resolve_settings(args)
        bias = load_gyro_bias(ROOT / 'config/imu_gyro_bias.json')
        body = load_body_pitch(ROOT / 'config/imu_body_pitch_preview.json')
        wiring = load_gpio_config(ROOT / 'config/mdd3a_gpio.json')
        reference_deg, _ = reference()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    target_deg = reference_deg + c['offset']
    print(f"Continuous balance{' preset=' + c['preset'] if c['preset'] else ''}: "
          f"Kp={c['kp']:g} Kd={c['kd']:g} Ki={c['ki']:g} (|I| <= {limits.BALANCE_MAX_I_DUTY:g}) "
          f"target={target_deg:+.3f} deg (reference {reference_deg:+.3f} offset {c['offset']:+g}) "
          f"tau={c['tau_s']:g} s rate={c['rate_hz']:g} Hz accel_gate={c['gate']:g} g "
          f"kv={c['kv']:g} v_tau={c['v_tau']:g} s kp_far={c['kp_far']:g} kd_far={c['kd_far']:g} "
          f"knee={c['knee']:g} deg")
    print(f"Duty: 0 while |PD| < Kp*{limits.BALANCE_DEADBAND_DEG:g} deg = "
          f"{c['kp']*limits.BALANCE_DEADBAND_DEG:.4f}, otherwise "
          f"{c['min_duty']:.0%} + |PD| (min ramp {c['min_ramp']:g}), cap {limits.MOTOR_GROUND_BALANCE_MAX_DUTY:.0%}.")
    print(f"Stops on filtered tilt beyond +-{limits.BALANCE_STOP_TILT_DEG:g} deg, Ctrl+C, "
          f"or {c['seconds']:g} s. Duty cap {limits.MOTOR_GROUND_BALANCE_MAX_DUTY:.0%}.")
    if args.no_log:
        print('NO LOG: no CSV or sidecar will be written; this run is not an experiment record.')
    print('Floor, fall restraint attached, 2 m clear, power cutoff within reach, pigpiod active.')
    try:
        vbat = read_voltage()
    except ValueError as exc:
        print(f'CANCELLED: {exc}')
        return 1
    if input(f'Type {TOKEN} to run once: ') != TOKEN:
        print('CANCELLED: no devices opened')
        return 1
    record = dict(started_at=datetime.now().astimezone().isoformat(), preset=c['preset'], logged=not args.no_log)
    output = sidecar = None
    if not args.no_log:
        stamp = subprocess.check_output(['date', '+%Y-%m-%d-%H%M'], text=True).strip()
        directory = ROOT / 'logs/balance'
        directory.mkdir(parents=True, exist_ok=True)
        output = next_output(directory, stamp, c['kp'], c['kd'], c['min_duty'], c['tau_s'], c['ki'],
                             c['rate_hz'], c['offset'], c['gate'], c['kv'], c['kp_far'], c['kd_far'], c['min_ramp'])
        sidecar = Path(str(output) + '.json')
    try:
        from smbus2 import SMBus
        from src.sensing.mpu6050 import MPU6050
        record['code_base_commit'] = subprocess.check_output(
            ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
        record['code_working_tree_modified'] = bool(subprocess.check_output(
            ['git', 'status', '--porcelain', '--', 'hw', 'src', 'config', 'tools'],
            cwd=ROOT, text=True).strip())
        stream = open(os.devnull, 'w') if args.no_log else output.open('x', newline='')
        meta = None if args.no_log else sidecar.open('x')
        try:
            if meta is not None:
                json.dump(record, meta, indent=2)
                meta.flush()
            try:
                with SMBus(1) as bus:
                    run_balance(MPU6050(bus, smplrt_div=sensor_divider(c['rate_hz'])), stream, bias=bias, body=body,
                        kp=c['kp'], kd=c['kd'], ki=c['ki'], rate_hz=c['rate_hz'], target_offset_deg=c['offset'],
                        accel_gate_g=c['gate'], kv=c['kv'], v_tau_s=c['v_tau'], kp_far=c['kp_far'],
                        kp_knee_deg=c['knee'], kd_far=c['kd_far'], min_ramp=c['min_ramp'], target_deg=reference_deg, tau_s=c['tau_s'],
                        vbat=vbat, min_duty=c['min_duty'], max_seconds=c['seconds'],
                        driver_factory=lambda: MDD3AGPIO(wiring, student_present=True,
                                                         ground_balance=True, rate_hz=c['rate_hz']),
                        notify=lambda text: print(text, flush=True), metadata=record)
            except Exception as exc:
                record.update(status='void', reason=f'{type(exc).__name__}: {exc}')
            if meta is not None:
                meta.seek(0)
                json.dump(record, meta, indent=2, allow_nan=False)
                meta.write('\n')
                meta.truncate()
        finally:
            stream.close()
            if meta is not None:
                meta.close()
    except (ImportError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'VOID: {exc}', file=sys.stderr)
        return 1
    print(f"{record['status'].upper()}: {record['reason']}")
    where = 'log=none (--no-log)' if args.no_log else f'log={output.relative_to(ROOT)}'
    print(f"{where} ticks={record.get('control_ticks', 0)} nonzero={record.get('nonzero_commands', 0)} "
          f"run_s={record.get('run_seconds', 0):.2f} max_tilt_deg={record.get('max_abs_rel_deg', 0):.2f}")
    print('Report what you saw: did it stand, which way did it fall, did the wheels stop.')
    return 0 if record['status'] in ('stopped_tilt', 'stopped_time', 'stopped_by_student') else 1


if __name__ == '__main__':
    sys.exit(main())
