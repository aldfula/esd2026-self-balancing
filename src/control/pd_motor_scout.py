"""Pure PD response-scout calculations; no sensor/GPIO or actuator access."""

from copy import deepcopy
import json

from hw import limits
from src.control.pd import pd_terms
from src.sensing.complementary import ComplementaryPitch, finite_number
from src.sensing.imu_calib import (apply_body_pitch, apply_gyro_bias,
    validate_body_pitch, validate_gyro_bias)
from src.sensing.mpu6050 import SAMPLE_RATE_HZ


BASELINE_SCHEMA = 'pd-motor-scout-config-v1'
KP015_SCHEMA = 'pd-motor-scout-kp015-config-v1'
GROUND_SCHEMA = 'pd-motor-scout-ground-config-v1'
GROUND_OFFSET_SCHEMA = 'pd-motor-scout-ground-config-v2'
GROUND_BALANCE_SCHEMA = 'pd-motor-scout-ground-balance-config-v1'
GROUND_SCHEMAS = (GROUND_SCHEMA, GROUND_OFFSET_SCHEMA, GROUND_BALANCE_SCHEMA)
KP_BY_SCHEMA = {BASELINE_SCHEMA: .01, KP015_SCHEMA: .015, GROUND_SCHEMA: .015,
                GROUND_OFFSET_SCHEMA: .015, GROUND_BALANCE_SCHEMA: .015}
GROUND_CONFIG_MODE = 'student_supervised_tethered_ground_only'
GROUND_REFERENCE = 'provisional_relative_angle_for_tethered_ground_response_scout_only'


def validate_config(config):
    if not isinstance(config, dict) or set(config) != {
            'schema','mode','rate_hz','tau_s','pd','body_reference_use',
            'forward_signs','balance_validated','evidence'}:
        raise ValueError('invalid PD scout configuration fields')
    schema = config['schema']
    if not isinstance(schema, str) or schema not in KP_BY_SCHEMA:
        raise ValueError('explicit provisional supervised PD configuration required')
    mode = GROUND_CONFIG_MODE if schema in GROUND_SCHEMAS else 'student_supervised_wheels_clear_only'
    reference = (GROUND_REFERENCE if schema in GROUND_SCHEMAS else
                 'provisional_relative_angle_for_supervised_response_scout_only')
    if (config['mode'] != mode or config['body_reference_use'] != reference or
            config['balance_validated'] is not False):
        raise ValueError('explicit provisional supervised PD configuration required')
    if finite_number(config['rate_hz'],'rate') != 30 or finite_number(config['tau_s'],'tau') != .1:
        raise ValueError('unapproved PD rate or filter candidate')
    gains = config['pd']
    target = 4.089 if schema in (GROUND_OFFSET_SCHEMA, GROUND_BALANCE_SCHEMA) else 0.
    expected = dict(kp_duty_per_deg=KP_BY_SCHEMA[schema],kd_duty_per_dps=.002,ki=0.,target_deg=target)
    if not isinstance(gains,dict) or set(gains) != set(expected):
        raise ValueError('invalid PD gain fields')
    if any(finite_number(gains[k],k) != v for k,v in expected.items()):
        raise ValueError('unapproved PD gain candidate or target')
    if (config['forward_signs'] != {'m1':1,'m2':1} or
            any(type(v) is not int for v in config['forward_signs'].values())):
        raise ValueError('require observed forward-positive channel mapping')
    evidence=config['evidence']
    if (not isinstance(evidence,dict) or set(evidence) != {'gain_status','body_reference','direction_records','scope'} or
            evidence['body_reference'] != 'config/imu_body_pitch_preview.json' or
            evidence['direction_records'] != ['logs/experiments/2026-12-13-m1-data-ready-start.md',
                'logs/experiments/2026-12-13-motor-direction-sequence.md'] or
            any(not isinstance(evidence[k],str) or not evidence[k] for k in ('gain_status','scope'))):
        raise ValueError('PD scout evidence/scope missing')
    return deepcopy(config)


def load_config(path):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('duplicate PD config key: '+key)
            result[key]=value
        return result
    with open(path) as stream:
        return validate_config(json.load(stream,object_pairs_hook=unique))


class GroundBalanceWindow:
    """Require initial recovery and issue at most one disturbance cue."""

    def __init__(self, start_t):
        self.start_t = start_t
        self.recovery_t = None
        self.upright_since = None
        self.disturbance_ready_t = None

    def observe(self, t, max_tilt):
        upright = max_tilt <= limits.MOTOR_GROUND_RELEASE_TILT_DEG
        if upright and self.upright_since is None:
            self.upright_since = t
        elif not upright:
            self.upright_since = None
        elapsed = t - self.start_t
        if self.recovery_t is None and elapsed >= limits.MOTOR_GROUND_BALANCE_RECOVERY_S:
            if not upright:
                raise ValueError('ground balance did not return to the upright band in the initial window')
            self.recovery_t = t
        if (self.recovery_t is not None and self.disturbance_ready_t is None and
                self.upright_since is not None and t-self.upright_since >= limits.MOTOR_GROUND_BALANCE_UPRIGHT_HOLD_S and
                elapsed <= limits.MOTOR_GROUND_BALANCE_MAX_SECONDS-limits.MOTOR_GROUND_BALANCE_DISTURBANCE_MARGIN_S):
            self.disturbance_ready_t = t
            return True
        return False


class PDScout:
    """Explicit provisional frame plus pure limiting; caller owns real outputs."""
    def __init__(self,bias,body,config,caps):
        self.bias=validate_gyro_bias(bias)
        self.body=validate_body_pitch(body)
        if self.bias['bias_dps'] != self.body['gyro_bias_dps']:
            raise ValueError('body/gyro bias mismatch')
        self.config=validate_config(config)
        self.target_deg=self.config['pd']['target_deg']
        self.caps=deepcopy(caps)
        self.fusion=ComplementaryPitch(self.config['tau_s'],SAMPLE_RATE_HZ)
        self.previous=None
        self.ticks=0
        self.faulted=False

    def trip(self):
        self.faulted=True
        self.fusion.faulted=True

    def relative_tilt(self,angle):
        return finite_number(angle,'pitch angle') - self.target_deg

    def require_start(self,row):
        if any(abs(self.relative_tilt(row[k])) > self.caps['MOTOR_TEST_START_TILT_DEG']
               for k in ('theta_deg','theta_filtered_deg')):
            self.trip()
            raise ValueError('raw/filtered starting angle outside limit')

    def step(self,sample,t,read_s):
        if self.faulted:
            raise ValueError('PD scout fault is latched')
        try:
            t=finite_number(t,'sample time')
            read_s=finite_number(read_s,'read time')
            if t < 0 or not 0 <= read_s < 1.5/SAMPLE_RATE_HZ or (self.previous is None and t >= 1.5/SAMPLE_RATE_HZ):
                raise ValueError('sensor/host timing violation')
            row=apply_body_pitch(apply_gyro_bias(sample,self.bias),self.body)
            if abs(self.relative_tilt(row['theta_deg'])) > self.caps['MOTOR_TEST_MAX_TILT_DEG']:
                raise ValueError('raw scout tilt cutoff exceeded')
            dt=None if self.previous is None else t-self.previous
            filtered=self.fusion.update(row['theta_deg'],row['gyro_dps'],dt)
            if abs(self.relative_tilt(filtered)) > self.caps['MOTOR_TEST_MAX_TILT_DEG']:
                raise ValueError('filtered scout tilt cutoff exceeded')
            gains=self.config['pd']
            terms=pd_terms(filtered,row['gyro_dps'],kp=gains['kp_duty_per_deg'],
                kd=gains['kd_duty_per_dps'],target_deg=self.target_deg)
            # This is pure candidate limiting, not a device write or an arm.
            left,right,stopped=limits.limit_motor_commands(terms['u_request'],terms['u_request'],
                filtered,sensor_ok=True,enabled=True,ground_balance=self.config['schema']==GROUND_BALANCE_SCHEMA)
            if (stopped is not False or left != right or
                    abs(finite_number(left,'limited request')) > self.caps['MOTOR_MAX_DUTY']):
                raise ValueError('PD output limit gate rejected request')
            self.previous=t
            self.ticks+=1
            return dict(row,theta_filtered_deg=filtered,dt_s=0. if dt is None else dt,
                alpha='' if self.fusion.alpha is None else self.fusion.alpha,**terms,
                u_limited=left,saturated=int(left != terms['u_request']))
        except Exception:
            self.trip()
            raise
