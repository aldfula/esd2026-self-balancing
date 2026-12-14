#!/usr/bin/env python3
"""Student-operated M1-, M2+, M2- sequence with ten-second stopped gaps.

Import/help are inert. One explicit authorization covers this fixed sequence.
Software stop acknowledgements never establish physical motion or stop.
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

from hw.mdd3a_gpio import MDD3AGPIO, command_deadline_s, load_gpio_config
from src.sensing.complementary import finite_number
from src.sensing.imu_calib import (apply_body_pitch, apply_gyro_bias,
    load_body_pitch, load_gyro_bias)
from src.sensing.mpu6050 import MPU6050, SAMPLE_RATE_HZ
from tools.collect_imu import CSVWriter
from tools.run_motor_scout import ROOT, FIELDS as SCOUT_FIELDS, PREPARATION_SECONDS, validate_setup

FIELDS = SCOUT_FIELDS + ('stage',)
STEPS = (('M1-', -1, 0), ('M2+', 0, 1), ('M2-', 0, -1))
REST_SECONDS = 10


def schedule(caps):
    baseline = round(SAMPLE_RATE_HZ)
    drive = round(caps['MOTOR_TEST_MAX_SECONDS']*SAMPLE_RATE_HZ)
    gap = round(REST_SECONDS*SAMPLE_RATE_HZ)
    starts = tuple(baseline+i*(drive+gap) for i in range(len(STEPS)))
    return baseline, drive, gap, starts, starts[-1]+drive+baseline


def slot(tick, baseline, drive, gap, starts):
    if tick < starts[0]:
        return 0, 'baseline'
    for index, start in enumerate(starts):
        if start <= tick < start+drive:
            return index, 'drive'
        if index < len(starts)-1 and start+drive <= tick < starts[index+1]:
            return index+1, 'baseline' if tick >= starts[index+1]-baseline else 'gap'
    return len(starts)-1, 'post'


def require_stop(snapshot, *, closed):
    if (snapshot.get('armed') is not False or snapshot.get('closed') is not closed or
            snapshot.get('fault_latched') is not False or snapshot.get('stop_errors') != [] or
            snapshot.get('zero_command_confirmed') is not True or
            tuple(snapshot.get('last_limited', ())) != (0, 0) or
            tuple(snapshot.get('last_quantized', ())) != (0, 0) or
            snapshot.get('stop_confirmation_kind') != 'daemon_command_ack_only'):
        raise ValueError('stop acknowledgement contract failed')


def run_sequence(sensor, stream, *, bias, body, config, vbat, driver_factory,
                 sequence_confirmed=False, cold_boot_no_motion_reported=False,
                 clock=time.monotonic, sleep=time.sleep, notify=print, metadata=None):
    """All device dependencies must be fake in PC callers/tests."""
    bias, body, caps = validate_setup(bias, body, config)
    expected_caps = dict(MOTOR_MAX_DUTY=.1, MOTOR_TEST_DUTY=.1,
        MOTOR_TEST_MAX_SECONDS=.3, MOTOR_TEST_START_TILT_DEG=5.,
        MOTOR_TEST_MAX_TILT_DEG=10., MAX_TILT_DEG=35.)
    if caps != expected_caps:
        raise ValueError('require the approved sequence limit snapshot')
    if sequence_confirmed is not True or cold_boot_no_motion_reported is not True:
        raise ValueError('explicit fixed-sequence authorization and boot observation required')
    if finite_number(vbat, 'pre-sequence voltage') <= 0:
        raise ValueError('positive manual pre-sequence voltage required')
    baseline, drive, gap, starts, target = schedule(caps)
    record = metadata if metadata is not None else {}
    record.update(schema='motor-direction-sequence-v1', status='running', reason='',
        sequence=[step[0] for step in STEPS], sequence_confirmed=True,
        start_authorization_kind='student_fixed_three_steps_before_preparation',
        power_sequence='cold_boot_connected', cold_boot_no_motion_reported=True,
        boot_observation_source='student_report', boot_observation_scope='before_sequence_only',
        prepared_under_isolation=False, boot_gpio_waveform_measured=False,
        pre_program_output_limit_verified=False, preparation_seconds=PREPARATION_SECONDS,
        preparation_completed=False, preparation_elapsed_s=None, rest_seconds=REST_SECONDS,
        rate_hz=SAMPLE_RATE_HZ, sensor_rate_hz=100., seconds=target/SAMPLE_RATE_HZ,
        target_samples=target, samples=0, control_ticks=0, i2c_err=0,
        limits=caps, wiring=deepcopy(config), gyro_bias=deepcopy(bias), body_pitch=deepcopy(body),
        vbat=vbat, vbat_source='manual_pre_sequence', nonzero_commands=0,
        motor_interface='pigpio_one_shot_wave', command_kind='daemon_ack_not_physical_measurement',
        wave_window_s=command_deadline_s(), physical_verdict='pending_student_observation',
        control_ready=False, stop_errors=[], failed_stage=None,
        stages=[dict(name=name, status='pending', nonzero_commands=0,
                     command=[a*caps['MOTOR_TEST_DUTY'], b*caps['MOTOR_TEST_DUTY']])
                for name, a, b in STEPS])
    writer = CSVWriter(stream, diagnostics=True, fields=FIELDS)
    driver = None
    times, previous = [], None
    current = 0

    def read():
        try:
            return apply_body_pitch(apply_gyro_bias(sensor.read(), bias), body)
        except OSError:
            record['i2c_err'] += 1
            raise

    def finish_stage(index, epoch):
        item = record['stages'][index]
        if item['status'] == 'complete':
            return
        state = driver.disarm()
        item.update(stop_t=clock()-epoch, driver_stop=state)
        require_stop(state, closed=False)
        if item['nonzero_commands'] == 0:
            raise ValueError('stage nonzero path did not execute')
        item['status'] = 'complete'

    try:
        driver = driver_factory()  # Request Low before configuring an already-powered sensor.
        record['driver_start'] = driver.snapshot()
        require_stop(record['driver_start'], closed=False)
        record['registers_start'] = sensor.configure(sleep=sleep)
        prepare_start = clock()
        try:
            for remaining in range(PREPARATION_SECONDS, 0, -1):
                notify(f'READY_IN: {remaining}')
                sleep(1.)
        finally:
            record['preparation_elapsed_s'] = finite_number(clock()-prepare_start, 'preparation time')
        if record['preparation_elapsed_s'] < PREPARATION_SECONDS:
            raise ValueError('preparation interval was not completed')
        record['preparation_completed'] = True
        before = clock()
        sample = read()
        elapsed = clock()-before
        angle_ok = abs(sample['theta_deg']) <= caps['MOTOR_TEST_START_TILT_DEG']
        time_ok = 0 <= elapsed < command_deadline_s()
        record['initial_probe'] = dict(sample=deepcopy(sample), read_convert_s=elapsed,
            angle_gate='PASS' if angle_ok else 'FAIL', timing_gate='PASS' if time_ok else 'FAIL')
        if not angle_ok or not time_ok:
            raise ValueError(f"initial gate rejected: theta_deg={sample['theta_deg']:.6f}, "
                             f'read_convert_ms={1000*elapsed:.6f}')
        epoch = clock()+1/SAMPLE_RATE_HZ  # Do not consume DATA_RDY again immediately.
        for tick in range(target):
            delay = epoch+tick/SAMPLE_RATE_HZ-clock()
            if delay > 0:
                sleep(delay)
            current, phase = slot(tick, baseline, drive, gap, starts)
            item = record['stages'][current]
            if tick == starts[current]:
                notify(f"STEP: {item['name']} electrical command {item['command']}")
            if current > 0 and starts[current-1]+drive <= tick < starts[current]:
                offset = tick-(starts[current-1]+drive)
                if offset % round(SAMPLE_RATE_HZ) == 0:
                    notify(f"NEXT: {item['name']} IN: {REST_SECONDS-offset//round(SAMPLE_RATE_HZ)}")
            before = clock()
            row = dict(tick=tick, stage=item['name'], phase=phase, vbat=vbat,
                i2c_err=record['i2c_err'], valid=1, error='', u_l=0., u_r=0.,
                command_t='', wave_end_bound_s='')
            try:
                sample = read()
                acquired = clock()
                t = acquired-epoch
                row.update(sample, t=t, read_s=acquired-before)
                if (not 0 <= row['read_s'] < command_deadline_s() or
                        not 0 <= t < record['seconds'] or
                        (previous is None and t >= command_deadline_s()) or
                        (previous is not None and not 0 < acquired-previous < command_deadline_s())):
                    raise ValueError('sensor/host timing violation')
                theta = finite_number(sample['theta_deg'], 'relative pitch')
                if abs(theta) > caps['MOTOR_TEST_MAX_TILT_DEG']:
                    raise ValueError('sequence tilt cutoff exceeded')
                if phase == 'baseline':
                    item['status'] = 'running'
                    if abs(theta) > caps['MOTOR_TEST_START_TILT_DEG']:
                        raise ValueError('baseline starting angle outside limit')
                if phase == 'drive':
                    end = starts[current]/SAMPLE_RATE_HZ+caps['MOTOR_TEST_MAX_SECONDS']
                    if t < end-2*command_deadline_s():
                        if not driver.armed:
                            if abs(theta) > caps['MOTOR_TEST_START_TILT_DEG']:
                                raise ValueError('starting angle outside limit')
                            if current:
                                prev = record['stages'][current-1]
                                require_stop(prev['driver_stop'], closed=False)
                                if prev['status'] != 'complete' or clock()-epoch-prev['stop_t'] < REST_SECONDS:
                                    raise ValueError('previous stop or ten-second rest not confirmed')
                            item.update(start_t=t, start_sample=deepcopy(sample), start_read_s=row['read_s'])
                            driver.arm(student_present=True)
                        state = driver.update(*item['command'], theta,
                            sample_time_s=acquired, sensor_ok=True)
                        sent = clock()
                        if (tuple(state['last_limited']) != tuple(item['command']) or
                                tuple(state['last_quantized']) != tuple(item['command']) or
                                sent+command_deadline_s() > epoch+end):
                            raise ValueError('command or waveform duration gate rejected stage')
                        row.update(u_l=state['last_quantized'][0], u_r=state['last_quantized'][1],
                            command_t=sent-epoch, wave_end_bound_s=sent-epoch+command_deadline_s())
                        item['nonzero_commands'] += 1
                        record['nonzero_commands'] += 1
                    else:
                        row['phase'] = 'tail'
                        finish_stage(current, epoch)
                elif phase in ('gap', 'post') or (phase == 'baseline' and current > 0):
                    finish_stage(current if phase == 'post' else current-1, epoch)
                finished = clock()
                row['compute_s'] = finished-acquired
                if not 0 <= row['compute_s'] or finished-before >= command_deadline_s() or finished-epoch >= record['seconds']:
                    raise ValueError('processing deadline violation')
                times.append(t)
                previous = acquired
                record['control_ticks'] += 1
            except Exception as exc:
                try:
                    driver.disarm()
                except Exception as stop_exc:
                    record['stop_errors'].append(str(stop_exc))
                row.setdefault('t', clock()-epoch)
                row.update(valid=0, i2c_err=record['i2c_err'], error=f'{type(exc).__name__}: {exc}')
            writer.put(row)
            if row['valid'] != 1:
                raise ValueError(row['error'])
        if any(stage['status'] != 'complete' for stage in record['stages']):
            raise ValueError('fixed sequence did not complete all stages')
        record['registers_end'] = sensor.verify_settings()
        record['status'] = 'complete'
    except KeyboardInterrupt:
        record.update(status='void', reason='interrupted by student')
    except Exception as exc:
        record.update(status='void', reason=f'{type(exc).__name__}: {exc}')
    finally:
        if driver is not None:
            try:
                driver.close()
            except Exception as exc:
                record['stop_errors'].append(str(exc))
                record.update(status='void', reason='stop command not confirmed')
            record['driver_end'] = driver.snapshot()
            if record['status'] == 'complete':
                try:
                    require_stop(record['driver_end'], closed=True)
                except ValueError as exc:
                    record.update(status='void', reason=str(exc))
            elif (record['driver_end'].get('zero_command_confirmed') is not True or
                    record['driver_end'].get('closed') is not True):
                record['stop_errors'].append('final stop acknowledgement incomplete')
        try:
            writer.close()
        except Exception as exc:
            record.update(status='void', reason=f'CSV writer: {exc}')
        if record['status'] != 'complete':
            record['failed_stage'] = STEPS[current][0]
            for index, item in enumerate(record['stages']):
                if item['status'] != 'complete':
                    item['status'] = 'failed' if index == current else 'cancelled'
        gaps = [b-a for a, b in zip(times, times[1:])]
        record.update(samples=writer.rows, writer_diagnostics=writer.report(),
            mean_dt_s=statistics.fmean(gaps) if gaps else None, max_dt_s=max(gaps) if gaps else None)
    return record


def confirm_sequence(input_fn=input, print_fn=print):
    print_fn('All wiring completed with ALL power off; no motion from boot until this program. '
             'Wheels clear, body fixed, battery protection and reachable power cutoff required. '
             'External fuse absent; battery overcurrent cutoff rating unverified. '
             'Require exclusive daemon use and no other motor program. Cut power on unexpected motion.')
    print_fn('Authorize this fixed sequence: M1- then M2+ then M2-, each 10% and <=0.3s. '
             'Initial preparation 10s, stopped gaps 10s, no further typing. '
             'Observe wheel/direction/stop for each stage. Keep powered wiring unchanged. '
             'Boot observation is student-reported; pre-program GPIO is not measured or guaranteed.')
    return input_fn('Confirm setup, boot observation and all three steps; type START_MOTOR_SEQUENCE: ') == 'START_MOTOR_SEQUENCE'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--vbat', type=float, required=True)
    parser.add_argument('--student-present', action='store_true')
    parser.add_argument('--cold-boot-connected', action='store_true')
    args = parser.parse_args()
    try:
        if not args.student_present or not args.cold_boot_connected:
            raise ValueError('explicit supervised cold-boot flags required')
        if args.output.suffix != '.csv' or finite_number(args.vbat, 'vbat') <= 0:
            raise ValueError('require .csv output and positive pre-sequence voltage')
        sidecar = Path(str(args.output)+'.json')
        if any(p.exists() or p.is_symlink() for p in (args.output, sidecar)):
            raise ValueError('output pair already exists; never overwrite')
        bias = load_gyro_bias(ROOT/'config/imu_gyro_bias.json')
        body = load_body_pitch(ROOT/'config/imu_body_pitch_preview.json')
        config = load_gpio_config(ROOT/'config/mdd3a_gpio.json')
        validate_setup(bias, body, config)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    if not confirm_sequence():
        print('CANCELLED: no devices opened')
        return 1
    record = dict(started_at=datetime.now().astimezone().isoformat())
    try:
        from smbus2 import SMBus
        record['code_base_commit'] = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
        record['code_working_tree_modified'] = bool(subprocess.check_output([
            'git', 'status', '--porcelain', '--', 'hw', 'src/sensing', 'config', 'tools'],
            cwd=ROOT, text=True).strip())
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open('x', newline='') as stream, sidecar.open('x') as meta:
            json.dump(record, meta, indent=2); meta.flush()
            try:
                with SMBus(1) as bus:
                    run_sequence(MPU6050(bus), stream, bias=bias, body=body, config=config,
                        vbat=args.vbat, driver_factory=lambda: MDD3AGPIO(config, student_present=True),
                        sequence_confirmed=True, cold_boot_no_motion_reported=True, metadata=record,
                        notify=lambda text: print(text, flush=True))
            except Exception as exc:
                record.update(status='void', reason=f'{type(exc).__name__}: {exc}')
            meta.seek(0); json.dump(record, meta, indent=2, allow_nan=False)
            meta.write('\n'); meta.truncate()
    except (ImportError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'VOID: {exc}', file=sys.stderr)
        return 1
    print(f"{record['status'].upper()}: {args.output} samples={record.get('samples', 0)} "
          'PHYSICAL_MOTION_AND_STOP_PENDING_STUDENT')
    if 'initial_probe' in record:
        probe = record['initial_probe']
        print(f"INITIAL_THETA_DEG: {probe['sample']['theta_deg']:.6f} ANGLE_GATE: {probe['angle_gate']} "
              f"READ_CONVERT_MS: {1000*probe['read_convert_s']:.6f} TIMING_GATE: {probe['timing_gate']}")
    for stage in record.get('stages', []):
        print(f"STAGE: {stage['name']} status={stage['status']} commands={stage['nonzero_commands']}")
    print('Keep wiring unchanged. Cut power on unexpected motion/stop failure. '
          'Preserve logs; do not repeat/increase automatically. Report all three physical observations.')
    return 0 if record['status'] == 'complete' else 1


if __name__ == '__main__':
    sys.exit(main())
