"""PC-only GPIO driver checks; all daemon/GPIO calls go to FakePi."""

from copy import deepcopy
from fractions import Fraction
from itertools import product
from pathlib import Path
import json
import math
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hw import limits
from hw.mdd3a_gpio import (MDD3AGPIO, Pulse, command_deadline_s, load_gpio_config,
                           plan_wave, validate_gpio_config, wave_window_us)

ROOT=Path(__file__).resolve().parents[1]
PINS=(27,17,24,23)
MASK=sum(1<<p for p in PINS)


class Clock:
    def __init__(self):self.value=0.0
    def __call__(self):return self.value


def audit_wave(pulses,m1,m2,frequency=1000):
    """Independent digital interpreter and rational on-time oracle."""
    state={pin:1 for pin in PINS}  # Even an initially High state must clear.
    on_times=dict.fromkeys(PINS,0)
    elapsed=0
    for index,p in enumerate(pulses):
        assert type(p.delay) is int and p.delay>0
        assert p.gpio_on & p.gpio_off == 0
        assert (p.gpio_on|p.gpio_off) & ~MASK == 0
        for pin in PINS:
            if p.gpio_on & (1<<pin):state[pin]=1
            if p.gpio_off & (1<<pin):state[pin]=0
        if index==0:assert not any(state.values()),'initial state is not Low'
        assert not (state[27] and state[17]),'M1 inputs overlap'
        assert not (state[24] and state[23]),'M2 inputs overlap'
        for pin in PINS:on_times[pin]+=state[pin]*p.delay
        elapsed+=p.delay
    assert elapsed==50000,'wrong finite duration'
    assert not any(state.values()),'terminal state is not Low'
    period=1_000_000//frequency
    cycles=50000//period
    expected={pin:0 for pin in PINS}
    for command,pair in ((m1,PINS[:2]),(m2,PINS[2:])):
        magnitude=abs(Fraction(str(command)))
        width=(magnitude*period).numerator//(magnitude*period).denominator
        high=cycles*width-max(0,width-(period-2))
        pin=pair[0] if command>=0 else pair[1]
        expected[pin]=high
        assert Fraction(high,50000)<=magnitude,'duty exceeded the request'
    assert on_times==expected,'wrong pin, polarity or on-time'
    return on_times


class FakePi:
    def __init__(self,clock):
        self.clock=clock
        self.connected=True
        self.calls=[]
        self.failures={}
        self.state=dict.fromkeys(PINS,0)
        self.history=[]
        self.waves={}
        self.pending=()
        self.active=None
        self.next_id=0
        self.sent=[]
        self.elapsed=0
        self.max_waves=0

    def hit(self,name,*args):
        self.calls.append((name,args))
        if not self.connected:raise OSError('fake disconnected daemon')
        failure=self.failures.get(name)
        return failure(*args) if callable(failure) else failure

    def write(self,pin,value):
        result=self.hit('write',pin,value)
        if result is not None:return result
        self.state[pin]=value;self.history.append(dict(self.state))
        return 0

    def set_mode(self,pin,mode):
        result=self.hit('set_mode',pin,mode)
        return 0 if result is None else result

    def wave_tx_busy(self):
        result=self.hit('wave_tx_busy')
        return int(self.active is not None) if result is None else result

    def wave_tx_at(self):
        result=self.hit('wave_tx_at')
        return (9999 if self.active is None else self.active) if result is None else result

    def get_pigpio_version(self):
        result=self.hit('get_pigpio_version')
        return 79 if result is None else result

    def wave_tx_stop(self):
        result=self.hit('wave_tx_stop')
        if result is not None:return result
        self.active=None
        return 0

    def wave_add_new(self):
        result=self.hit('wave_add_new')
        if result is not None:return result
        self.pending=()
        return 0

    def wave_add_generic(self,pulses):
        result=self.hit('wave_add_generic',pulses)
        if result is not None:return result
        # Verify the real client's documented integer packing contract.
        for p in pulses:struct.pack('III',p.gpio_on,p.gpio_off,p.delay)
        self.pending=tuple(pulses)
        return len(pulses)

    def wave_create(self):
        result=self.hit('wave_create')
        if result is not None:return result
        wave_id=self.next_id;self.next_id+=1
        self.waves[wave_id]=self.pending
        self.max_waves=max(self.max_waves,len(self.waves))
        return wave_id

    def wave_send_once(self,wave_id):
        result=self.hit('wave_send_once',wave_id)
        if result is not None:return result
        self.active=wave_id;self.elapsed=0
        self.sent.append(self.waves[wave_id])
        self.apply(self.waves[wave_id][0])
        return len(self.waves[wave_id])+1

    def wave_delete(self,wave_id):
        result=self.hit('wave_delete',wave_id)
        if result is not None:return result
        assert wave_id!=self.active,'deleted a transmitting wave'
        self.waves.pop(wave_id)
        return 0

    def apply(self,pulse):
        for pin in PINS:
            if pulse.gpio_off & (1<<pin):self.state[pin]=0
            if pulse.gpio_on & (1<<pin):self.state[pin]=1
        self.history.append(dict(self.state))

    def advance_us(self,delta):
        self.clock.value+=delta/1_000_000
        if self.active is None:return
        pulses=self.waves[self.active]
        target=self.elapsed+delta;at=0
        for p in pulses:
            if self.elapsed < at <= target:self.apply(p)
            at+=p.delay
        self.elapsed=target
        if target>=at:self.active=None

    def stop(self):
        self.calls.append(('stop',()))
        self.connected=False


class GPIOTests(unittest.TestCase):
    def setUp(self):
        self.config=load_gpio_config(ROOT/'config/mdd3a_gpio.json')
        self.directory=tempfile.TemporaryDirectory()
        self.lock=str(Path(self.directory.name)/'motor.lock')
        self.drivers=[]

    def tearDown(self):
        for driver in self.drivers:
            driver.pi.connected=True;driver.pi.failures.clear()
            try:driver.close()
            except OSError:pass
        self.directory.cleanup()

    def driver(self,pi=None,clock=None,*,ground_balance=False):
        clock=clock or Clock();pi=pi or FakePi(clock)
        driver=MDD3AGPIO(self.config,student_present=True,ground_balance=ground_balance,
                         pi=pi,clock=clock,lock_path=self.lock)
        self.drivers.append(driver)
        return driver,pi,clock

    def test_import_does_not_load_pigpio_or_connect(self):
        run=subprocess.run([sys.executable,'-B','-c',
            "import sys; import hw.mdd3a_gpio; assert 'pigpio' not in sys.modules"],
            cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(run.returncode,0,run.stdout+run.stderr)

    def test_presence_gate_rejects_before_any_gpio_or_lock(self):
        pi=FakePi(Clock())
        for flag in (False,None,1,'YES'):
            with self.assertRaises(ValueError):
                MDD3AGPIO(self.config,student_present=flag,pi=pi,lock_path=self.lock)
        self.assertFalse(pi.calls)
        self.assertFalse(Path(self.lock).exists())

    def test_configuration_exact_pins_types_frequency_and_duplicate_keys(self):
        self.assertEqual(tuple(self.config['channels'][c][k] for c in ('m1','m2')
                               for k in ('a_bcm','b_bcm')),PINS)
        invalid=[{},dict(self.config,mode='mock_only'),dict(self.config,pin_numbering='physical')]
        for frequency in (True,0,1,3,999,25000,'1000'):
            invalid.append(dict(self.config,pwm_hz=frequency))
        cfg=deepcopy(self.config);cfg['channels']['m2']['a_bcm']=27;invalid.append(cfg)
        for cfg in invalid:
            with self.assertRaises(ValueError):validate_gpio_config(cfg)
        for frequency in (20,100,1000,20000):
            cfg=dict(self.config,pwm_hz=frequency)
            pulses,_=plan_wave(cfg,0.125,-0.333)
            audit_wave(pulses,0.125,-0.333,frequency)
        path=Path(self.directory.name)/'bad.json'
        path.write_text('{"mode":"a","mode":"b"}')
        with self.assertRaisesRegex(ValueError,'duplicate'):load_gpio_config(path)

    @patch.object(limits,'MOTOR_MAX_DUTY',0.0)
    def test_zero_cap_and_disarmed_updates_never_transmit(self):
        driver,pi,_=self.driver()
        self.assertEqual(limits.MOTOR_MAX_DUTY,0)
        with self.assertRaisesRegex(ValueError,'cap is not enabled'):
            driver.arm(student_present=True)
        driver.update(1,-1,0,sample_time_s=0,sensor_ok=True)
        self.assertFalse(pi.sent)
        self.assertTrue(driver.snapshot()['zero_command_confirmed'])
        self.assertIs(driver.snapshot()['control_ready'],False)
        self.assertFalse(driver.armed)
        for pin in PINS:
            first=pi.calls.index(('write',(pin,0)))
            mode=pi.calls.index(('set_mode',(pin,1)))
            self.assertLess(first,mode)

    def test_rational_wave_sweep_2026_cases_and_8104_on_times(self):
        checked=0
        cases=[(i/1000,-i/1000) for i in range(-1000,1001)]
        cases+=list(product((-1,-0.333,0,0.125,1),repeat=2))
        for m1,m2 in cases:
            pulses,quantized=plan_wave(self.config,m1,m2)
            audit_wave(pulses,m1,m2)
            for requested,applied in zip((m1,m2),quantized):
                self.assertLessEqual(abs(applied),abs(requested))
            checked+=4
        self.assertEqual((len(cases),checked),(2026,8104))

    @patch.object(limits,'MOTOR_MAX_DUTY',0.2)  # Memory fixture, not a physical setting.
    def test_clamp_and_actual_api_path_with_fake_daemon(self):
        driver,pi,clock=self.driver()
        driver.arm(student_present=True)
        state=driver.update(3,-0.1,0,sample_time_s=clock(),sensor_ok=True)
        self.assertEqual(state['last_limited'],(0.2,-0.1))
        self.assertEqual(state['last_quantized'],(0.2,-0.1))
        self.assertEqual(len(pi.sent),1)
        audit_wave(pi.sent[-1],0.2,-0.1)
        self.assertFalse(state['zero_command_confirmed'])

    def test_ground_balance_has_its_own_bidirectional_cap(self):
        driver,pi,clock=self.driver(ground_balance=True)
        self.assertEqual(driver.snapshot()['ground_balance_duty_cap'],.80)
        driver.arm(student_present=True)
        state=driver.update(.9,-.9,0,sample_time_s=clock(),sensor_ok=True)
        self.assertEqual(state['last_quantized'],(.80,-.80))
        audit_wave(pi.sent[-1],.80,-.80)
        self.assertTrue(driver.close()['zero_command_confirmed'])

        default,pi,clock=self.driver()
        default.arm(student_present=True)
        state=default.update(.9,-.9,0,sample_time_s=clock(),sensor_ok=True)
        self.assertEqual(state['last_quantized'],(.10,-.10))
        audit_wave(pi.sent[-1],.10,-.10)

    @patch.object(limits,'MOTOR_MAX_DUTY',1.0)
    def test_all_625_direction_transitions_clear_before_new_wave(self):
        states=list(product((-1,-0.25,0,0.5,1),repeat=2))
        checked=0
        for before,after in product(states,repeat=2):
            driver,pi,clock=self.driver();driver.arm(student_present=True)
            driver.update(*before,0,sample_time_s=clock(),sensor_ok=True)
            pi.advance_us(10100)
            driver.update(*after,0,sample_time_s=clock(),sensor_ok=True)
            pi.advance_us(100)
            for state in pi.history:
                self.assertFalse(state[27] and state[17])
                self.assertFalse(state[24] and state[23])
            for command,wave in zip((c for c in (before,after) if any(c)),pi.sent):
                audit_wave(wave,*command)
            self.assertLessEqual(pi.max_waves,1)
            driver.close();checked+=1
        self.assertEqual(checked,625)

    @patch.object(limits,'MOTOR_MAX_DUTY',0.2)
    def test_host_silence_finishes_low_without_client_callback(self):
        driver,pi,clock=self.driver();driver.arm(student_present=True)
        driver.update(0.1,-0.1,0,sample_time_s=clock(),sensor_ok=True)
        pi.advance_us(50)
        self.assertTrue(any(pi.state.values()))
        calls=len(pi.calls)
        pi.advance_us(50000)
        self.assertFalse(any(pi.state.values()))
        self.assertIsNone(pi.active)
        self.assertEqual(len(pi.calls),calls)  # No client timeout handler was called.
        with self.assertRaisesRegex(ValueError,'deadline'):
            driver.update(0.1,0.1,0,sample_time_s=clock(),sensor_ok=True)
        self.assertTrue(driver.faulted)
        self.assertEqual(len(pi.sent),1)
        with self.assertRaises(ValueError):driver.arm(student_present=True)

    @patch.object(limits,'MOTOR_MAX_DUTY',0.2)
    def test_sensor_age_future_reuse_flags_and_tilt_latch(self):
        cases=[(0.1,False,0),(0.1,1,0),(0.1,True,35.001),(0.1,True,-35.001),
               (0.05,True,0),(0.1001,True,0),(math.nan,True,0)]
        for sample,ok,angle in cases:
            driver,pi,clock=self.driver();clock.value=0.1
            driver.arm(student_present=True)
            with self.assertRaises(ValueError):
                driver.update(0.1,0.1,angle,sample_time_s=sample,sensor_ok=ok)
            self.assertTrue(driver.faulted);self.assertFalse(pi.sent)
            driver.close()
        driver,pi,clock=self.driver();driver.arm(student_present=True)
        driver.update(0.1,0.1,0,sample_time_s=clock(),sensor_ok=True)
        pi.advance_us(10000)
        with self.assertRaisesRegex(ValueError,'freshness'):
            driver.update(0.1,0.1,0,sample_time_s=0,sensor_ok=True)

    @patch.object(limits,'MOTOR_MAX_DUTY',0.2)
    def test_preparation_delay_rejects_before_wave_transmission(self):
        driver,pi,clock=self.driver();driver.arm(student_present=True)
        def delayed():clock.value+=0.06
        pi.failures['wave_create']=delayed
        with self.assertRaisesRegex(ValueError,'expired during waveform preparation'):
            driver.update(0.1,0.1,0,sample_time_s=clock(),sensor_ok=True)
        self.assertFalse(pi.sent)
        self.assertFalse(pi.waves)
        self.assertTrue(driver.faulted)

    @patch.object(limits,'MOTOR_MAX_DUTY',0.2)
    def test_api_negative_codes_and_exceptions_trip_and_zero_all_pins(self):
        for operation in ('wave_add_new','wave_add_generic','wave_create','wave_send_once'):
            driver,pi,clock=self.driver();driver.arm(student_present=True)
            pi.failures[operation]=-5
            start=len(pi.calls)
            with self.assertRaises(OSError):
                driver.update(0.1,0.1,0,sample_time_s=clock(),sensor_ok=True)
            self.assertTrue(driver.faulted)
            self.assertTrue(all(('write',(p,0)) in pi.calls[start:] for p in PINS))
            self.assertFalse(any(pi.state.values()))
            pi.failures.clear();driver.close()
        driver,pi,clock=self.driver();driver.arm(student_present=True)
        def raised(*args):raise OSError('injected transport exception')
        pi.failures['wave_add_generic']=raised
        with self.assertRaisesRegex(OSError,'injected'):
            driver.update(0.1,0.1,0,sample_time_s=clock(),sensor_ok=True)
        self.assertTrue(driver.faulted)

    @patch.object(limits,'MOTOR_MAX_DUTY',0.2)
    def test_partial_zero_failure_attempts_other_pins_and_never_claims_success(self):
        driver,pi,clock=self.driver();driver.arm(student_present=True)
        driver.update(0.1,0.1,0,sample_time_s=clock(),sensor_ok=True);pi.advance_us(50)
        pi.failures['write']=lambda pin,value:-5 if pin==27 else None
        start=len(pi.calls)
        with self.assertRaisesRegex(OSError,'not confirmed'):driver.disarm()
        self.assertEqual([args for op,args in pi.calls[start:] if op=='write'],[(p,0) for p in PINS])
        self.assertFalse(driver.zero_command_confirmed)
        self.assertTrue(driver.faulted)
        self.assertEqual(pi.state,{27:1,17:0,24:0,23:0})

    @patch.object(limits,'MOTOR_MAX_DUTY',0.2)
    def test_stop_failure_retains_finite_wave_and_reports_unconfirmed_stop(self):
        driver,pi,clock=self.driver();driver.arm(student_present=True)
        driver.update(0.1,0.1,0,sample_time_s=clock(),sensor_ok=True)
        pi.failures['wave_tx_stop']=-5
        with self.assertRaises(OSError):driver.close()
        self.assertTrue(driver.closed)
        self.assertFalse(driver.zero_command_confirmed)
        self.assertTrue(driver.faulted)
        pi.advance_us(50000)
        self.assertFalse(any(pi.state.values()))

    def test_connection_busy_wave_and_duplicate_lock_refused_without_gpio_writes(self):
        for connected,busy in ((False,0),(True,1)):
            pi=FakePi(Clock());pi.connected=connected;pi.failures['wave_tx_busy']=busy
            with self.assertRaises(OSError):
                MDD3AGPIO(self.config,student_present=True,pi=pi,lock_path=self.lock)
            self.assertFalse(any(op in ('write','set_mode') for op,args in pi.calls))
        driver,pi,clock=self.driver()
        other=FakePi(clock)
        with self.assertRaises(BlockingIOError):
            MDD3AGPIO(self.config,student_present=True,pi=other,lock_path=self.lock)
        self.assertFalse(other.calls)

    def test_lazy_local_connection_only_and_cleanup_on_failed_connect(self):
        pi=FakePi(Clock());pi.connected=False
        connect=Mock(return_value=pi)
        with patch.dict(sys.modules,{'pigpio':SimpleNamespace(pi=connect)}):
            with self.assertRaisesRegex(OSError,'not connected'):
                MDD3AGPIO(self.config,student_present=True,lock_path=self.lock)
        connect.assert_called_once_with('localhost',8888)
        self.assertIn(('stop',()),pi.calls)

    @patch.object(limits,'MOTOR_MAX_DUTY',0.2)
    def test_arm_disarm_context_exception_and_close_cleanup(self):
        driver,pi,clock=self.driver()
        with self.assertRaises(ValueError):driver.arm()
        driver.arm(student_present=True)
        with self.assertRaisesRegex(ValueError,'already armed'):driver.arm(student_present=True)
        driver.update(0.1,-0.1,0,sample_time_s=clock(),sensor_ok=True)
        driver.disarm();self.assertFalse(driver.armed)
        self.assertFalse(pi.waves)
        driver.arm(student_present=True)
        with self.assertRaisesRegex(RuntimeError,'student test exception'):
            with driver:
                driver.update(0.1,0.1,0,sample_time_s=clock(),sensor_ok=True)
                raise RuntimeError('student test exception')
        self.assertTrue(driver.closed)
        self.assertTrue(driver.zero_command_confirmed)
        self.assertFalse(pi.waves)
        with self.assertRaises(ValueError):driver.update(0,0,0,sample_time_s=clock())
        replacement,_,_=self.driver();replacement.close()

    @patch.object(limits,'MOTOR_MAX_DUTY',0.2)
    def test_broken_gate_positive_control_rejected_without_wave(self):
        for result in ((0.9,0,False),(math.nan,0,False),(0.1,0,1)):
            driver,pi,clock=self.driver();driver.arm(student_present=True)
            with patch.object(limits,'limit_motor_commands',return_value=result):
                with self.assertRaises(ValueError):
                    driver.update(0.1,0.1,0,sample_time_s=clock(),sensor_ok=True)
            self.assertFalse(pi.sent);driver.close()

    def test_independent_oracle_rejects_bad_terminal_overlap_and_polarity(self):
        pulses,_=plan_wave(self.config,1,0)
        with self.assertRaises(AssertionError):audit_wave(pulses[:-1],1,0)
        bad=list(pulses);bad[1]=Pulse((1<<27)|(1<<17),0,bad[1].delay)
        with self.assertRaisesRegex(AssertionError,'overlap'):audit_wave(bad,1,0)
        wrong,_=plan_wave(self.config,-1,0)
        with self.assertRaisesRegex(AssertionError,'wrong pin'):audit_wave(wrong,1,0)


if __name__=='__main__':unittest.main()
