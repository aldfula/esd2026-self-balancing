#!/usr/bin/env python3
"""Student-operated, one-window motor response scout.

Import/help are inert. This tool does not demonstrate free balancing or adopt
the provisional body frame as a measured balance point. No gain overrides.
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

from hw.limits import (MOTOR_GROUND_BALANCE_MAX_DUTY, MOTOR_GROUND_BALANCE_MAX_SECONDS,
    MOTOR_GROUND_RELEASE_TILT_DEG, MOTOR_GROUND_RELEASE_WAIT_S)
from hw.mdd3a_gpio import MDD3AGPIO, command_deadline_s, load_gpio_config
from src.control.pd_motor_scout import (
    BASELINE_SCHEMA, GROUND_BALANCE_SCHEMA, GROUND_OFFSET_SCHEMA, GROUND_SCHEMAS, KP015_SCHEMA,
    KP_BY_SCHEMA, GroundBalanceWindow, PDScout, load_config, validate_config,
)
from src.sensing.complementary import finite_number
from src.sensing.imu_calib import apply_body_pitch, apply_gyro_bias, load_body_pitch, load_gyro_bias
from src.sensing.mpu6050 import MPU6050, SAMPLE_RATE_HZ
from tools.collect_imu import CSVWriter
from tools.run_motor_scout import ROOT, FIELDS as SCOUT_FIELDS, PREPARATION_SECONDS, validate_setup
from tools.run_motor_sequence import require_stop

PD_FIELDS = ('theta_filtered_deg','dt_s','alpha','p_term','d_term','u_request','u_limited','saturated')
FIELDS = SCOUT_FIELDS+PD_FIELDS
PD_MODE = 'supervised_pd_response_scout'
FIXED_FORWARD_MODE = 'supervised_fixed_forward_response_scout'
GROUND_MODE = 'supervised_tethered_ground_pd_response_scout'
GROUND_BALANCE_MODE = 'supervised_tethered_ground_pd_balance_scout'
GROUND_RELEASE_V2_SCHEMA = 'pd-motor-scout-ground-release-v2'
GROUND_RELEASE_SCHEMA = 'pd-motor-scout-ground-release-v3'
GROUND_BALANCE_LOG_SCHEMA = 'pd-motor-scout-ground-balance-v1'
PD_AUTHORIZATION = 'student_pd_confirmation_before_preparation'
FIXED_FORWARD_AUTHORIZATION = 'student_fixed_forward_confirmation_before_preparation'
GROUND_AUTHORIZATION = 'student_tethered_ground_confirmation_before_preparation'
GROUND_BALANCE_AUTHORIZATION = 'student_tethered_ground_balance_confirmation_before_preparation'
CONFIGS = {
    'baseline': ('pd_motor_scout.json', BASELINE_SCHEMA),
    'kp015': ('pd_motor_scout_kp015.json', KP015_SCHEMA),
    'ground-pd': ('pd_motor_scout_ground.json', GROUND_OFFSET_SCHEMA),
    'ground-balance': ('pd_motor_scout_ground_balance.json', GROUND_BALANCE_SCHEMA),
}


def validate_previous_run_name(name):
    if not isinstance(name, str) or Path(name).name != name or Path(name).suffix != '.csv':
        raise ValueError('require a previous PD CSV filename')
    return name


def validate_pd_setup(bias,body,wiring,config):
    bias,body,caps=validate_setup(bias,body,wiring)
    config=validate_config(config)
    if caps != dict(MOTOR_MAX_DUTY=.1,MOTOR_TEST_DUTY=.1,MOTOR_TEST_MAX_SECONDS=.3,
            MOTOR_TEST_START_TILT_DEG=5.,MOTOR_TEST_MAX_TILT_DEG=10.,MAX_TILT_DEG=35.):
        raise ValueError('require the approved PD scout limit snapshot')
    if config['schema'] == GROUND_BALANCE_SCHEMA:
        caps.update(MOTOR_MAX_DUTY=MOTOR_GROUND_BALANCE_MAX_DUTY,
                    MOTOR_TEST_MAX_SECONDS=MOTOR_GROUND_BALANCE_MAX_SECONDS)
    return bias,body,caps,config


def run_trial(sensor,stream,*,bias,body,wiring,config,vbat,driver_factory,
              pd_confirmed=False,cold_boot_no_motion_reported=False,
              previous_run=None,same_boot_stopped_reported=False,fixed_forward=False,
              clock=time.monotonic,sleep=time.sleep,notify=print,metadata=None):
    bias,body,caps,config=validate_pd_setup(bias,body,wiring,config)
    ground_pd = config['schema'] in GROUND_SCHEMAS
    ground_balance = config['schema'] == GROUND_BALANCE_SCHEMA
    if type(fixed_forward) is not bool or (fixed_forward and config['schema'] != BASELINE_SCHEMA):
        raise ValueError('fixed forward requires the baseline reference configuration')
    if ground_pd and previous_run is not None:
        raise ValueError('ground PD requires a new cold-boot observation after preparing the ground setup')
    if pd_confirmed is not True:
        raise ValueError('explicit PD scout authorization required')
    if previous_run is None:
        if cold_boot_no_motion_reported is not True or same_boot_stopped_reported is not False:
            raise ValueError('explicit PD scout authorization and boot observation required')
    else:
        validate_previous_run_name(previous_run)
        if cold_boot_no_motion_reported is not False or same_boot_stopped_reported is not True:
            raise ValueError('explicit same-boot stop and setup confirmation required')
    if finite_number(vbat,'pre-run voltage') <= 0:
        raise ValueError('positive manual voltage required')
    runtime=PDScout(bias,body,config,caps)
    record=metadata if metadata is not None else {}
    schema,mode,authorization = 'pd-motor-scout-v1',PD_MODE,PD_AUTHORIZATION
    if fixed_forward:
        mode, authorization = FIXED_FORWARD_MODE, FIXED_FORWARD_AUTHORIZATION
    elif ground_balance:
        schema,mode,authorization = GROUND_BALANCE_LOG_SCHEMA,GROUND_BALANCE_MODE,GROUND_BALANCE_AUTHORIZATION
    elif ground_pd:
        schema,mode,authorization = GROUND_RELEASE_SCHEMA,GROUND_MODE,GROUND_AUTHORIZATION
    release_deadline = 1. + MOTOR_GROUND_RELEASE_WAIT_S
    seconds = 2. + caps['MOTOR_TEST_MAX_SECONDS'] + (MOTOR_GROUND_RELEASE_WAIT_S if ground_pd else 0.)
    record.update(schema=schema,mode=mode,
        status='running',reason='',pd_confirmed=True,control_ready=False,balance_validated=False,
        power_sequence='cold_boot_connected',cold_boot_no_motion_reported=True,
        boot_observation_source='student_report',boot_observation_scope='before_program_only',
        boot_gpio_waveform_measured=False,pre_program_output_limit_verified=False,
        prepared_under_isolation=False,start_authorization_kind=authorization,
        preparation_seconds=PREPARATION_SECONDS,preparation_completed=False,preparation_elapsed_s=None,
        rate_hz=SAMPLE_RATE_HZ,sensor_rate_hz=100.,seconds=seconds,
        target_samples=round(seconds*SAMPLE_RATE_HZ),samples=0,
        baseline_s=1.,post_s=1.,control_ticks=0,pd_ticks=0,drive_updates=0,nonzero_commands=0,
        applied_command_changes=0,i2c_err=0,limits=caps,controller_config=deepcopy(config),
        gyro_bias=deepcopy(bias),body_pitch=deepcopy(body),wiring=deepcopy(wiring),
        vbat=vbat,vbat_source='manual_pre_run',motor_interface='pigpio_one_shot_wave',
        command_kind='daemon_ack_not_physical_measurement',wave_window_s=command_deadline_s(),
        physical_verdict='pending_student_observation',stop_errors=[])
    if ground_pd:
        record.update(release_threshold_deg=MOTOR_GROUND_RELEASE_TILT_DEG,
            release_wait_s=MOTOR_GROUND_RELEASE_WAIT_S,release_ready_t=None,release_trigger_t=None)
    if ground_balance:
        record.update(initial_recovery_t=None,disturbance_ready_t=None)
    if previous_run is not None:
        record.update(power_sequence='same_boot_continuation',
            cold_boot_no_motion_reported=False,
            boot_observation_scope='same_boot_stop_and_setup_reported',
            previous_pd_run=previous_run,same_boot_stopped_reported=True)
    writer=CSVWriter(stream,diagnostics=True,fields=FIELDS)
    driver=None
    balance_window=None
    times=[]
    previous=None
    applied=(0.,0.)

    def read():
        try:return sensor.read()
        except OSError:
            record['i2c_err']+=1
            raise

    try:
        driver=driver_factory()
        record['driver_start']=driver.snapshot()
        require_stop(record['driver_start'],closed=False)
        expected_cap = caps['MOTOR_MAX_DUTY'] if ground_balance else None
        if record['driver_start'].get('ground_balance_duty_cap') != expected_cap:
            raise ValueError('driver duty profile does not match the selected scout')
        record['registers_start']=sensor.configure(sleep=sleep)
        prepared=clock()
        try:
            for remaining in range(PREPARATION_SECONDS,0,-1):
                notify(f'READY_IN: {remaining}')
                sleep(1.)
        finally:
            record['preparation_elapsed_s']=finite_number(clock()-prepared,'preparation time')
        if record['preparation_elapsed_s'] < PREPARATION_SECONDS:
            raise ValueError('preparation interval was not completed')
        record['preparation_completed']=True
        before=clock()
        probe=apply_body_pitch(apply_gyro_bias(read(),bias),body)
        elapsed=clock()-before
        angle_ok=abs(runtime.relative_tilt(probe['theta_deg'])) <= caps['MOTOR_TEST_START_TILT_DEG']
        time_ok=0 <= elapsed < command_deadline_s()
        record['initial_probe']=dict(sample=deepcopy(probe),read_convert_s=elapsed,
            angle_gate='PASS' if angle_ok else 'FAIL',timing_gate='PASS' if time_ok else 'FAIL')
        if not angle_ok or not time_ok:
            raise ValueError(f"initial gate rejected: theta_deg={probe['theta_deg']:.6f}, "
                             f'read_convert_ms={1000*elapsed:.6f}')
        epoch=clock()+1/SAMPLE_RATE_HZ
        end=epoch+1.+caps['MOTOR_TEST_MAX_SECONDS']
        last_sample=end-2*command_deadline_s()
        finished_drive=False
        for tick in range(record['target_samples']):
            delay=epoch+tick/SAMPLE_RATE_HZ-clock()
            if delay>0:sleep(delay)
            before=clock()
            row=dict(tick=tick,vbat=vbat,i2c_err=record['i2c_err'],valid=1,error='',
                     u_l=0.,u_r=0.,command_t='',wave_end_bound_s='')
            try:
                sample=read()
                acquired=clock()
                t=acquired-epoch
                row.update(t=t,read_s=acquired-before)
                row.update(runtime.step(sample,t,row['read_s']))
                if previous is not None and not 0<acquired-previous<command_deadline_s():
                    raise ValueError('sensor/host timing violation')
                if ground_pd and record['release_trigger_t'] is None:
                    runtime.require_start(row)
                    if t >= release_deadline:
                        raise ValueError('ground release timed out')
                    raw_tilt = abs(runtime.relative_tilt(row['theta_deg']))
                    if record['release_ready_t'] is None:
                        filtered_tilt = abs(runtime.relative_tilt(row['theta_filtered_deg']))
                        if max(raw_tilt,filtered_tilt) >= MOTOR_GROUND_RELEASE_TILT_DEG:
                            raise ValueError('hold the body within the upright release threshold until the ready signal')
                        if t >= 1.:
                            record['release_ready_t'] = t
                            notify('GROUND_RELEASE_READY: release the support from clear of the wheels')
                    elif raw_tilt >= MOTOR_GROUND_RELEASE_TILT_DEG:
                        record['release_trigger_t'] = t
                        end = acquired + caps['MOTOR_TEST_MAX_SECONDS']
                        last_sample = end - 2 * command_deadline_s()
                        if ground_balance:
                            balance_window = GroundBalanceWindow(t)
                if t<1.:
                    row['phase']='baseline'
                    runtime.require_start(row)
                elif ground_pd and record['release_trigger_t'] is None:
                    row['phase']='await_release'
                elif not finished_drive and acquired<last_sample:
                    row['phase']='drive'
                    cue_disturbance = False
                    if balance_window is not None:
                        max_tilt = max(abs(runtime.relative_tilt(row[key]))
                                       for key in ('theta_deg','theta_filtered_deg'))
                        cue_disturbance = balance_window.observe(t,max_tilt)
                    if not driver.armed:
                        runtime.require_start(row)
                        driver.arm(student_present=True)
                    # Preserve the PD trace as a reference while selecting the explicit test duty.
                    command=caps['MOTOR_TEST_DUTY'] if fixed_forward else row['u_limited']
                    state=driver.update(command,command,row['theta_deg'],
                                        sample_time_s=acquired,sensor_ok=True)
                    sent=clock()
                    q=tuple(finite_number(x,'quantized command') for x in state['last_quantized'])
                    if (tuple(state['last_limited']) != (command,command) or len(q)!=2 or q[0]!=q[1] or
                            any(abs(x)>abs(command) or x*command<0 for x in q) or
                            sent+command_deadline_s()>end):
                        raise ValueError('PD command or finite waveform budget violation')
                    if fixed_forward and q != (command,command):
                        raise ValueError('fixed forward command did not apply exactly on both channels')
                    row.update(u_l=q[0],u_r=q[1],command_t=sent-epoch,
                               wave_end_bound_s=sent-epoch+command_deadline_s())
                    record['drive_updates']+=1
                    if any(q):record['nonzero_commands']+=1
                    if balance_window is not None:
                        record['initial_recovery_t'] = balance_window.recovery_t
                        if cue_disturbance:
                            record['disturbance_ready_t'] = t
                            notify('GROUND_DISTURBANCE_READY: apply the one agreed disturbance from clear of the wheels')
                else:
                    row['phase']='post'
                    if not finished_drive:
                        record['driver_stop']=driver.disarm()
                        record['stop_t']=clock()-epoch
                        require_stop(record['driver_stop'],closed=False)
                        finished_drive=True
                finished=clock()
                row['compute_s']=finished-acquired
                if not 0<=row['compute_s'] or finished-before>=command_deadline_s() or finished-epoch>=record['seconds']:
                    raise ValueError('processing deadline violation')
                current=(row['u_l'],row['u_r'])
                if current!=applied:record['applied_command_changes']+=1
                applied=current
                previous=acquired
                times.append(t)
                record['control_ticks']+=1
            except Exception as exc:
                runtime.trip()
                try:driver.disarm()
                except Exception as stop_exc:record['stop_errors'].append(str(stop_exc))
                row.setdefault('t',clock()-epoch)
                row.update(valid=0,i2c_err=record['i2c_err'],error=f'{type(exc).__name__}: {exc}')
            writer.put(row)
            if row['valid']!=1:raise ValueError(row['error'])
        if not finished_drive or record['nonzero_commands']==0 or record['applied_command_changes']==0:
            raise ValueError('nonzero applied PD path did not execute; do not increase automatically')
        record['registers_end']=sensor.verify_settings()
        record['status']='complete'
    except KeyboardInterrupt:
        runtime.trip()
        record.update(status='void',reason='interrupted by student')
    except Exception as exc:
        runtime.trip()
        record.update(status='void',reason=f'{type(exc).__name__}: {exc}')
    finally:
        if driver is not None:
            try:driver.close()
            except Exception as exc:
                runtime.trip()
                record['stop_errors'].append(str(exc))
                record.update(status='void',reason='stop command not confirmed')
            record['driver_end']=driver.snapshot()
            if record['status']=='complete':
                try:require_stop(record['driver_end'],closed=True)
                except ValueError as exc:
                    runtime.trip()
                    record.update(status='void',reason=str(exc))
            elif record['driver_end'].get('zero_command_confirmed') is not True:
                runtime.trip()
                record['stop_errors'].append('final zero acknowledgement incomplete')
        try:writer.close()
        except Exception as exc:
            runtime.trip()
            record.update(status='void',reason=f'CSV writer: {exc}')
        gaps=[b-a for a,b in zip(times,times[1:])]
        record.update(samples=writer.rows,pd_ticks=runtime.ticks,fault_latched=runtime.faulted,
            writer_diagnostics=writer.report(),mean_dt_s=statistics.fmean(gaps) if gaps else None,
            max_dt_s=max(gaps) if gaps else None)
    return record


def confirm_pd(input_fn=input,print_fn=print,*,kp=KP_BY_SCHEMA[BASELINE_SCHEMA],previous_run=None,
               fixed_forward=False,ground_pd=False,ground_balance=False,target_deg=0.):
    if previous_run is None:
        print_fn('All wiring completed with ALL power off; no motion since boot.')
        token = 'START_PD_ONCE'
    else:
        print_fn(f'Previous PD log checked: {previous_run!r}. Confirm the same boot and power, '
                 'unchanged wiring and support, both wheels stopped now, and no intervening motor run.')
        token = 'CONTINUE_PD_ONCE'
    print_fn('External fuse absent under the student-approved project conditions. '
             'Battery overcurrent cutoff rating unverified; reachable power cutoff required. '
             'Exclusive daemon use; no other motor program. Keep powered wiring unchanged.')
    if ground_pd:
        token = 'START_TETHERED_GROUND_PD_ONCE'
        print_fn('Both wheels on the floor, with a secured fall restraint. Keep hands clear of the wheels. '
                 'Hold the body near the provisional upright reference until GROUND_RELEASE_READY, '
                 'then release the support from clear of the wheels. '
                 f'Kp={kp:g} Kd=.002 upright sensor angle={target_deg:+.3f}deg tau=.1s.')
        if ground_balance:
            token = 'START_TETHERED_GROUND_BALANCE_ONCE'
            print_fn(f'Authorize ONE tethered PD balance window, <= {MOTOR_GROUND_BALANCE_MAX_DUTY:.0%} '
                     f'each, <= {MOTOR_GROUND_BALANCE_MAX_SECONDS:g}s budget. '
                     'Apply the agreed disturbance once only after GROUND_DISTURBANCE_READY.')
        else:
            print_fn('Authorize ONE tethered PD response window, <=10% each, <=0.3s budget.')
    else:
        print_fn('Wheels clear and body fixed.')
    if fixed_forward:
        token = 'START_FIXED_FORWARD_10_ONCE'
        print_fn('Authorize ONE fixed forward response scout on BOTH motors, +10% each, <=0.3s budget. '
                 'PD values are recorded for reference only.')
    elif not ground_pd:
        print_fn('Authorize ONE provisional PD response scout on BOTH motors, <=10% each, <=0.3s budget. '
                 f'Kp={kp:g} Kd=.002 target=0deg tau=.1s. This is not free balancing.')
    print_fn('10 seconds preparation after confirmation, no further typing. '
             'Cut power on unexpected motion or stop failure. Pre-program GPIO is not measured or guaranteed.')
    return input_fn(f'Confirm the conditions above and one scout; type {token}: ') == token


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--vbat',type=float,required=True)
    command = parser.add_mutually_exclusive_group()
    command.add_argument('--candidate', choices=CONFIGS, default='baseline',
                         help='select a PD candidate (default: baseline)')
    command.add_argument('--fixed-forward-10', action='store_true',
                         help='one fixed +10%% forward command window on both motors')
    parser.add_argument('--student-present',action='store_true')
    startup = parser.add_mutually_exclusive_group(required=True)
    startup.add_argument('--cold-boot-connected',action='store_true')
    startup.add_argument('--continue-from',type=Path,metavar='PREVIOUS_PD_CSV',
                         help='continue in the same boot after a verified complete PD run')
    args=parser.parse_args()
    try:
        if not args.student_present:
            raise ValueError('explicit student presence required')
        sidecar=Path(str(args.output)+'.json')
        if args.output.suffix!='.csv' or finite_number(args.vbat,'vbat')<=0:
            raise ValueError('require .csv and positive pre-run voltage')
        if any(p.exists() or p.is_symlink() for p in (args.output,sidecar)):
            raise ValueError('output pair already exists; never overwrite')
        bias=load_gyro_bias(ROOT/'config/imu_gyro_bias.json')
        body=load_body_pitch(ROOT/'config/imu_body_pitch_preview.json')
        wiring=load_gpio_config(ROOT/'config/mdd3a_gpio.json')
        config_name, expected_schema = CONFIGS[args.candidate]
        config=load_config(ROOT/'config'/config_name)
        if config['schema'] != expected_schema:
            raise ValueError('PD configuration does not match the selected candidate')
        validate_pd_setup(bias,body,wiring,config)
        confirmation = {'kp': config['pd']['kp_duty_per_deg']}
        ground_balance = expected_schema == GROUND_BALANCE_SCHEMA
        if expected_schema in GROUND_SCHEMAS:
            if not args.cold_boot_connected:
                raise ValueError('ground PD requires --cold-boot-connected')
            confirmation['ground_pd'] = True
            confirmation['target_deg'] = config['pd']['target_deg']
            if ground_balance:
                confirmation['ground_balance'] = True
        if args.fixed_forward_10:
            confirmation['fixed_forward'] = True
        if args.continue_from is not None:
            from tools.check_pd_motor_scout import check_capture
            previous_run = validate_previous_run_name(args.continue_from.name)
            check_capture(args.continue_from, expected_setup={
                'gyro_bias': bias, 'body_pitch': body, 'wiring': wiring,
            })
            confirmation['previous_run'] = previous_run
    except (OSError,ValueError,KeyError,TypeError,OverflowError) as exc:parser.error(str(exc))
    if not confirm_pd(**confirmation):
        print('CANCELLED: no devices opened')
        return 1
    record=dict(started_at=datetime.now().astimezone().isoformat())
    try:
        from smbus2 import SMBus
        record['code_base_commit']=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
        record['code_working_tree_modified']=bool(subprocess.check_output(
            ['git','status','--porcelain','--','hw','src','config','tools'],cwd=ROOT,text=True).strip())
        args.output.parent.mkdir(parents=True,exist_ok=True)
        with args.output.open('x',newline='') as stream,sidecar.open('x') as meta:
            json.dump(record,meta,indent=2);meta.flush()
            try:
                with SMBus(1) as bus:
                    run_trial(MPU6050(bus),stream,bias=bias,body=body,wiring=wiring,config=config,
                        vbat=args.vbat,driver_factory=lambda:MDD3AGPIO(wiring,student_present=True,
                                                                      ground_balance=ground_balance),
                        pd_confirmed=True,cold_boot_no_motion_reported=args.cold_boot_connected,
                        previous_run=confirmation.get('previous_run'),
                        fixed_forward=args.fixed_forward_10,
                        same_boot_stopped_reported=args.continue_from is not None,metadata=record,
                        notify=lambda text:print(text,flush=True))
            except Exception as exc:record.update(status='void',reason=f'{type(exc).__name__}: {exc}')
            meta.seek(0);json.dump(record,meta,indent=2,allow_nan=False);meta.write('\n');meta.truncate()
    except (ImportError,OSError,ValueError,subprocess.SubprocessError) as exc:
        print(f'VOID: {exc}',file=sys.stderr)
        return 1
    print(f"{record['status'].upper()}: {args.output} samples={record.get('samples',0)} "
          'PHYSICAL_RESPONSE_AND_STOP_PENDING_STUDENT')
    if 'initial_probe' in record:
        p=record['initial_probe']
        print(f"INITIAL_THETA_DEG: {p['sample']['theta_deg']:.6f} ANGLE_GATE: {p['angle_gate']} "
              f"READ_CONVERT_MS: {1000*p['read_convert_s']:.6f} TIMING_GATE: {p['timing_gate']}")
        if record['mode'] in (GROUND_MODE,GROUND_BALANCE_MODE):
            target_deg=record['controller_config']['pd']['target_deg']
            print(f"GROUND_REFERENCE_DEG: {target_deg:+.3f} "
                  f"INITIAL_RELATIVE_THETA_DEG: {p['sample']['theta_deg']-target_deg:+.6f}")
    print('Keep wiring unchanged; preserve logs. No automatic repeat/increase. '
          'Report both wheels, response direction and physical stop.')
    return 0 if record['status']=='complete' else 1


if __name__=='__main__':sys.exit(main())
