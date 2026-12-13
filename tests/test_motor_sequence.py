"""Fixed sequence tests: real sensor path, periodic fake I2C and FakePi only."""

from contextlib import redirect_stdout
from copy import deepcopy
import csv
import io
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from hw.mdd3a_gpio import MDD3AGPIO, load_gpio_config
from src.sensing.imu_calib import load_body_pitch, load_gyro_bias
from src.sensing.mpu6050 import MPU6050
from tools import run_motor_sequence as sequence
from tools.check_motor_sequence import check_capture, validate_rows
from test_mdd3a_gpio import Clock, FakePi, audit_wave
from test_motor_scout_freshness import PeriodicReadyBus

ROOT = Path(__file__).resolve().parents[1]


class SequenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = load_gpio_config(ROOT/'config/mdd3a_gpio.json')
        self.bias = load_gyro_bias(ROOT/'config/imu_gyro_bias.json')
        self.body = load_body_pitch(ROOT/'config/imu_body_pitch_preview.json')

    def raw(self, angle=0):
        up = [self.body['up_reference_sensor'][a] for a in 'xyz']
        axis = [self.body['pitch_axis_sensor'][a] for a in 'xyz']
        cross = [axis[1]*up[2]-axis[2]*up[1], axis[2]*up[0]-axis[0]*up[2],
                 axis[0]*up[1]-axis[1]*up[0]]
        radians = math.radians(-angle)
        return tuple(round(16384*(a*math.cos(radians)+c*math.sin(radians)))
                     for a,c in zip(up,cross))+(0,-159,189,-290)

    def devices(self, *, phase=0, fault=None, at=0, angle=0):
        clock = Clock()
        pi = FakePi(clock)
        bus = PeriodicReadyBus(pi, self.raw(angle), phase_us=phase)
        sensor = MPU6050(bus)
        read = sensor.read
        reads = []

        def fault_read():
            index = len(reads)
            reads.append(clock.value)
            if index == at:
                if fault == 'stale':
                    bus.freeze_after_bursts = len(bus.bursts)
                elif fault == 'late':
                    pi.advance_us(60_000)
                elif fault == 'i2c':
                    raise OSError('injected I2C failure')
                elif fault == 'interrupt':
                    raise KeyboardInterrupt
                elif fault == 'tilt':
                    bus.raw = self.raw(11)
                elif fault == 'start_angle':
                    bus.raw = self.raw(6)
            return read()

        sensor.read = fault_read
        return clock, pi, bus, sensor, reads

    def acquire(self, *, notify=None, queue_fail_tick=None, failures=None,
                advance_preparation=True, **options):
        clock, pi, bus, sensor, reads = self.devices(**options)
        drivers, messages = [], []
        stream = io.StringIO(newline='')

        def factory():
            driver = MDD3AGPIO(self.config, student_present=True, pi=pi, clock=clock,
                              lock_path=str(Path(self.directory.name)/'fake.lock'))
            drivers.append(driver)
            if failures:
                pi.failures.update(failures(pi))
            return driver

        def sleep(delay):
            if advance_preparation or delay != 1.:
                pi.advance_us(round(delay*1_000_000))
            time.sleep(0)

        def notification(message):
            messages.append(message)
            if notify:
                notify(message, pi, bus, drivers)

        original_put = sequence.CSVWriter.put
        def put(writer, row):
            if row['tick'] == queue_fail_tick:
                raise OSError('injected full queue')
            return original_put(writer, row)

        with patch.object(sequence.CSVWriter, 'put', put):
            record = sequence.run_sequence(sensor, stream, bias=self.bias, body=self.body,
                config=self.config, vbat=11.38, driver_factory=factory,
                sequence_confirmed=True, cold_boot_no_motion_reported=True,
                clock=clock, sleep=sleep, notify=notification)
        self.assertTrue(drivers[0].closed)
        self.assertFalse(drivers[0].armed)
        rows = list(csv.DictReader(io.StringIO(stream.getvalue())))
        return record, rows, pi, bus, reads, messages, stream.getvalue()

    def store(self, record, text):
        path = Path(self.directory.name)/'sequence.csv'
        path.write_text(text)
        Path(str(path)+'.json').write_text(json.dumps(record))
        return path

    def test_full_sequence_independent_pin_oracle_and_external_checker(self):
        record, rows, pi, bus, reads, messages, text = self.acquire()
        self.assertEqual(record['status'], 'complete', record)
        self.assertEqual((len(rows), record['control_ticks'], len(reads), len(bus.bursts)), (687,687,688,688))
        self.assertEqual([s['nonzero_commands'] for s in record['stages']], [6,6,6])
        self.assertEqual([m for m in messages if m.startswith('STEP:')], [
            'STEP: M1- electrical command [-0.1, 0.0]',
            'STEP: M2+ electrical command [0.0, 0.1]',
            'STEP: M2- electrical command [0.0, -0.1]'])
        commands = [(-.1,0)]*6+[(0,.1)]*6+[(0,-.1)]*6
        expected_pins = [17]*6+[24]*6+[23]*6
        for wave, command, active_pin in zip(pi.sent, commands, expected_pins):
            self.assertEqual(audit_wave(wave,*command), {p:5000 if p==active_pin else 0 for p in (27,17,24,23)})
        self.assertEqual(len(pi.sent), 18)
        self.assertFalse(any(pi.state.values()))
        result = check_capture(self.store(record,text))
        self.assertEqual(result['commands'], [6,6,6])
        self.assertTrue(all(gap >= 10 for gap in result['stopped_gaps_s']))
        self.assertTrue(all(span <= .3 for span in result['command_span_bound_s']))
        run = subprocess.run([sys.executable,'-B','-m','tools.check_motor_sequence',
                              str(Path(self.directory.name)/'sequence.csv')],cwd=ROOT,text=True,capture_output=True)
        self.assertEqual(run.returncode,0,run.stdout+run.stderr)
        self.assertIn('PHYSICAL_MOTION_AND_STOP_PENDING_STUDENT',run.stdout)

    def test_periodic_data_ready_ten_phases_complete_without_reusing_generation(self):
        for phase in range(0,10_000,1000):
            with self.subTest(phase=phase):
                record, rows, pi, bus, _, _, text = self.acquire(phase=phase)
                self.assertEqual(record['status'],'complete',record)
                self.assertTrue(all(b>a for a,b in zip(bus.bursts,bus.bursts[1:])))
                self.assertEqual(check_capture(self.store(record,text))['samples'],687)
                self.assertFalse(any(pi.state.values()))

    def test_preparation_and_both_stopped_countdowns_are_disarmed_and_low(self):
        def check(message,pi,bus,drivers):
            if message.startswith(('READY_IN:','NEXT:')):
                self.assertFalse(drivers[0].armed)
                self.assertFalse(any(pi.state.values()))
                if message.startswith('READY_IN:'):
                    self.assertEqual(len(bus.bursts),0)
                    self.assertFalse(pi.sent)
        record, _, _, _, _, messages, _ = self.acquire(notify=check)
        self.assertEqual(record['status'],'complete')
        self.assertEqual([m for m in messages if m.startswith('READY_IN:')],
                         [f'READY_IN: {n}' for n in range(10,0,-1)])
        for stage in ('M2+','M2-'):
            self.assertEqual([m for m in messages if m.startswith(f'NEXT: {stage}')],
                             [f'NEXT: {stage} IN: {n}' for n in range(10,0,-1)])

    def test_probe_angle_and_time_rejections_preserve_numbers_without_commands(self):
        for options, angle_gate, timing_gate in (({'angle':6},'FAIL','PASS'),
                ({'fault':'late'},'PASS','FAIL')):
            with self.subTest(options=options):
                record, rows, pi, _, _, _, _ = self.acquire(**options)
                self.assertEqual(record['status'],'void')
                self.assertEqual(record['initial_probe']['angle_gate'],angle_gate)
                self.assertEqual(record['initial_probe']['timing_gate'],timing_gate)
                self.assertFalse(pi.sent)
                self.assertFalse(rows)
                self.assertEqual([s['status'] for s in record['stages']], ['failed','cancelled','cancelled'])

    def test_first_sensor_fault_in_each_stage_or_gap_cancels_later_stages(self):
        # Ordinal 0 is the probe; loop tick N is read ordinal N+1.
        for at, max_waves in ((1,0),(34,3),(40,6),(310,6),(343,9),(349,12),(619,12),(652,15)):
            for fault in ('stale','i2c','late','tilt'):
                with self.subTest(at=at,fault=fault):
                    record, rows, pi, _, reads, messages, _ = self.acquire(at=at,fault=fault)
                    self.assertEqual(record['status'],'void')
                    self.assertEqual(len(reads),at+1)
                    self.assertLessEqual(len(pi.sent),max_waves)
                    self.assertEqual(rows[-1]['valid'],'0')
                    self.assertFalse(any(pi.state.values()))
                    self.assertTrue(any(s['status']=='failed' for s in record['stages']))
                    if at<339:
                        self.assertFalse(any(m.startswith('STEP: M2+') for m in messages))

    def test_baseline_requires_narrow_angle_before_second_or_third_arm(self):
        for at, commands in ((310,6),(619,12)):
            record, _, pi, _, _, _, _ = self.acquire(at=at,fault='start_angle')
            self.assertEqual(record['status'],'void')
            self.assertIn('baseline starting angle',record['reason'])
            self.assertEqual(len(pi.sent),commands)

    def test_user_interrupt_during_preparation_or_each_gap_cancels_remainder(self):
        for trigger,max_waves in (('READY_IN: 8',0),('NEXT: M2+ IN: 8',6),('NEXT: M2- IN: 8',12)):
            def stop(message,*_):
                if message==trigger:
                    raise KeyboardInterrupt
            record, _, pi, _, _, _, _ = self.acquire(notify=stop)
            self.assertEqual(record['status'],'void')
            self.assertEqual(record['reason'],'interrupted by student')
            self.assertEqual(len(pi.sent),max_waves)
            self.assertFalse(any(pi.state.values()))

    def test_unelapsed_preparation_never_reads_or_arms(self):
        record, rows, pi, bus, _, _, _ = self.acquire(advance_preparation=False)
        self.assertEqual(record['status'],'void')
        self.assertFalse(record['preparation_completed'])
        self.assertFalse(bus.bursts)
        self.assertFalse(pi.sent)
        self.assertFalse(rows)

    def test_transport_and_stop_failure_cancel_remainder(self):
        for failures in (lambda pi:{'wave_send_once':-1},
                lambda pi:{'write':lambda *_:-1 if len(pi.sent)>=6 else 0}):
            record, _, pi, _, _, messages, _ = self.acquire(failures=failures)
            self.assertEqual(record['status'],'void')
            self.assertLessEqual(len(pi.sent),6)
            self.assertFalse(any(m.startswith('STEP: M2+') for m in messages))
            self.assertEqual(record['stages'][1]['status'],'cancelled')

    def test_logging_failure_before_second_stage_cancels_both_remaining_steps(self):
        record, _, pi, _, _, messages, _ = self.acquire(queue_fail_tick=39)
        self.assertEqual(record['status'],'void')
        self.assertIn('injected full queue',record['reason'])
        self.assertEqual(len(pi.sent),6)
        self.assertFalse(any(m.startswith('STEP: M2+') for m in messages))

    def test_authorization_and_invalid_setup_fail_before_factory(self):
        clock, _, _, sensor, _ = self.devices()
        for confirmed,reported in ((False,True),(1,True),(True,False),(True,1)):
            factory=Mock(side_effect=AssertionError('must not open devices'))
            with self.assertRaisesRegex(ValueError,'authorization'):
                sequence.run_sequence(sensor,io.StringIO(),bias=self.bias,body=self.body,config=self.config,
                    vbat=11.38,driver_factory=factory,sequence_confirmed=confirmed,
                    cold_boot_no_motion_reported=reported,clock=clock)
            factory.assert_not_called()

    def test_checker_positive_controls_reject_settings_and_stop_forgery(self):
        record, rows, _, _, _, _, _ = self.acquire()
        for key,value in (('sequence',['M2+','M1-','M2-']),('rest_seconds',0),
                ('preparation_elapsed_s',9.9),('sequence_confirmed',1),
                ('boot_observation_scope','all_steps_stationary'),('control_ticks',0),
                ('nonzero_commands',0),('seconds',30.),('status','void')):
            bad=deepcopy(record); bad[key]=value
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_rows(rows,bad)
        for key,value in (('command',[.1,0]),('status','cancelled'),('stop_t',11.),
                ('nonzero_commands',0),('start_t',.9)):
            bad=deepcopy(record); bad['stages'][0][key]=value
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_rows(rows,bad)
        bad=deepcopy(record); bad['stages'][1]['driver_stop']['zero_command_confirmed']=False
        with self.assertRaises(ValueError):validate_rows(rows,bad)
        bad=deepcopy(record); bad['driver_end']['closed']=False
        with self.assertRaises(ValueError):validate_rows(rows,bad)
        bad=deepcopy(record); bad['initial_probe']['sample']['theta_deg']+=1
        with self.assertRaises(ValueError):validate_rows(rows,bad)

    def test_checker_positive_controls_reject_wrong_channel_sign_gap_and_data(self):
        record, rows, _, _, _, _, _ = self.acquire()
        for index,key,value in ((30,'u_l','.1'),(30,'u_r','.1'),(339,'u_l','.1'),
                (648,'u_r','.1'),(39,'u_l','.1'),(30,'stage','M2+'),(40,'tick','42'),
                (30,'wave_end_bound_s','2.0'),(310,'theta_deg','0.5'),(0,'valid','0')):
            bad=deepcopy(rows); bad[index][key]=value
            with self.subTest(index=index,key=key), self.assertRaises(ValueError):
                validate_rows(bad,record)
        bad=deepcopy(rows); bad[30]['u_r']='.1'
        text=io.StringIO(newline='')
        writer=csv.DictWriter(text,fieldnames=sequence.FIELDS)
        writer.writeheader();writer.writerows(bad)
        path=self.store(record,text.getvalue())
        run=subprocess.run([sys.executable,'-B','-m','tools.check_motor_sequence',str(path)],
            cwd=ROOT,text=True,capture_output=True)
        self.assertEqual(run.returncode,1,run.stdout+run.stderr)
        self.assertIn('VOID:',run.stdout)

    def test_import_help_missing_flags_and_existing_pair_never_open_devices(self):
        imported=subprocess.run([sys.executable,'-B','-c',
            'import sys; import tools.run_motor_sequence; assert "pigpio" not in sys.modules; assert "smbus2" not in sys.modules'],
            cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(imported.returncode,0,imported.stderr)
        help_run=subprocess.run([sys.executable,'-B','-m','tools.run_motor_sequence','--help'],
            cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(help_run.returncode,0,help_run.stderr)
        path=Path(self.directory.name)/'existing.csv'
        for existing,flags in ((False,[]),(True,['--student-present','--cold-boot-connected'])):
            if existing:path.write_text('preserve me')
            args=['sequence','--output',str(path),'--vbat','11.38',*flags]
            with patch.object(sys,'argv',args),patch.object(sequence,'confirm_sequence') as gate, \
                    patch.object(sequence,'MDD3AGPIO') as gpio,redirect_stdout(io.StringIO()), \
                    patch('sys.stderr',new=io.StringIO()),self.assertRaises(SystemExit):
                sequence.main()
            gate.assert_not_called();gpio.assert_not_called()
        self.assertEqual(path.read_text(),'preserve me')

    def test_exact_one_confirmation_and_cli_cancellation_has_no_devices(self):
        prompts,messages=[],[]
        self.assertTrue(sequence.confirm_sequence(lambda p:prompts.append(p) or 'START_MOTOR_SEQUENCE',messages.append))
        self.assertEqual(len(prompts),1)
        self.assertIn('M1- then M2+ then M2-',' '.join(messages))
        self.assertFalse(sequence.confirm_sequence(lambda _:'START_M1_ONCE',lambda _:None))
        path=Path(self.directory.name)/'cancel.csv'
        with patch.object(sys,'argv',['sequence','--output',str(path),'--vbat','11.38',
                '--student-present','--cold-boot-connected']), \
                patch.object(sequence,'confirm_sequence',return_value=False) as gate, \
                patch.object(sequence,'MDD3AGPIO') as gpio,redirect_stdout(io.StringIO()):
            self.assertEqual(sequence.main(),1)
        gate.assert_called_once_with();gpio.assert_not_called()
        self.assertFalse(path.exists())

    def test_cli_complete_sequence_has_only_one_authorization_and_no_further_input(self):
        clock,pi,_,sensor,_=self.devices()
        manager=MagicMock()
        path=Path(self.directory.name)/'cli.csv'
        original_run=sequence.run_sequence
        def run(sensor_arg,stream,**kwargs):
            def sleep(delay):
                pi.advance_us(round(delay*1_000_000));time.sleep(0)
            kwargs.update(clock=clock,sleep=sleep)
            return original_run(sensor_arg,stream,**kwargs)
        def driver(*_,**__):
            return MDD3AGPIO(self.config,student_present=True,pi=pi,clock=clock,
                lock_path=str(Path(self.directory.name)/'cli.lock'))
        args=['sequence','--output',str(path),'--vbat','11.38','--student-present','--cold-boot-connected']
        with patch.object(sys,'argv',args),patch.dict(sys.modules,{'smbus2':SimpleNamespace(SMBus=Mock(return_value=manager))}), \
                patch.object(sequence,'MPU6050',return_value=sensor),patch.object(sequence,'MDD3AGPIO',side_effect=driver), \
                patch.object(sequence,'run_sequence',side_effect=run), \
                patch.object(sequence,'confirm_sequence',return_value=True) as gate, \
                patch('builtins.input',side_effect=AssertionError('unexpected extra input')), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(sequence.main(),0,output.getvalue())
        gate.assert_called_once_with()
        self.assertEqual(output.getvalue().count('STAGE:'),3)
        self.assertEqual(check_capture(path)['samples'],687)
