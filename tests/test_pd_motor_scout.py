"""PD scout PC tests: actual sensor/driver code, fake I2C/clock/GPIO only."""

from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
from decimal import Decimal as D, localcontext
import csv
import io
import json
import math
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, MagicMock, patch

from hw.limits import MOTOR_GROUND_BALANCE_MAX_DUTY
from hw.mdd3a_gpio import MDD3AGPIO,load_gpio_config
from src.control.pd_motor_scout import GROUND_BALANCE_SCHEMA, GROUND_SCHEMA, PDScout,load_config,validate_config
from src.sensing.imu_calib import (load_body_pitch,load_gyro_bias,convert_sample)
from src.sensing.mpu6050 import MPU6050
from tools import run_pd_motor_scout as scout
from tools.check_pd_motor_scout import check_capture,validate_rows
from tools.run_motor_scout import trial_limits
from test_mdd3a_gpio import Clock,FakePi,audit_wave
from test_motor_scout_freshness import PeriodicReadyBus

ROOT=Path(__file__).resolve().parents[1]


class PDScoutTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.bias=load_gyro_bias(ROOT/'config/imu_gyro_bias.json')
        self.body=load_body_pitch(ROOT/'config/imu_body_pitch_preview.json')
        self.wiring=load_gpio_config(ROOT/'config/mdd3a_gpio.json')
        self.config=load_config(ROOT/'config/pd_motor_scout.json')

    def physical(self,angle,rate):
        up=[self.body['up_reference_sensor'][a] for a in 'xyz']
        axis=[self.body['pitch_axis_sensor'][a] for a in 'xyz']
        cross=[axis[1]*up[2]-axis[2]*up[1],axis[2]*up[0]-axis[0]*up[2],axis[0]*up[1]-axis[1]*up[0]]
        radians=math.radians(-angle)
        accel=[u*math.cos(radians)+c*math.sin(radians) for u,c in zip(up,cross)]
        gyro=[self.bias['bias_dps'][a]+x*rate for a,x in zip('xyz',axis)]
        return accel,gyro

    def raw(self,angle,rate):
        accel,gyro=self.physical(angle,rate)
        return tuple(round(a*16384) for a in accel)+(0,)+tuple(round(g*131) for g in gyro)

    def unit_sample(self,angle,rate):
        accel,gyro=self.physical(angle,rate)
        sample=convert_sample(struct.pack('>7h',*self.raw(angle,rate)))
        for a,v in zip('xyz',accel):sample[f'a{a}_g']=v
        for a,v in zip('xyz',gyro):sample[f'g{a}_dps']=v
        return sample

    def devices(self,angle=2,profile=None,fault=None,at=34,phase=0):
        clock=Clock();pi=FakePi(clock)
        bus=PeriodicReadyBus(pi,self.raw(angle,0),phase_us=phase)
        sensor=MPU6050(bus);original=sensor.read
        reads=[]
        def read():
            index=len(reads);reads.append(clock.value)
            if profile:
                a,r=profile(index);bus.raw=self.raw(a,r)
            if index==at:
                if fault=='stale':bus.freeze_after_bursts=len(bus.bursts)
                elif fault=='i2c':raise OSError('injected I2C failure')
                elif fault=='late':pi.advance_us(60_000)
                elif fault=='interrupt':raise KeyboardInterrupt
                elif fault=='tilt':bus.raw=self.raw(11,0)
                elif fault=='start_angle':bus.raw=self.raw(6,0)
            return original()
        sensor.read=read
        return clock,pi,bus,sensor,reads

    def acquire(self,notify=None,failures=None,queue_fail=None,advance_preparation=True,
                fixed_forward=False,config=None,ground_driver=None,**options):
        clock,pi,bus,sensor,reads=self.devices(**options)
        stream=io.StringIO(newline='');drivers=[];messages=[]
        config = self.config if config is None else config
        if ground_driver is None:
            ground_driver = config['schema'] == GROUND_BALANCE_SCHEMA
        def factory():
            driver=MDD3AGPIO(self.wiring,student_present=True,ground_balance=ground_driver,pi=pi,clock=clock,
                lock_path=str(Path(self.directory.name)/'fake.lock'))
            drivers.append(driver)
            if failures:pi.failures.update(failures(pi))
            return driver
        def sleep(delay):
            if advance_preparation or delay!=1.:pi.advance_us(round(delay*1_000_000))
            time.sleep(0)
        def message(text):
            messages.append(text)
            if notify:notify(text,pi,bus,drivers)
        original=scout.CSVWriter.put
        def put(writer,row):
            if row['tick']==queue_fail:raise OSError('injected full queue')
            return original(writer,row)
        with patch.object(scout.CSVWriter,'put',put):
            record=scout.run_trial(sensor,stream,bias=self.bias,body=self.body,wiring=self.wiring,
                config=config,vbat=11.28,driver_factory=factory,pd_confirmed=True,
                fixed_forward=fixed_forward,
                cold_boot_no_motion_reported=True,clock=clock,sleep=sleep,notify=message)
        self.assertTrue(drivers[0].closed);self.assertFalse(drivers[0].armed)
        rows=list(csv.DictReader(io.StringIO(stream.getvalue())))
        return record,rows,pi,bus,reads,messages,stream.getvalue()

    def store(self,record,text):
        path=Path(self.directory.name)/'pd.csv'
        path.write_text(text);Path(str(path)+'.json').write_text(json.dumps(record))
        return path

    def test_p_and_d_contributions_and_saturation_against_known_unit_inputs(self):
        for angle,rate,p,d in ((2,0,.02,0),(0,5,0,.01),(-2,0,-.02,0),(0,-5,0,-.01),(2,90,.02,.18)):
            runtime=PDScout(self.bias,self.body,self.config,trial_limits())
            row=runtime.step(self.unit_sample(angle,rate),.004,.004)
            self.assertAlmostEqual(row['p_term'],p,places=12)
            self.assertAlmostEqual(row['d_term'],d,places=12)
            self.assertAlmostEqual(row['u_request'],p+d,places=12)
            self.assertAlmostEqual(row['u_limited'],max(-.1,min(.1,p+d)),places=12)

    def test_measured_irregular_dt_drives_filter_and_duplicate_time_latches(self):
        runtime=PDScout(self.bias,self.body,self.config,trial_limits())
        t=.004
        runtime.step(self.unit_sample(2,5),t,.004)
        elapsed=0
        for dt in (.031,.034,.033)*4:
            t+=dt;elapsed+=dt
            row=runtime.step(self.unit_sample(2+5*elapsed,5),t,.004)
            self.assertAlmostEqual(row['theta_filtered_deg'],2+5*elapsed,places=12)
            self.assertAlmostEqual(row['alpha'],.1/(.1+dt),places=12)
            self.assertAlmostEqual(row['dt_s'],dt,places=12)
            self.assertAlmostEqual(row['u_request'],.01*(2+5*elapsed)+.01,places=12)
        with self.assertRaises(ValueError):runtime.step(self.unit_sample(2,0),t,.004)
        with self.assertRaisesRegex(ValueError,'latched'):runtime.step(self.unit_sample(2,0),t+.033,.004)

    def test_complete_positive_and_negative_paths_have_same_motor_sign_and_wave_oracle(self):
        for angle in (2,-2):
            with self.subTest(angle=angle):
                record,rows,pi,bus,reads,_,text=self.acquire(angle=angle)
                self.assertEqual(record['status'],'complete',record)
                self.assertEqual((len(rows),record['control_ticks'],record['pd_ticks'],len(reads)),(69,69,69,70))
                self.assertEqual(record['nonzero_commands'],6)
                self.assertGreaterEqual(record['applied_command_changes'],2)
                active=[r for r in rows if r['phase']=='drive']
                self.assertEqual(len(active),len(pi.sent))
                for row,wave in zip(active,pi.sent):
                    left,right=float(row['u_l']),float(row['u_r'])
                    self.assertEqual(left,right);self.assertGreater(left*angle,0)
                    audit_wave(wave,left,right)
                self.assertTrue(all(b>a for a,b in zip(bus.bursts,bus.bursts[1:])))
                result=check_capture(self.store(record,text))
                self.assertEqual(result['samples'],69)
                self.assertLessEqual(result['command_span_bound_s'],.3)
                self.assertFalse(any(pi.state.values()))

    def test_filter_and_all_pd_fields_against_independent_decimal_recurrence(self):
        def profile(index):
            return (2+index*.001, .4*math.sin(index/8))
        record,rows,_,_,_,_,_=self.acquire(profile=profile)
        self.assertEqual(record['status'],'complete',record)
        compared=0
        with localcontext() as ctx:
            ctx.prec=50
            angle=previous=last_rate=None
            for row in rows:
                t,accel,rate=(D(row[k]) for k in ('t','theta_deg','gyro_dps'))
                if previous is None:angle=accel
                else:
                    dt=t-previous;alpha=D('.1')/(D('.1')+dt)
                    predicted=angle+(last_rate+rate)*dt/2
                    angle=predicted+(1-alpha)*(accel-predicted)
                    self.assertLess(abs(D(row['alpha'])-alpha),D('1e-12'));compared+=1
                p=D('.01')*angle;d=D('.002')*rate
                for key,expected in (('theta_filtered_deg',angle),('p_term',p),('d_term',d),
                                     ('u_request',p+d),('u_limited',max(D('-.1'),min(D('.1'),p+d)))):
                    self.assertLess(abs(D(row[key])-expected),D('1e-10'));compared+=1
                previous,last_rate=t,rate
        self.assertEqual(compared,413)

    def test_both_sign_saturation_during_drive_stays_inside_wave_and_time_limits(self):
        def profile(index):return (2,90 if index%2 else -90) if 31<=index<=36 else (2,0)
        record,rows,pi,_,_,_,text=self.acquire(profile=profile)
        self.assertEqual(record['status'],'complete',record)
        active=[r for r in rows if r['phase']=='drive']
        self.assertEqual({float(r['u_l']) for r in active},{-.1,.1})
        self.assertTrue(all(r['saturated']=='1' for r in active))
        for row,wave in zip(active,pi.sent):audit_wave(wave,float(row['u_l']),float(row['u_r']))
        self.assertEqual(check_capture(self.store(record,text))['nonzero_commands'],6)

    def test_kp015_remains_limited_and_stops_at_first_sensor_fault(self):
        self.config = load_config(ROOT/'config/pd_motor_scout_kp015.json')
        def profile(index):
            if 31 <= index <= 36:
                return 2, 90 if index % 2 else -90
            return 2, 0

        record, rows, pi, _, _, _, _ = self.acquire(profile=profile)
        self.assertEqual(record['status'], 'complete', record['reason'])
        applied = [(float(row['u_l']), float(row['u_r']))
                   for row in rows if row['phase'] == 'drive']
        self.assertEqual(applied, [(.1, .1), (-.1, -.1)] * 3)
        self.assertEqual(len(pi.sent), 6)
        for wave, command in zip(pi.sent, applied):
            audit_wave(wave, *command)

        record, _, pi, _, reads, _, _ = self.acquire(fault='stale', at=34)
        self.assertEqual(record['status'], 'void')
        self.assertTrue(record['fault_latched'])
        self.assertEqual((len(reads), len(pi.sent)), (35, 3))
        self.assertFalse(any(pi.state.values()))

    def test_zero_quantized_request_is_void_without_artificial_minimum_output(self):
        record,rows,pi,_,_,_,_=self.acquire(angle=0)
        self.assertEqual(record['status'],'void')
        self.assertIn('nonzero applied PD path did not execute',record['reason'])
        self.assertEqual(record['pd_ticks'],69)
        self.assertEqual(record['nonzero_commands'],0)
        self.assertTrue(all(float(r['u_l'])==float(r['u_r'])==0 for r in rows))
        for wave in pi.sent:audit_wave(wave,0,0)

    def test_periodic_data_ready_ten_phases_and_preparation_are_safe(self):
        def notify(_,pi,bus,drivers):
            self.assertFalse(drivers[0].armed);self.assertFalse(pi.sent)
            self.assertFalse(any(pi.state.values()));self.assertFalse(bus.bursts)
        for phase in range(0,10_000,1000):
            record,_,_,_,_,messages,text=self.acquire(phase=phase,notify=notify)
            self.assertEqual(record['status'],'complete',record)
            self.assertEqual(messages,[f'READY_IN: {n}' for n in range(10,0,-1)])
            self.assertEqual(check_capture(self.store(record,text))['samples'],69)

    def test_first_sensor_fault_stops_and_does_not_resume(self):
        for at,max_waves in ((0,0),(1,0),(31,0),(34,3),(40,6)):
            for fault in ('stale','i2c','late','tilt','interrupt'):
                with self.subTest(at=at,fault=fault):
                    record,_,pi,_,reads,_,_=self.acquire(at=at,fault=fault)
                    self.assertEqual(record['status'],'void')
                    self.assertEqual(len(reads),at+1)
                    self.assertLessEqual(len(pi.sent),max_waves)
                    self.assertTrue(record['fault_latched'])
                    self.assertFalse(any(pi.state.values()))

    def test_raw_and_filtered_cutoffs_latch_and_both_start_angles_are_checked(self):
        for angle,filtered,message in ((11,None,'raw'),(0,11,'filtered')):
            runtime=PDScout(self.bias,self.body,self.config,trial_limits())
            context=patch.object(runtime.fusion,'update',return_value=filtered) if filtered is not None else nullcontext()
            with context,self.assertRaisesRegex(ValueError,message):runtime.step(self.unit_sample(angle,0),.004,.004)
            with self.assertRaisesRegex(ValueError,'latched'):runtime.step(self.unit_sample(0,0),.037,.004)
        for raw,filtered in ((6,0),(0,6)):
            runtime=PDScout(self.bias,self.body,self.config,trial_limits())
            with self.assertRaisesRegex(ValueError,'starting angle'):
                runtime.require_start(dict(theta_deg=raw,theta_filtered_deg=filtered))
            self.assertTrue(runtime.faulted)
        for at in (0,15,31):
            record,_,pi,_,_,_,_=self.acquire(at=at,fault='start_angle')
            self.assertEqual(record['status'],'void');self.assertFalse(pi.sent)

    def test_prepare_interrupt_unelapsed_preparation_and_queue_failure_do_not_resume(self):
        def abort(message,*_):
            if message=='READY_IN: 8':raise KeyboardInterrupt
        for kwargs in ({'notify':abort},{'advance_preparation':False},{'queue_fail':33}):
            record,_,pi,_,_,_,_=self.acquire(**kwargs)
            self.assertEqual(record['status'],'void')
            self.assertLessEqual(len(pi.sent),4)
            self.assertFalse(any(pi.state.values()))

    def test_transport_and_stop_failure_are_void_and_cannot_restart(self):
        for failure in (lambda pi:{'wave_send_once':-1},
                        lambda pi:{'write':lambda *_:-1 if len(pi.sent)>=6 else 0}):
            record,_,pi,_,_,_,_=self.acquire(failures=failure)
            self.assertEqual(record['status'],'void');self.assertLessEqual(len(pi.sent),6)
            self.assertTrue(record['fault_latched'])

    def test_final_close_failure_also_latches_controller_fault(self):
        close=MDD3AGPIO.close
        def fail_on_close(driver):
            driver.pi.failures['write']=-1
            return close(driver)
        with patch.object(MDD3AGPIO,'close',fail_on_close):
            record,_,_,_,_,_,_=self.acquire()
        self.assertEqual(record['status'],'void')
        self.assertTrue(record['fault_latched'])
        self.assertTrue(record['stop_errors'])
        self.assertFalse(record['driver_end']['zero_command_confirmed'])

    def test_unapproved_configuration_and_authorization_are_rejected_before_devices(self):
        for field,value in (('tau_s',.2),('mode','free_balance'),('balance_validated',True),
                            ('forward_signs',{'m1':1,'m2':-1}),('forward_signs',{'m1':True,'m2':1})):
            bad=deepcopy(self.config);bad[field]=value
            with self.assertRaises(ValueError):validate_config(bad)
        for field,value in (('kp_duty_per_deg',.02),('ki',1),('kd_duty_per_dps',True)):
            bad=deepcopy(self.config);bad['pd'][field]=value
            with self.assertRaises(ValueError):validate_config(bad)
        bad=load_config(ROOT/'config/pd_motor_scout_kp015.json')
        bad['pd']['kp_duty_per_deg']=.01
        with self.assertRaises(ValueError):validate_config(bad)
        path=Path(self.directory.name)/'duplicate.json';path.write_text('{"mode":1,"mode":2}')
        with self.assertRaisesRegex(ValueError,'duplicate'):load_config(path)
        for confirmed,reported in ((False,True),(1,True),(True,False),(True,1)):
            factory=Mock()
            with self.assertRaisesRegex(ValueError,'authorization'):
                scout.run_trial(Mock(),io.StringIO(),bias=self.bias,body=self.body,wiring=self.wiring,
                    config=self.config,vbat=11.28,driver_factory=factory,pd_confirmed=confirmed,
                    cold_boot_no_motion_reported=reported)
            factory.assert_not_called()

    def test_checker_positive_controls_reject_calculation_commands_and_completion_forgery(self):
        record,rows,_,_,_,_,_=self.acquire()
        for index,key,value in ((0,'theta_filtered_deg','0'),(30,'p_term','0'),(30,'d_term','9'),
                (30,'u_request','0'),(30,'u_limited','.1'),(30,'u_r','-.02'),(0,'u_l','.1'),
                (30,'wave_end_bound_s','1.5'),(30,'saturated','1'),(1,'alpha','0')):
            bad=deepcopy(rows);bad[index][key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):validate_rows(bad,record)
        for key,value in (('pd_ticks',0),('nonzero_commands',0),('applied_command_changes',0),
                          ('fault_latched',True),('control_ready',True),('preparation_elapsed_s',9.),
                          ('pd_confirmed',1),('stop_t',2.)):
            bad=deepcopy(record);bad[key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):validate_rows(rows,bad)
        bad=deepcopy(rows);bad[30]['u_r']='-.02'
        text=io.StringIO(newline='');writer=csv.DictWriter(text,fieldnames=scout.FIELDS)
        writer.writeheader();writer.writerows(bad)
        path=self.store(record,text.getvalue())
        run=subprocess.run([sys.executable,'-B','-m','tools.check_pd_motor_scout',str(path)],cwd=ROOT,text=True,capture_output=True)
        self.assertEqual(run.returncode,1);self.assertIn('VOID:',run.stdout)

    def test_import_help_cancel_flags_and_existing_file_never_open_devices(self):
        run=subprocess.run([sys.executable,'-B','-c',
            'import sys; import tools.run_pd_motor_scout; assert "pigpio" not in sys.modules; assert "smbus2" not in sys.modules'],
            cwd=ROOT,text=True,capture_output=True)
        self.assertEqual(run.returncode,0,run.stderr)
        run=subprocess.run([sys.executable,'-B','-m','tools.run_pd_motor_scout','--help'],cwd=ROOT,text=True,capture_output=True)
        self.assertEqual(run.returncode,0,run.stderr)
        path=Path(self.directory.name)/'guard.csv'
        args=['pd','--output',str(path),'--vbat','11.28','--student-present','--cold-boot-connected']
        with patch.object(sys,'argv',args),patch.object(scout,'confirm_pd',return_value=False) as gate, \
                patch.object(scout,'MDD3AGPIO') as gpio,redirect_stdout(io.StringIO()):
            self.assertEqual(scout.main(),1)
        gate.assert_called_once_with(kp=.01);gpio.assert_not_called();self.assertFalse(path.exists())
        path.write_text('preserve')
        for arguments in (args,args[:-2]):
            with patch.object(sys,'argv',arguments),patch.object(scout,'confirm_pd') as gate, \
                    patch.object(scout,'MDD3AGPIO') as gpio,patch('sys.stderr',new=io.StringIO()), \
                    self.assertRaises(SystemExit):scout.main()
            gate.assert_not_called();gpio.assert_not_called()
        self.assertEqual(path.read_text(),'preserve')

    def test_confirmation_once_and_full_cli_fake_devices(self):
        prompts=[]
        self.assertTrue(scout.confirm_pd(lambda p:prompts.append(p) or 'START_PD_ONCE',lambda _:None))
        self.assertEqual(len(prompts),1)
        self.assertFalse(scout.confirm_pd(lambda _:'START_MOTOR_SEQUENCE',lambda _:None))
        messages = []
        self.assertTrue(scout.confirm_pd(lambda _:'START_PD_ONCE', messages.append, kp=.015))
        self.assertIn('Kp=0.015', ' '.join(messages))
        for candidate, kp, duty in ((None, .01, .038), ('kp015', .015, .058)):
            with self.subTest(candidate=candidate):
                self.check_cli_candidate(candidate, kp, duty)

    def check_cli_candidate(self, candidate, kp, duty, *, previous_path=None, fixed_forward=False):
        ground_balance = candidate == 'ground-balance'
        ground_pd = candidate in ('ground-pd','ground-balance')
        profile = self.ground_balance_profile if ground_balance else None
        if candidate == 'ground-pd':
            profile = lambda index: ((3.998,4.089,4.217)[index%3] if index<36 else 7.979,0)
        clock,pi,_,sensor,_=self.devices(angle=3.89,profile=profile)
        manager=MagicMock();original=scout.run_trial
        label = 'fixed-forward' if fixed_forward else candidate
        path=Path(self.directory.name)/f'cli-{label}.csv'
        def run(sensor_arg,stream,**kwargs):
            def sleep(delay):pi.advance_us(round(delay*1_000_000));time.sleep(0)
            kwargs.update(clock=clock,sleep=sleep)
            return original(sensor_arg,stream,**kwargs)
        def driver(*_,ground_balance=False,**__):return MDD3AGPIO(self.wiring,student_present=True,
                                          ground_balance=ground_balance,pi=pi,clock=clock,
                                          lock_path=str(Path(self.directory.name)/'cli.lock'))
        args=['pd','--output',str(path),'--vbat','11.28','--student-present']
        confirmation = {'kp': kp}
        if ground_pd:
            confirmation['ground_pd'] = True
            confirmation['target_deg'] = 4.089
        if ground_balance:
            confirmation['ground_balance'] = True
        if previous_path is None:
            args.append('--cold-boot-connected')
        else:
            args.extend(('--continue-from', str(previous_path)))
            confirmation['previous_run'] = previous_path.name
        if fixed_forward:
            args.append('--fixed-forward-10')
            confirmation['fixed_forward'] = True
        elif candidate is not None:
            args.extend(('--candidate', candidate))
        with patch.object(sys,'argv',args),patch.dict(sys.modules,{'smbus2':SimpleNamespace(SMBus=Mock(return_value=manager))}), \
                patch.object(scout,'MPU6050',return_value=sensor),patch.object(scout,'MDD3AGPIO',side_effect=driver), \
                patch.object(scout,'run_trial',side_effect=run),patch.object(scout,'confirm_pd',return_value=True) as gate, \
                patch('builtins.input',side_effect=AssertionError('unexpected extra input')),redirect_stdout(io.StringIO()) as output:
            self.assertEqual(scout.main(),0,output.getvalue())
        gate.assert_called_once_with(**confirmation)
        result=check_capture(path)
        self.assertEqual(result['samples'],180 if ground_balance else 129 if ground_pd else 69)
        with path.open() as stream:
            commands = [(float(row['u_l']), float(row['u_r']))
                        for row in csv.DictReader(stream) if row['phase'] == 'drive']
        if ground_balance:
            self.assertTrue(all(-.60 <= left == right <= .60 for left,right in commands))
            self.assertEqual(output.getvalue().count('GROUND_DISTURBANCE_READY'),1)
        elif ground_pd:
            self.assertTrue(all(0 < left == right <= .1 for left,right in commands))
            self.assertEqual(output.getvalue().count('GROUND_RELEASE_READY'),1)
            self.assertIn('GROUND_REFERENCE_DEG: +4.089',output.getvalue())
        else:
            self.assertEqual(commands, [(duty, duty)] * 6)
        self.assertEqual(len(pi.sent),result['nonzero_commands'])
        self.assertGreater(len(pi.sent),0)
        sent_commands = [pair for pair in commands if any(pair)]
        self.assertEqual(len(pi.sent),len(sent_commands))
        for wave, (left,right) in zip(pi.sent,sent_commands):
            audit_wave(wave,left,right)
        run=subprocess.run([sys.executable,'-B','-m','tools.check_pd_motor_scout',str(path)],cwd=ROOT,text=True,capture_output=True)
        self.assertEqual(run.returncode,0,run.stdout+run.stderr)
        return path

    @staticmethod
    def ground_balance_profile(index):
        if index == 36:
            return 7.089,0
        if 63 <= index < 66:
            return 7.089,15
        return 4.489 if index > 36 else 4.089,0

    def test_ground_balance_cli_verifies_one_cue_and_final_stop(self):
        path = self.check_cli_candidate('ground-balance',.015,None)
        record = json.loads(Path(str(path)+'.json').read_text())
        self.assertEqual(record['schema'],scout.GROUND_BALANCE_LOG_SCHEMA)
        self.assertEqual(record['limits']['MOTOR_MAX_DUTY'],MOTOR_GROUND_BALANCE_MAX_DUTY)
        self.assertEqual(record['limits']['MOTOR_TEST_MAX_SECONDS'],2.)
        self.assertLess(record['release_trigger_t'],record['initial_recovery_t'])
        self.assertLess(record['initial_recovery_t'],record['disturbance_ready_t'])
        self.assertIs(record['driver_end']['zero_command_confirmed'],True)
        with path.open() as stream:
            rows = list(csv.DictReader(stream))
        with self.assertRaisesRegex(ValueError,'disturbance cue time'):
            validate_rows(rows,dict(record,disturbance_ready_t=record['release_trigger_t']))
        with self.assertRaisesRegex(ValueError,'driver duty profile'):
            validate_rows(rows,dict(record,driver_start=dict(record['driver_start'],ground_balance_duty_cap=.1)))

    def test_ground_balance_stops_without_initial_recovery_or_fresh_data(self):
        config = load_config(ROOT/'config/pd_motor_scout_ground_balance.json')

        def no_recovery(index):
            return (4.089 if index<36 else 7.089,0)

        for profile,options,error in ((no_recovery,{},'did not return'),
                (self.ground_balance_profile,{'fault':'stale','at':40},'no fresh data_rdy')):
            with self.subTest(error=error):
                record,_,pi,_,_,messages,_=self.acquire(config=config,profile=profile,**options)
                self.assertEqual(record['status'],'void')
                self.assertIn(error,record['reason'].lower())
                self.assertFalse(any('GROUND_DISTURBANCE_READY' in message for message in messages))
                self.assertTrue(record['driver_end']['zero_command_confirmed'])
                self.assertFalse(any(pi.state.values()))

    def test_ground_balance_passes_large_pd_request_below_cap_before_stale_sensor_stop(self):
        # With the fixed scout gains and the 250 dps gyro range the request stays
        # below the 0.80 cap; cap saturation is covered in test_run_balance.py.
        config = load_config(ROOT/'config/pd_motor_scout_ground_balance.json')
        for direction in (-1,1):
            with self.subTest(direction=direction):
                def profile(index):
                    if index < 36:
                        return 4.089,0
                    if index == 36:
                        return 4.089+direction*3,direction*115
                    return 4.089+direction*4.8,direction*248

                record,rows,pi,_,reads,_,_=self.acquire(config=config,profile=profile,fault='stale',at=38)
                active = [row for row in rows if row['phase']=='drive' and row['valid']=='1']
                self.assertEqual(record['status'],'void')
                self.assertIn('no fresh data_rdy',record['reason'].lower())
                self.assertEqual(len(reads),39)
                self.assertEqual(len(pi.sent),2)
                last=active[-1]
                self.assertEqual(last['saturated'],'0')
                self.assertEqual(float(last['u_limited']),float(last['u_request']))
                self.assertGreater(direction*float(last['u_request']),.5)
                self.assertLess(abs(float(last['u_request'])),MOTOR_GROUND_BALANCE_MAX_DUTY)
                self.assertEqual(float(last['u_l']),float(last['u_r']))
                self.assertGreater(direction*float(last['u_l']),.5)
                audit_wave(pi.sent[-1],float(last['u_l']),float(last['u_r']))
                self.assertTrue(record['driver_end']['zero_command_confirmed'])
                self.assertFalse(any(pi.state.values()))

    def test_ground_balance_rejects_default_driver_and_requires_its_own_confirmation(self):
        config = load_config(ROOT/'config/pd_motor_scout_ground_balance.json')
        record,_,pi,_,reads,_,_=self.acquire(config=config,ground_driver=False)
        self.assertEqual(record['status'],'void')
        self.assertIn('driver duty profile',record['reason'])
        self.assertEqual((len(pi.sent),len(reads)),(0,0))
        for token,accepted in (('START_TETHERED_GROUND_PD_ONCE',False),
                               ('START_TETHERED_GROUND_BALANCE_ONCE',True)):
            self.assertIs(scout.confirm_pd(lambda _: token,lambda _: None,ground_pd=True,
                                           ground_balance=True,target_deg=4.089),accepted)

    def test_ground_pd_cli_uses_low_gain_and_records_restraint_confirmation(self):
        path = self.check_cli_candidate('ground-pd', .015, None)
        record = json.loads(Path(str(path)+'.json').read_text())
        self.assertEqual(record['schema'],scout.GROUND_RELEASE_SCHEMA)
        self.assertEqual(record['mode'], scout.GROUND_MODE)
        self.assertEqual(record['controller_config']['pd']['target_deg'],4.089)
        self.assertEqual(record['start_authorization_kind'], scout.GROUND_AUTHORIZATION)
        self.assertEqual(record['power_sequence'], 'cold_boot_connected')
        self.assertIs(record['driver_end']['zero_command_confirmed'], True)
        self.assertLessEqual(check_capture(path)['command_span_bound_s'], .3)
        with path.open() as stream:
            rows = list(csv.DictReader(stream))
        self.assertTrue(all(float(row['u_l'])==float(row['u_r'])==0
                            for row in rows if row['phase'] in ('baseline','await_release')))
        self.assertEqual(next(int(row['tick']) for row in rows if row['phase']=='drive'),35)
        with self.assertRaisesRegex(ValueError,'ground trigger time'):
            validate_rows(rows,dict(record,release_trigger_t=record['release_trigger_t']-.001))
        with self.assertRaisesRegex(ValueError,'ground PD requires a new cold-boot observation'):
            validate_rows(rows,dict(record,power_sequence='same_boot_continuation'))

    def test_ground_pd_rejects_previous_wheels_clear_setup_before_devices(self):
        config = load_config(ROOT/'config/pd_motor_scout_ground.json')
        driver = Mock()
        with self.assertRaisesRegex(ValueError,'ground PD requires a new cold-boot observation'):
            scout.run_trial(Mock(),io.StringIO(),bias=self.bias,body=self.body,wiring=self.wiring,
                config=config,vbat=11.28,driver_factory=driver,pd_confirmed=True,
                previous_run='pd-r06.csv',same_boot_stopped_reported=True)
        driver.assert_not_called()
        for answer, accepted in [('START_PD_ONCE',False),('START_TETHERED_GROUND_PD_ONCE',True)]:
            self.assertIs(scout.confirm_pd(lambda _: answer,lambda _: None,ground_pd=True),accepted)

    def test_ground_pd_backward_response_and_first_fault(self):
        config = load_config(ROOT/'config/pd_motor_scout_ground.json')
        def release(index):
            return (4.089 if index<36 else .199,0)
        record,rows,pi,_,_,_,text=self.acquire(config=config,profile=release)
        active = [row for row in rows if row['phase']=='drive']
        self.assertEqual(len(pi.sent),len(active))
        self.assertGreater(len(active),0)
        for row, wave in zip(active,pi.sent):
            self.assertGreater(float(row['theta_deg']),0)
            left,right=float(row['u_l']),float(row['u_r'])
            self.assertTrue(-.1 <= left < 0)
            self.assertEqual(left,right)
            audit_wave(wave,left,right)
        self.assertEqual(check_capture(self.store(record,text))['nonzero_commands'],len(active))
        for fault,fault_angle in (('tilt',15.089),('tilt',-6.911),('stale',None)):
            with self.subTest(fault=fault,fault_angle=fault_angle):
                def profile(index):
                    return (fault_angle,0) if index==39 and fault_angle is not None else release(index)
                record,_,pi,_,reads,_,_=self.acquire(config=config,profile=profile,
                    fault='stale' if fault=='stale' else None,at=39)
                self.assertEqual(record['status'],'void')
                self.assertEqual(len(reads),40)
                self.assertEqual(len(pi.sent),3)
                self.assertTrue(record['driver_end']['zero_command_confirmed'])
                self.assertFalse(any(pi.state.values()))

    def test_ground_pd_wait_timeout_early_release_and_excess_tilt_never_arm(self):
        config = load_config(ROOT/'config/pd_motor_scout_ground.json')
        for release_at, angle, error in ((200,3.,'timed out'),(9,3.,'upright release threshold'),
                                         (36,6.,'starting angle outside limit')):
            with self.subTest(release_at=release_at,angle=angle):
                def profile(index):
                    return (4.089 if index<release_at else 4.089+angle,0)
                record,_,pi,_,_,_,_=self.acquire(config=config,profile=profile)
                self.assertEqual(record['status'],'void')
                self.assertIn(error,record['reason'])
                self.assertEqual(record['drive_updates'],0)
                self.assertIsNone(record['release_trigger_t'])
                self.assertEqual(pi.sent,[])
                self.assertTrue(record['driver_end']['zero_command_confirmed'])

    def test_ground_pd_waits_when_filtered_tilt_crosses_two_before_raw(self):
        config = load_config(ROOT/'config/pd_motor_scout_ground.json')

        def release(index):
            if index < 36:
                return 4.089,0
            if index < 48:
                return 5.116,18
            return 6.589,0

        record,rows,pi,_,_,_,text=self.acquire(config=config,profile=release)
        self.assertEqual(record['status'],'complete',record)
        wait_rows = [row for row in rows if row['phase']=='await_release']
        self.assertTrue(any(2 < float(row['theta_filtered_deg'])-4.089 <=5 for row in wait_rows))
        for row in wait_rows:
            self.assertLess(abs(float(row['theta_deg'])-4.089),2)
            self.assertEqual((float(row['u_l']),float(row['u_r'])),(0,0))
        active = [row for row in rows if row['phase']=='drive']
        self.assertEqual(int(active[0]['tick']),47)
        self.assertEqual(float(active[0]['t']),record['release_trigger_t'])
        self.assertEqual(len(pi.sent),len(active))
        self.assertTrue(all(0 < float(row['u_l']) == float(row['u_r']) <= .1 for row in active))
        self.assertTrue(record['driver_end']['zero_command_confirmed'])
        self.assertEqual(check_capture(self.store(record,text))['samples'],129)
        with self.assertRaisesRegex(ValueError,'invalid ground release wait row'):
            validate_rows(rows,dict(record,schema=scout.GROUND_RELEASE_V2_SCHEMA))

    def test_ground_pd_filtered_tilt_outside_start_limit_still_prevents_arming(self):
        config = load_config(ROOT/'config/pd_motor_scout_ground.json')

        def release(index):
            return (4.089,0) if index<36 else (5.116,80)

        record,rows,pi,_,_,_,_=self.acquire(config=config,profile=release)
        self.assertEqual(record['status'],'void')
        self.assertIn('starting angle outside limit',record['reason'])
        self.assertIsNotNone(record['release_ready_t'])
        self.assertIsNone(record['release_trigger_t'])
        self.assertGreater(abs(float(rows[-1]['theta_filtered_deg'])-4.089),5)
        self.assertLess(abs(float(rows[-1]['theta_deg'])-4.089),2)
        self.assertEqual(pi.sent,[])
        self.assertTrue(record['driver_end']['zero_command_confirmed'])

    def test_checker_retains_original_ground_scout_format(self):
        lifted = load_config(ROOT/'config/pd_motor_scout_kp015.json')
        ground = load_config(ROOT/'config/pd_motor_scout_ground.json')
        ground.update(schema=GROUND_SCHEMA,pd=dict(ground['pd'],target_deg=0.))
        record,_,_,_,_,_,text=self.acquire(config=lifted)
        record.update(mode=scout.GROUND_MODE,start_authorization_kind=scout.GROUND_AUTHORIZATION,
                      controller_config=ground)
        self.assertEqual(check_capture(self.store(record,text))['samples'],69)

        def release(index):
            return (0 if index<36 else 3.89,0)
        record,_,_,_,_,_,text=self.acquire(config=ground,profile=release)
        record['schema'] = scout.GROUND_RELEASE_V2_SCHEMA
        self.assertEqual(check_capture(self.store(record,text))['samples'],129)

    def test_ground_offset_rejects_an_unapproved_reference(self):
        ground = load_config(ROOT/'config/pd_motor_scout_ground.json')
        with self.assertRaisesRegex(ValueError,'target'):
            validate_config(dict(ground,pd=dict(ground['pd'],target_deg=0.)))

    def test_fixed_forward_cli_uses_exact_duty_after_a_normal_pd_run(self):
        previous = self.check_cli_candidate('kp015', .015, .058)
        path = self.check_cli_candidate(None, .01, .1, previous_path=previous, fixed_forward=True)
        record = json.loads(Path(str(path)+'.json').read_text())
        self.assertEqual(record['mode'], scout.FIXED_FORWARD_MODE)
        self.assertEqual(record['start_authorization_kind'], scout.FIXED_FORWARD_AUTHORIZATION)
        self.assertEqual(record['previous_pd_run'], previous.name)
        self.assertIs(record['driver_end']['zero_command_confirmed'], True)
        self.assertLessEqual(check_capture(path)['command_span_bound_s'], .3)

    def test_fixed_forward_requires_its_own_confirmation(self):
        for response, accepted in [('START_PD_ONCE', False), ('CONTINUE_PD_ONCE', False),
                                   ('START_FIXED_FORWARD_10_ONCE', True)]:
            self.assertIs(scout.confirm_pd(lambda _: response, lambda _: None,
                                           previous_run='pd-r05.csv', fixed_forward=True), accepted)

    def test_fixed_forward_stops_at_first_sensor_fault(self):
        record,_,pi,_,reads,_,_=self.acquire(fixed_forward=True,at=34,fault='stale')
        self.assertEqual(record['status'],'void')
        self.assertEqual(len(reads),35)
        self.assertEqual(len(pi.sent),3)
        self.assertTrue(record['fault_latched'])
        self.assertTrue(record['driver_end']['zero_command_confirmed'])
        self.assertFalse(any(pi.state.values()))

    def test_fixed_forward_checker_rejects_changed_duty_and_mode(self):
        record,rows,_,_,_,_,_=self.acquire(fixed_forward=True,angle=-2)
        active = next(row for row in rows if row['phase']=='drive')
        self.assertEqual((float(active['u_l']),float(active['u_r'])),(.1,.1))
        self.assertLess(float(active['u_limited']),0)
        with self.assertRaisesRegex(ValueError,'authorization mismatch'):
            scout_record = dict(record,mode=scout.PD_MODE)
            validate_rows(rows,scout_record)
        active['u_l'] = '0.065'
        with self.assertRaisesRegex(ValueError,'quantized M1'):
            validate_rows(rows,record)

    def test_same_boot_cli_accepts_a_verified_cold_boot_run_and_records_its_scope(self):
        previous = self.check_cli_candidate(None, .01, .038)
        path = self.check_cli_candidate('kp015', .015, .058, previous_path=previous)
        meta = Path(str(path)+'.json')
        record = json.loads(meta.read_text())
        self.assertEqual(record['power_sequence'], 'same_boot_continuation')
        self.assertEqual(record['previous_pd_run'], previous.name)
        self.assertIs(record['cold_boot_no_motion_reported'], False)
        self.assertIs(record['same_boot_stopped_reported'], True)
        record['cold_boot_no_motion_reported'] = True
        meta.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'same-boot confirmation'):
            check_capture(path)

    def test_same_boot_rejects_unusable_previous_logs_before_confirmation_or_devices(self):
        record, _, _, _, _, _, text = self.acquire()
        previous = self.store(record, text)
        metadata = Path(str(previous)+'.json')
        output = Path(self.directory.name)/'continuation.csv'
        args = ['pd', '--output', str(output), '--vbat', '11.28', '--student-present',
                '--continue-from', str(previous)]
        for bad in ('missing', 'void', 'stop_error', 'different_setup'):
            with self.subTest(bad=bad):
                edited = deepcopy(record)
                if bad == 'missing':
                    metadata.unlink()
                else:
                    if bad == 'void':
                        edited['status'] = 'void'
                    elif bad == 'stop_error':
                        edited['driver_end']['zero_command_confirmed'] = False
                    else:
                        edited['wiring']['channels']['m1']['student_label'] = 'changed'
                        for phase in ('driver_start', 'driver_stop', 'driver_end'):
                            edited[phase]['config'] = edited['wiring']
                    metadata.write_text(json.dumps(edited))
                with patch.object(sys, 'argv', args), patch.object(scout, 'confirm_pd') as confirm, \
                        patch.object(scout, 'MDD3AGPIO') as driver, patch('sys.stderr', new=io.StringIO()), \
                        self.assertRaises(SystemExit):
                    scout.main()
                confirm.assert_not_called()
                driver.assert_not_called()
                self.assertFalse(output.exists())

    def test_same_boot_requires_its_own_student_confirmation(self):
        for response, accepted in [('START_PD_ONCE', False), ('CONTINUE_PD_ONCE', True)]:
            self.assertIs(scout.confirm_pd(lambda _: response, lambda _: None,
                                          previous_run='pd-r03.csv'), accepted)
        factory = Mock()
        with self.assertRaisesRegex(ValueError, 'same-boot stop and setup confirmation'):
            scout.run_trial(Mock(), io.StringIO(), bias=self.bias, body=self.body, wiring=self.wiring,
                config=self.config, vbat=11.28, driver_factory=factory, pd_confirmed=True,
                previous_run='pd-r03.csv')
        factory.assert_not_called()
