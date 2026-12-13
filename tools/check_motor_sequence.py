#!/usr/bin/env python3
"""Check a fixed three-direction sequence; physical verdict stays pending."""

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
    convert_sample, apply_gyro_bias, apply_body_pitch)
from src.sensing.mpu6050 import REGISTERS
from tools.check_motor_scout import unique
from tools.run_motor_scout import ROOT, validate_setup
from tools.run_motor_sequence import FIELDS


def validate_rows(rows, record):
    expected = dict(schema='motor-direction-sequence-v1', status='complete', reason='',
        sequence=['M1-', 'M2+', 'M2-'], rate_hz=30., sensor_rate_hz=100., seconds=22.9,
        power_sequence='cold_boot_connected', boot_observation_source='student_report',
        boot_observation_scope='before_sequence_only', rest_seconds=10, preparation_seconds=10,
        start_authorization_kind='student_fixed_three_steps_before_preparation',
        command_kind='daemon_ack_not_physical_measurement', motor_interface='pigpio_one_shot_wave',
        wave_window_s=.05, physical_verdict='pending_student_observation',
        vbat_source='manual_pre_sequence', failed_stage=None, stop_errors=[], i2c_err=0)
    if not isinstance(record, dict) or any(record.get(k) != v for k, v in expected.items()):
        raise ValueError('sequence state/settings mismatch')
    for key, value in dict(sequence_confirmed=True, cold_boot_no_motion_reported=True,
            preparation_completed=True, prepared_under_isolation=False,
            boot_gpio_waveform_measured=False, pre_program_output_limit_verified=False,
            control_ready=False).items():
        if record.get(key) is not value:
            raise ValueError('sequence confirmation contract mismatch: '+key)
    if finite_number(record['preparation_elapsed_s'], 'preparation time') < 10:
        raise ValueError('preparation interval incomplete')
    if len(rows) != 687 or any(type(record.get(k)) is not int or record[k] != 687
                              for k in ('samples', 'target_samples', 'control_ticks')):
        raise ValueError('full sequence count mismatch')
    bias, body, _ = validate_setup(record['gyro_bias'], record['body_pitch'], record['wiring'])
    if record['limits'] != dict(MOTOR_MAX_DUTY=.1, MOTOR_TEST_DUTY=.1,
            MOTOR_TEST_MAX_SECONDS=.3, MOTOR_TEST_START_TILT_DEG=5.,
            MOTOR_TEST_MAX_TILT_DEG=10., MAX_TILT_DEG=35.):
        raise ValueError('sequence limits mismatch')
    regs = {name:value for name, (_, value) in REGISTERS.items()}
    regs['WHO_AM_I'] = 0x68
    if any(record.get(k) != regs for k in ('registers_start', 'registers_end')):
        raise ValueError('sensor register mismatch')
    if finite_number(record['vbat'], 'pre-sequence voltage') <= 0:
        raise ValueError('invalid manual voltage')
    compared = 0

    def equal(actual, expected, label):
        nonlocal compared
        if not math.isclose(finite_number(float(actual), label), expected, rel_tol=0, abs_tol=1e-12):
            raise ValueError('numeric mismatch: '+label)
        compared += 1

    def sample_check(sample, *, saved=False):
        if saved and set(sample) != set((*RAW_FIELDS, *UNIT_FIELDS, *CORRECTED_FIELDS, 'theta_deg', 'gyro_dps')):
            raise ValueError('saved sample fields mismatch')
        raw = [sample[k] if saved else int(sample[k]) for k in RAW_FIELDS]
        if any(type(v) is not int or not -32768 <= v <= 32767 for v in raw):
            raise ValueError('invalid raw sample')
        calculated = apply_body_pitch(apply_gyro_bias(convert_sample(struct.pack('>7h', *raw)), bias), body)
        for field in (*UNIT_FIELDS, *CORRECTED_FIELDS, 'theta_deg', 'gyro_dps'):
            equal(sample[field], calculated[field], field)
        return calculated

    def stopped(snapshot, *, closed):
        for key, value in dict(armed=False, closed=closed, fault_latched=False,
                zero_command_confirmed=True, robot_forward_verified=False, control_ready=False).items():
            if snapshot.get(key) is not value:
                raise ValueError('stop flag mismatch: '+key)
        if (snapshot.get('stop_errors') != [] or snapshot.get('backend') != 'pigpio_one_shot_wave' or
                snapshot.get('config') != record['wiring'] or snapshot.get('wave_window_us') != 50000 or
                snapshot.get('stop_confirmation_kind') != 'daemon_command_ack_only' or
                tuple(snapshot.get('last_limited', ())) != (0, 0) or
                tuple(snapshot.get('last_quantized', ())) != (0, 0) or
                type(snapshot.get('daemon_version')) is not int or snapshot['daemon_version'] <= 0):
            raise ValueError('stop snapshot mismatch')

    stopped(record['driver_start'], closed=False)
    stopped(record['driver_end'], closed=True)
    probe = record['initial_probe']
    if (set(probe) != {'sample', 'read_convert_s', 'angle_gate', 'timing_gate'} or
            probe['angle_gate'] != 'PASS' or probe['timing_gate'] != 'PASS' or
            not 0 <= finite_number(probe['read_convert_s'], 'probe time') < .05 or
            abs(sample_check(probe['sample'], saved=True)['theta_deg']) > 5):
        raise ValueError('initial probe rejected')
    names = ['M1-', 'M2+', 'M2-']
    commands = [(-.1, 0), (0, .1), (0, -.1)]
    starts = [1., 11.3, 21.6]
    stages = record['stages']
    if not isinstance(stages, list) or len(stages) != 3:
        raise ValueError('three stage records required')
    for i, stage in enumerate(stages):
        if (stage.get('name') != names[i] or stage.get('status') != 'complete' or
                tuple(stage.get('command', ())) != commands[i] or
                type(stage.get('nonzero_commands')) is not int or stage['nonzero_commands'] <= 0 or
                not starts[i] <= finite_number(stage['start_t'], 'stage start') < starts[i]+.2 or
                not starts[i]+.2 <= finite_number(stage['stop_t'], 'stage stop') < starts[i]+.35 or
                not 0 <= finite_number(stage['start_read_s'], 'starting read time') < .05):
            raise ValueError('stage state/command/timing mismatch')
        if abs(sample_check(stage['start_sample'], saved=True)['theta_deg']) > 5:
            raise ValueError('stage starting angle exceeds limit')
        stopped(stage['driver_stop'], closed=False)
        if i and stage['start_t']-stages[i-1]['stop_t'] < 10:
            raise ValueError('ten-second stopped gap violated')
    times, sends, ends, first_rows, tail_rows = [], [[], [], []], [[], [], []], [None]*3, [None]*3
    for index, row in enumerate(rows):
        if (set(row) != set(FIELDS) or row['tick'] != str(index) or row['valid'] != '1' or
                row['error'] != '' or row['i2c_err'] != '0'):
            raise ValueError('invalid row/tick/sensor state')
        sample = sample_check(row)
        theta = sample['theta_deg']
        t, read, compute = (finite_number(float(row[k]), k) for k in ('t', 'read_s', 'compute_s'))
        if (abs(theta) > 10 or not 0 <= t < 22.9 or not 0 <= t-index/30 < .05 or
                read < 0 or compute < 0 or read+compute >= .05 or t+compute >= 22.9 or
                (times and not 0 < t-times[-1] < .05)):
            raise ValueError('row angle/host timing violation')
        if index < 30:
            stage_index, phase = 0, 'baseline'
        elif index < 39:
            stage_index, phase = 0, 'window'
        elif index < 309:
            stage_index, phase = 1, 'gap'
        elif index < 339:
            stage_index, phase = 1, 'baseline'
        elif index < 348:
            stage_index, phase = 1, 'window'
        elif index < 618:
            stage_index, phase = 2, 'gap'
        elif index < 648:
            stage_index, phase = 2, 'baseline'
        elif index < 657:
            stage_index, phase = 2, 'window'
        else:
            stage_index, phase = 2, 'post'
        if row['stage'] != names[stage_index] or (phase != 'window' and row['phase'] != phase):
            raise ValueError('stage order/phase mismatch')
        if phase == 'baseline' and abs(theta) > 5:
            raise ValueError('baseline starting angle outside limit')
        equal(row['vbat'], record['vbat'], 'voltage')
        if row['wheel_l'] != '' or row['wheel_r'] != '':
            raise ValueError('wheel speed was not measured')
        active = phase == 'window' and row['phase'] == 'drive'
        if active:
            if tail_rows[stage_index] is not None or not starts[stage_index] <= t < starts[stage_index]+.2:
                raise ValueError('drive outside allowed window or resumed after stop')
            equal(row['u_l'], commands[stage_index][0], 'M1 duty')
            equal(row['u_r'], commands[stage_index][1], 'M2 duty')
            send, bound = (finite_number(float(row[k]), k) for k in ('command_t', 'wave_end_bound_s'))
            if not t <= send < t+.05 or bound > starts[stage_index]+.3:
                raise ValueError('waveform duration gate violated')
            equal(bound, send+.05, 'finite wave bound')
            sends[stage_index].append(send)
            ends[stage_index].append(bound)
            if first_rows[stage_index] is None:
                first_rows[stage_index] = row
        else:
            if phase == 'window':
                if row['phase'] != 'tail' or t < starts[stage_index]+.2 or not sends[stage_index]:
                    raise ValueError('missing drive path or premature tail')
                if tail_rows[stage_index] is None:
                    tail_rows[stage_index] = row
            equal(row['u_l'], 0, 'stopped M1')
            equal(row['u_r'], 0, 'stopped M2')
            if row['command_t'] != '' or row['wave_end_bound_s'] != '':
                raise ValueError('stopped row has a waveform')
        times.append(t)
    for i, stage in enumerate(stages):
        if not sends[i] or len(sends[i]) != stage['nonzero_commands'] or tail_rows[i] is None:
            raise ValueError('stage nonzero path/stop not verified')
        if max(ends[i])-min(sends[i]) > .3:
            raise ValueError('stage command span exceeds limit')
        first, tail = first_rows[i], tail_rows[i]
        equal(stage['start_t'], float(first['t']), 'stage first sample time')
        equal(stage['start_read_s'], float(first['read_s']), 'stage first read time')
        if not float(tail['t'])-1e-12 <= stage['stop_t'] <= float(tail['t'])+float(tail['compute_s'])+1e-12:
            raise ValueError('stop time not within first stopped row')
        for key in RAW_FIELDS:
            if stage['start_sample'][key] != int(first[key]):
                raise ValueError('starting raw sample mismatch')
    if type(record['nonzero_commands']) is not int or record['nonzero_commands'] != sum(map(len, sends)):
        raise ValueError('sequence command count mismatch')
    gaps = [b-a for a,b in zip(times,times[1:])]
    equal(record['mean_dt_s'], statistics.fmean(gaps), 'mean dt')
    equal(record['max_dt_s'], max(gaps), 'max dt')
    return dict(samples=len(rows), recomputed_fields=compared,
        commands=[len(a) for a in sends], max_dt_s=max(gaps),
        stopped_gaps_s=[stages[i]['start_t']-stages[i-1]['stop_t'] for i in (1,2)],
        command_span_bound_s=[max(ends[i])-min(sends[i]) for i in range(3)],
        physical_verdict='pending_student_observation')


def check_capture(path):
    path = Path(path)
    checked = subprocess.run([sys.executable, '-B', str(ROOT/'tools/check_log.py'),
        str(path), '--rate', '30'], cwd=ROOT, text=True, capture_output=True)
    if checked.returncode:
        raise ValueError('log integrity failed: '+checked.stdout.strip())
    with path.open() as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(FIELDS):
            raise ValueError('unexpected/duplicate CSV header')
        rows = list(reader)
    with Path(str(path)+'.json').open() as stream:
        record = json.load(stream, object_pairs_hook=unique)
    return validate_rows(rows, record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('log', type=Path)
    args = parser.parse_args()
    try:
        result = check_capture(args.log)
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        print(f'VOID: {exc}')
        return 1
    print(f"SOFTWARE_PASS: n={result['samples']} fields={result['recomputed_fields']} "
          f"commands={result['commands']} stopped_gaps_s={result['stopped_gaps_s']} "
          'PHYSICAL_MOTION_AND_STOP_PENDING_STUDENT')
    return 0


if __name__ == '__main__':
    sys.exit(main())
