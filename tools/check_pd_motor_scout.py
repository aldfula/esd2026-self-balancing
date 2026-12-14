#!/usr/bin/env python3
"""Validate a motor response scout; physical response remains student-observed."""

import argparse
import csv
from decimal import Decimal, ROUND_FLOOR
import json
import math
from pathlib import Path
import statistics
import struct
import subprocess
import sys

from hw.limits import (MOTOR_GROUND_BALANCE_MAX_SECONDS, MOTOR_GROUND_RELEASE_TILT_DEG,
    MOTOR_GROUND_RELEASE_WAIT_S)
from src.control.pd import pd_terms
from src.control.pd_motor_scout import (BASELINE_SCHEMA, GROUND_BALANCE_SCHEMA, GROUND_OFFSET_SCHEMA,
    GROUND_SCHEMAS, GroundBalanceWindow)
from src.sensing.complementary import ComplementaryPitch, finite_number
from src.sensing.imu_calib import (RAW_FIELDS,UNIT_FIELDS,CORRECTED_FIELDS,
    convert_sample,apply_gyro_bias,apply_body_pitch)
from src.sensing.mpu6050 import REGISTERS
from tools.check_motor_scout import unique
from tools.run_motor_scout import ROOT
from tools.run_motor_sequence import require_stop
from tools.run_pd_motor_scout import (
    FIELDS, FIXED_FORWARD_AUTHORIZATION, FIXED_FORWARD_MODE, GROUND_AUTHORIZATION, GROUND_MODE,
    GROUND_BALANCE_AUTHORIZATION, GROUND_BALANCE_LOG_SCHEMA, GROUND_BALANCE_MODE,
    GROUND_RELEASE_SCHEMA, GROUND_RELEASE_V2_SCHEMA, PD_AUTHORIZATION, PD_MODE,
    validate_pd_setup, validate_previous_run_name,
)


def validate_rows(rows,record):
    expected=dict(status='complete',reason='',
        boot_observation_source='student_report',preparation_seconds=10,
        rate_hz=30.,sensor_rate_hz=100.,
        baseline_s=1.,post_s=1.,vbat_source='manual_pre_run',i2c_err=0,stop_errors=[],
        motor_interface='pigpio_one_shot_wave',command_kind='daemon_ack_not_physical_measurement',
        wave_window_s=.05,physical_verdict='pending_student_observation')
    if not isinstance(record,dict) or any(record.get(k)!=v for k,v in expected.items()):
        raise ValueError('PD scout state/settings mismatch')
    authorizations = {PD_MODE: PD_AUTHORIZATION, FIXED_FORWARD_MODE: FIXED_FORWARD_AUTHORIZATION,
                      GROUND_MODE: GROUND_AUTHORIZATION, GROUND_BALANCE_MODE: GROUND_BALANCE_AUTHORIZATION}
    mode = record.get('mode')
    if not isinstance(mode, str) or mode not in authorizations:
        raise ValueError('unknown scout command mode')
    fixed_forward = mode == FIXED_FORWARD_MODE
    ground_balance = mode == GROUND_BALANCE_MODE
    ground_pd = mode in (GROUND_MODE,GROUND_BALANCE_MODE)
    schema = record.get('schema')
    if ground_balance != (schema == GROUND_BALANCE_LOG_SCHEMA):
        raise ValueError('ground balance mode/log schema mismatch')
    release_start = ground_pd and schema in (GROUND_RELEASE_V2_SCHEMA,GROUND_RELEASE_SCHEMA,GROUND_BALANCE_LOG_SCHEMA)
    if schema != 'pd-motor-scout-v1' and not release_start:
        raise ValueError('unknown scout schema for command mode')
    release_fields = {'release_threshold_deg','release_wait_s','release_ready_t','release_trigger_t'}
    balance_fields = {'initial_recovery_t','disturbance_ready_t'}
    if (ground_balance and not balance_fields.issubset(record) or
            not ground_balance and balance_fields.intersection(record)):
        raise ValueError('ground balance timing fields mismatch')
    drive_budget = MOTOR_GROUND_BALANCE_MAX_SECONDS if ground_balance else .3
    duration, drive_start, drive_end, wave_end = 2.+drive_budget, 1., 1.2, 1.3
    if release_start:
        if (record.get('release_threshold_deg') != MOTOR_GROUND_RELEASE_TILT_DEG or
                record.get('release_wait_s') != MOTOR_GROUND_RELEASE_WAIT_S):
            raise ValueError('ground release settings mismatch')
        ready = finite_number(record['release_ready_t'],'ground ready time')
        drive_start = finite_number(record['release_trigger_t'],'ground trigger time')
        if not 1. <= ready < drive_start < 1. + MOTOR_GROUND_RELEASE_WAIT_S:
            raise ValueError('ground ready/trigger timing mismatch')
        duration += MOTOR_GROUND_RELEASE_WAIT_S
        wave_end = drive_start + drive_budget
        drive_end = wave_end - .1
    elif release_fields.intersection(record):
        raise ValueError('release fields require the ground release schema')
    if record.get('seconds') != duration:
        raise ValueError('scout duration mismatch')
    if record.get('start_authorization_kind') != authorizations[mode]:
        raise ValueError('scout command mode authorization mismatch')
    sequence = record.get('power_sequence')
    if ground_pd and sequence != 'cold_boot_connected':
        raise ValueError('ground PD requires a new cold-boot observation')
    if sequence == 'cold_boot_connected':
        if (record.get('cold_boot_no_motion_reported') is not True or
                record.get('boot_observation_scope') != 'before_program_only' or
                'previous_pd_run' in record or 'same_boot_stopped_reported' in record):
            raise ValueError('cold-boot confirmation mismatch')
    elif sequence == 'same_boot_continuation':
        if (record.get('cold_boot_no_motion_reported') is not False or
                record.get('boot_observation_scope') != 'same_boot_stop_and_setup_reported' or
                record.get('same_boot_stopped_reported') is not True):
            raise ValueError('same-boot confirmation mismatch')
        validate_previous_run_name(record.get('previous_pd_run'))
    else:
        raise ValueError('unknown PD power sequence')
    for key,value in dict(pd_confirmed=True,control_ready=False,
            balance_validated=False,boot_gpio_waveform_measured=False,pre_program_output_limit_verified=False,
            prepared_under_isolation=False,preparation_completed=True,fault_latched=False).items():
        if record.get(key) is not value:raise ValueError('PD scout flag mismatch: '+key)
    if finite_number(record['preparation_elapsed_s'],'preparation time')<10:
        raise ValueError('preparation interval incomplete')
    samples = round(duration * 30.)
    if len(rows)!=samples or any(type(record.get(k)) is not int or record[k]!=samples
                           for k in ('target_samples','samples','control_ticks','pd_ticks')):
        raise ValueError('full PD scout path/count mismatch')
    bias,body,caps,config=validate_pd_setup(record['gyro_bias'],record['body_pitch'],
                                         record['wiring'],record['controller_config'])
    if fixed_forward and config['schema'] != BASELINE_SCHEMA:
        raise ValueError('invalid fixed forward reference configuration')
    if ground_pd != (config['schema'] in GROUND_SCHEMAS):
        raise ValueError('ground PD command mode/configuration mismatch')
    if ground_balance != (config['schema'] == GROUND_BALANCE_SCHEMA):
        raise ValueError('ground balance command mode/configuration mismatch')
    if config['schema'] == GROUND_OFFSET_SCHEMA and not release_start:
        raise ValueError('ground offset requires the release log schema')
    gains=config['pd']
    target=gains['target_deg']
    if record['limits']!=caps:raise ValueError('recorded limit snapshot mismatch')
    if finite_number(record['vbat'],'voltage')<=0:raise ValueError('invalid voltage')
    regs={k:v for k,(_,v) in REGISTERS.items()};regs['WHO_AM_I']=0x68
    if any(record.get(k)!=regs for k in ('registers_start','registers_end')):
        raise ValueError('sensor register mismatch')

    def stopped(state,closed):
        require_stop(state,closed=closed)
        if (state.get('config')!=record['wiring'] or state.get('backend')!='pigpio_one_shot_wave' or
                state.get('wave_window_us')!=50000 or state.get('robot_forward_verified') is not False or
                state.get('control_ready') is not False):
            raise ValueError('driver scope/config mismatch')
        expected_cap = caps['MOTOR_MAX_DUTY'] if ground_balance else None
        if state.get('ground_balance_duty_cap') != expected_cap:
            raise ValueError('driver duty profile mismatch')

    stopped(record['driver_start'],False)
    stopped(record['driver_stop'],False)
    stopped(record['driver_end'],True)
    compared=0
    def equal(actual,wanted,label):
        nonlocal compared
        if not math.isclose(finite_number(float(actual),label),wanted,rel_tol=0,abs_tol=1e-12):
            raise ValueError('recomputed mismatch: '+label)
        compared+=1

    def sample_check(row,saved=False):
        if saved and set(row)!=set((*RAW_FIELDS,*UNIT_FIELDS,*CORRECTED_FIELDS,'theta_deg','gyro_dps')):
            raise ValueError('saved probe fields mismatch')
        raw=[row[k] if saved else int(row[k]) for k in RAW_FIELDS]
        if any(type(v) is not int or not -32768<=v<=32767 for v in raw):
            raise ValueError('invalid raw sample')
        sample=apply_body_pitch(apply_gyro_bias(convert_sample(struct.pack('>7h',*raw)),bias),body)
        for k in (*UNIT_FIELDS,*CORRECTED_FIELDS,'theta_deg','gyro_dps'):equal(row[k],sample[k],k)
        return sample

    probe=record['initial_probe']
    if (set(probe)!={'sample','read_convert_s','angle_gate','timing_gate'} or
            probe['angle_gate']!='PASS' or probe['timing_gate']!='PASS' or
            not 0<=finite_number(probe['read_convert_s'],'probe time')<.05 or
            abs(sample_check(probe['sample'],True)['theta_deg']-target)>5):
        raise ValueError('initial probe rejected')
    fusion=ComplementaryPitch(config['tau_s'],30.)
    times,sends,ends=[],[],[]
    previous=None
    previous_command=(0.,0.)
    changes=updates=nonzero=0
    seen_ready=seen_drive=seen_post=False
    first_post=None
    balance_window=GroundBalanceWindow(drive_start) if ground_balance else None
    duty_cap=caps['MOTOR_MAX_DUTY']
    for index,row in enumerate(rows):
        if (set(row)!=set(FIELDS) or row['tick']!=str(index) or row['valid']!='1' or
                row['error']!='' or row['i2c_err']!='0'):
            raise ValueError('invalid row/tick/sensor state')
        sample=sample_check(row)
        t,read,compute=(finite_number(float(row[k]),k) for k in ('t','read_s','compute_s'))
        if (not 0<=t<duration or not 0<=t-index/30<.05 or read<0 or compute<0 or
                read+compute>=.05 or t+compute>=duration or
                (previous is not None and not 0<t-previous<.05)):
            raise ValueError('host timing violation')
        dt=None if previous is None else t-previous
        filtered=fusion.update(sample['theta_deg'],sample['gyro_dps'],dt)
        raw_tilt=abs(sample['theta_deg']-target)
        max_tilt=max(abs(filtered-target),raw_tilt)
        if max_tilt>10:
            raise ValueError('raw/filtered tilt cutoff exceeded')
        terms=pd_terms(filtered,sample['gyro_dps'],kp=gains['kp_duty_per_deg'],
                       kd=gains['kd_duty_per_dps'],target_deg=target)
        limited=max(-duty_cap,min(duty_cap,terms['u_request']))
        for key,value in dict(theta_filtered_deg=filtered,dt_s=0. if dt is None else dt,
                **terms,u_limited=limited).items():equal(row[key],value,key)
        if index==0:
            if row['alpha']!='':raise ValueError('initial alpha must be empty')
        else:equal(row['alpha'],fusion.alpha,'alpha')
        if row['saturated']!=str(int(limited!=terms['u_request'])):
            raise ValueError('saturation flag mismatch')
        equal(row['vbat'],record['vbat'],'voltage')
        if row['wheel_l']!='' or row['wheel_r']!='':raise ValueError('wheel speed was not measured')
        phase=row['phase']
        if phase=='drive':
            if seen_post or not drive_start<=t<drive_end or (not seen_drive and max_tilt>5):
                raise ValueError('drive window/starting angle violation')
            if release_start and not seen_drive:
                if not seen_ready or raw_tilt < MOTOR_GROUND_RELEASE_TILT_DEG:
                    raise ValueError('ground drive began without an upright ready row and release crossing')
                equal(t,drive_start,'ground trigger time')
            if balance_window is not None:
                balance_window.observe(t,max_tilt)
            seen_drive=True
            if fixed_forward:
                quantized=caps['MOTOR_TEST_DUTY']
            else:
                width=int((abs(Decimal(str(limited)))*1000).to_integral_value(rounding=ROUND_FLOOR))
                quantized=(-1 if limited<0 else 1)*width/1000
            equal(row['u_l'],quantized,'quantized M1')
            equal(row['u_r'],quantized,'quantized M2')
            send,bound=(finite_number(float(row[k]),k) for k in ('command_t','wave_end_bound_s'))
            if not t<=send<t+.05 or bound>wave_end:raise ValueError('waveform duration violation')
            equal(bound,send+.05,'finite wave bound')
            updates+=1
            if quantized:
                nonzero+=1;sends.append(send);ends.append(bound)
        else:
            equal(row['u_l'],0,'stopped M1');equal(row['u_r'],0,'stopped M2')
            if row['command_t']!='' or row['wave_end_bound_s']!='':raise ValueError('stopped row has command')
            if phase=='baseline':
                if seen_drive or seen_post or not t<1. or max_tilt>5:
                    raise ValueError('baseline gate violation')
                if release_start and max_tilt >= MOTOR_GROUND_RELEASE_TILT_DEG:
                    raise ValueError('body left upright before ground release ready')
            elif phase=='await_release':
                wait_tilt = raw_tilt if seen_ready and schema != GROUND_RELEASE_V2_SCHEMA else max_tilt
                if (not release_start or seen_drive or seen_post or not 1.<=t<drive_start or max_tilt>5 or
                        wait_tilt >= MOTOR_GROUND_RELEASE_TILT_DEG):
                    raise ValueError('invalid ground release wait row')
                if not seen_ready:
                    equal(t,ready,'ground ready time')
                    seen_ready=True
            elif phase=='post':
                if not seen_drive or t<drive_end:raise ValueError('premature post phase')
                seen_post=True
                if first_post is None:first_post=row
            else:raise ValueError('unknown phase')
        command=(float(row['u_l']),float(row['u_r']))
        if command!=previous_command:changes+=1
        previous_command=command
        previous=t;times.append(t)
    if not seen_post or not nonzero or not changes:raise ValueError('nonzero PD path did not execute')
    if balance_window is not None:
        equal(record['initial_recovery_t'],balance_window.recovery_t,'initial recovery time')
        cue=balance_window.disturbance_ready_t
        if cue is None:
            if record['disturbance_ready_t'] is not None:
                raise ValueError('unexpected disturbance cue')
        else:
            equal(record['disturbance_ready_t'],cue,'disturbance cue time')
    for key,value in dict(drive_updates=updates,nonzero_commands=nonzero,applied_command_changes=changes).items():
        if type(record.get(key)) is not int or record[key]!=value:raise ValueError('PD execution count mismatch')
    stop=finite_number(record['stop_t'],'stop time')
    if not float(first_post['t'])-1e-12<=stop<=float(first_post['t'])+float(first_post['compute_s'])+1e-12:
        raise ValueError('stop not within first post row')
    gaps=[b-a for a,b in zip(times,times[1:])]
    equal(record['mean_dt_s'],statistics.fmean(gaps),'mean dt')
    equal(record['max_dt_s'],max(gaps),'max dt')
    span=max(ends)-min(sends)
    if span>drive_budget:raise ValueError('total command span exceeds budget')
    result = dict(samples=len(rows),recomputed_fields=compared,nonzero_commands=nonzero,
        applied_command_changes=changes,max_dt_s=max(gaps),command_span_bound_s=span,
        physical_verdict='pending_student_observation')
    if balance_window is not None:
        result.update(initial_recovery_t=balance_window.recovery_t,
                      disturbance_ready_t=balance_window.disturbance_ready_t)
    return result


def check_capture(path, *, expected_setup=None):
    path=Path(path)
    checked=subprocess.run([sys.executable,'-B',str(ROOT/'tools/check_log.py'),str(path),'--rate','30'],
                           cwd=ROOT,text=True,capture_output=True)
    if checked.returncode:raise ValueError('log integrity failed: '+checked.stdout.strip())
    with path.open() as stream:
        reader=csv.DictReader(stream)
        if reader.fieldnames!=list(FIELDS):raise ValueError('unexpected/duplicate CSV header')
        rows=list(reader)
    with Path(str(path)+'.json').open() as stream:record=json.load(stream,object_pairs_hook=unique)
    result = validate_rows(rows,record)
    if expected_setup is not None:
        for key, expected in expected_setup.items():
            if record.get(key) != expected:
                raise ValueError(f'previous PD setup differs: {key}')
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('log',type=Path)
    args=parser.parse_args()
    try:result=check_capture(args.log)
    except (OSError,ValueError,KeyError,TypeError,OverflowError) as exc:
        print(f'VOID: {exc}')
        return 1
    print(f"SOFTWARE_PASS: n={result['samples']} fields={result['recomputed_fields']} "
          f"commands={result['nonzero_commands']} changes={result['applied_command_changes']} "
          'PHYSICAL_RESPONSE_AND_STOP_PENDING_STUDENT')
    if 'initial_recovery_t' in result:
        print(f"INITIAL_RECOVERY_T: {result['initial_recovery_t']} "
              f"DISTURBANCE_READY_T: {result['disturbance_ready_t']}")
    return 0


if __name__=='__main__':sys.exit(main())
