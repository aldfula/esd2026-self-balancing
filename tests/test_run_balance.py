"""Continuous balance loop PC tests: real filter/PD/driver code, fake I2C/clock/GPIO."""

import io
import json
import math
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

from hw import limits
from hw.mdd3a_gpio import MDD3AGPIO, load_gpio_config
from src.sensing.imu_calib import convert_sample, load_body_pitch, load_gyro_bias
from tools import run_balance as balance
from test_mdd3a_gpio import PINS, Clock, FakePi

ROOT = Path(__file__).resolve().parents[1]


class FakeSensor:
    """Returns a scripted (angle, rate) per read; index -> (deg, dps) or an exception.

    Models the MPU6050 100 Hz DATA_RDY flag: a read clears it, and a read less
    than one 10 ms sensor period after the previous one finds no fresh sample.
    """

    PERIOD_S = .010

    def __init__(self, pi, physical, profile, period_s=None, smplrt_div=None):
        self.pi = pi
        self.physical = physical
        self.profile = profile
        self.reads = 0
        self.last_read = None
        if period_s is not None:
            self.PERIOD_S = period_s
        self.smplrt_div = smplrt_div

    def configure(self, sleep):
        return {} if self.smplrt_div is None else {'SMPLRT_DIV': self.smplrt_div}

    def read(self):
        now = self.pi.clock.value
        if self.last_read is not None and now - self.last_read < self.PERIOD_S:
            raise ValueError('no fresh DATA_RDY sample')
        self.last_read = now
        index = self.reads
        self.reads += 1
        self.pi.advance_us(1000)
        value = self.profile(index)
        if isinstance(value, BaseException):
            raise value
        if value == 'late':
            self.pi.advance_us(60_000)
            value = (self.target, 0.)
        return self.physical(*value)


class RunBalanceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.bias = load_gyro_bias(ROOT / 'config/imu_gyro_bias.json')
        self.body = load_body_pitch(ROOT / 'config/imu_body_pitch_preview.json')
        self.wiring = load_gpio_config(ROOT / 'config/mdd3a_gpio.json')
        self.target, self.tau = balance.reference()

    def unit_sample(self, angle, rate, scale=1.):
        up = [self.body['up_reference_sensor'][a] for a in 'xyz']
        axis = [self.body['pitch_axis_sensor'][a] for a in 'xyz']
        cross = [axis[1]*up[2]-axis[2]*up[1], axis[2]*up[0]-axis[0]*up[2], axis[0]*up[1]-axis[1]*up[0]]
        radians = math.radians(-angle)
        accel = [scale*(u*math.cos(radians)+c*math.sin(radians)) for u, c in zip(up, cross)]
        gyro = [self.bias['bias_dps'][a]+x*rate for a, x in zip('xyz', axis)]
        raw = tuple(round(a*16384) for a in accel)+(0,)+tuple(round(g*131) for g in gyro)
        sample = convert_sample(struct.pack('>7h', *raw))
        for a, v in zip('xyz', accel):
            sample[f'a{a}_g'] = v
        for a, v in zip('xyz', gyro):
            sample[f'g{a}_dps'] = v
        return sample

    def run_loop(self, profile, *, kp=.015, kd=.002, seconds=1.0, stream=None,
                 min_duty=limits.BALANCE_MIN_DUTY, tau=None, ki=0., rate=30., offset=0., gate=0., kv=0.,
                 v_tau=.3, kp_far=0., knee=2., kd_far=0., sensor_div='auto', min_ramp=0.):
        clock = Clock()
        pi = FakePi(clock)
        div = balance.sensor_divider(rate) if sensor_div == 'auto' else sensor_div
        sensor = FakeSensor(pi, self.unit_sample, profile, period_s=1. / (1000. / (1 + div)),
                            smplrt_div=div)
        sensor.target = self.target
        drivers = []

        def factory():
            driver = MDD3AGPIO(self.wiring, student_present=True, ground_balance=True, pi=pi,
                               clock=clock, lock_path=str(Path(self.directory.name) / 'lock'),
                               rate_hz=rate)
            drivers.append(driver)
            return driver

        stream = stream or io.StringIO()
        record = balance.run_balance(sensor, stream, bias=self.bias, body=self.body, kp=kp, kd=kd,
            target_deg=self.target, tau_s=self.tau if tau is None else tau, vbat=11.5,
            min_duty=min_duty, ki=ki, rate_hz=rate, target_offset_deg=offset, accel_gate_g=gate,
            kv=kv, v_tau_s=v_tau, kp_far=kp_far, kp_knee_deg=knee, kd_far=kd_far, min_ramp=min_ramp,
            driver_factory=factory,
            clock=clock, sleep=lambda s: pi.advance_us(int(s*1_000_000)), notify=lambda _: None,
            max_seconds=seconds, countdown_seconds=1)
        return record, pi, drivers

    def assert_stopped(self, pi, drivers):
        self.assertEqual(len(drivers), 1)
        self.assertTrue(drivers[0].closed)
        self.assertIsNone(pi.active)
        self.assertEqual([pi.state[p] for p in PINS], [0]*len(PINS))

    def test_time_limit_runs_every_tick_with_nonzero_commands(self):
        record, pi, drivers = self.run_loop(lambda i: (self.target+3, 0.), seconds=1.0)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        self.assertEqual(record['control_ticks'], 30)
        self.assertEqual(record['nonzero_commands'], 30)
        self.assertGreater(len(pi.sent), 0)
        self.assert_stopped(pi, drivers)

    def test_tilt_beyond_limit_stops_and_zeroes(self):
        def profile(i):
            return (self.target+2, 0.) if i < 10 else (self.target+limits.BALANCE_STOP_TILT_DEG+.5, 0.)
        record, pi, drivers = self.run_loop(profile, seconds=5.0)
        self.assertEqual(record['status'], 'stopped_tilt', record['reason'])
        self.assertGreater(record['control_ticks'], 0)
        self.assertGreater(record['nonzero_commands'], 0)
        self.assertLess(record['control_ticks'], 150)
        self.assert_stopped(pi, drivers)

    def test_ctrl_c_stops_and_zeroes(self):
        def profile(i):
            return KeyboardInterrupt() if i == 20 else (self.target+2, 0.)
        record, pi, drivers = self.run_loop(profile, seconds=5.0)
        self.assertEqual(record['status'], 'stopped_by_student')
        self.assertGreater(record['nonzero_commands'], 0)
        self.assert_stopped(pi, drivers)

    def test_late_sample_voids_and_zeroes(self):
        record, pi, drivers = self.run_loop(lambda i: 'late' if i == 15 else (self.target+2, 0.), seconds=5.0)
        self.assertEqual(record['status'], 'void')
        self.assertGreater(record['nonzero_commands'], 0)
        self.assert_stopped(pi, drivers)

    def test_start_outside_gate_never_arms(self):
        record, pi, drivers = self.run_loop(lambda i: (self.target+limits.MOTOR_TEST_START_TILT_DEG+1, 0.))
        self.assertEqual(record['status'], 'void')
        self.assertIn('start angle', record['reason'])
        self.assertEqual(pi.sent, [])
        self.assertEqual(record['control_ticks'], 0)
        self.assert_stopped(pi, drivers)

    def test_command_sign_follows_tilt(self):
        forward, pi, _ = self.run_loop(lambda i: (self.target+3, 0.), seconds=.5)
        back, pi_back, _ = self.run_loop(lambda i: (self.target-3, 0.), seconds=.5)
        self.assertEqual(forward['status'], 'stopped_time')
        self.assertEqual(back['status'], 'stopped_time')
        stream = io.StringIO()
        self.run_loop(lambda i: (self.target+3, 0.), seconds=.5, stream=stream)
        rows = stream.getvalue().splitlines()
        header = rows[0].split(',')
        last = dict(zip(header, rows[-1].split(',')))
        self.assertGreater(float(last['u_l']), 0)
        self.assertEqual(last['u_l'], last['u_r'])
        stream = io.StringIO()
        self.run_loop(lambda i: (self.target-3, 0.), seconds=.5, stream=stream)
        rows = stream.getvalue().splitlines()
        last = dict(zip(header, rows[-1].split(',')))
        self.assertLess(float(last['u_l']), 0)

    def test_duty_never_exceeds_cap(self):
        # Probe upright, then min duty + a large PD request: .5 + (.05*6 + .01*30) > .8 cap.
        stream = io.StringIO()
        record, _, _ = self.run_loop(lambda i: (self.target, 0.) if i == 0 else (self.target+6, 30.),
                                     kp=limits.BALANCE_MAX_KP, kd=limits.BALANCE_MAX_KD,
                                     seconds=.5, stream=stream)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        parsed = self.rows(stream)
        self.assertGreater(max(limits.BALANCE_MIN_DUTY + float(r['u_request']) for r in parsed),
                           limits.MOTOR_GROUND_BALANCE_MAX_DUTY)
        duties = [abs(float(r['u_l'])) for r in parsed]
        self.assertAlmostEqual(max(duties), limits.MOTOR_GROUND_BALANCE_MAX_DUTY)
        self.assertLessEqual(max(duties), limits.MOTOR_GROUND_BALANCE_MAX_DUTY)

    def rows(self, stream):
        lines = stream.getvalue().splitlines()
        header = lines[0].split(',')
        return [dict(zip(header, line.split(','))) for line in lines[1:]]

    def test_compensate_deadband_minimum_sign_and_cap(self):
        low, cap, band = limits.BALANCE_MIN_DUTY, limits.MOTOR_GROUND_BALANCE_MAX_DUTY, limits.BALANCE_DEADBAND_DEG
        kp = .03
        self.assertEqual(balance.compensate(kp*band*.9, kp), 0.)
        self.assertEqual(balance.compensate(-kp*band*.9, kp), 0.)
        self.assertEqual(balance.compensate(0., kp), 0.)
        self.assertAlmostEqual(balance.compensate(kp*band*1.1, kp), low+kp*band*1.1)
        self.assertAlmostEqual(balance.compensate(.06, kp), low+.06)
        self.assertAlmostEqual(balance.compensate(-.06, kp), -(low+.06))
        self.assertEqual(balance.compensate(.9, kp), cap)
        self.assertEqual(balance.compensate(-.9, kp), -cap)
        for bad in (float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                balance.compensate(bad, kp)
        for bad_kp in (0., -.01, float('nan')):
            with self.assertRaises(ValueError):
                balance.compensate(.06, bad_kp)

    def test_selected_min_duty_is_applied_and_logged(self):
        stream = io.StringIO()
        record, _, _ = self.run_loop(lambda i: (self.target+2, 0.), seconds=.5, stream=stream, min_duty=.3)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        self.assertEqual(record['min_duty'], .3)
        for r in self.rows(stream):
            self.assertAlmostEqual(float(r['u_comp']), .3 + float(r['u_request']))
            self.assertLess(float(r['u_l']), limits.BALANCE_MIN_DUTY)
            self.assertGreaterEqual(float(r['u_l']), .3 - .001)

    def test_min_duty_above_ceiling_or_invalid_is_rejected_before_devices(self):
        called = []
        for value in (limits.BALANCE_MIN_DUTY + .01, -.01, float('nan')):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=.015, kd=.002,
                    target_deg=self.target, tau_s=self.tau, vbat=11.5, min_duty=value,
                    driver_factory=lambda: called.append(1), max_seconds=1.)
            with self.assertRaises(ValueError):
                balance.compensate(.06, .03, value)
        self.assertEqual(called, [])

    def test_tau_changes_filtered_angle_and_is_logged(self):
        # Same raw spike, two tau values: the setting must reach the filter (AGENTS.md 4-6).
        def profile(i):
            return (self.target+8, 0.) if i == 12 else (self.target+.2, 0.)
        peaks = {}
        for tau in (.1, .5):
            stream = io.StringIO()
            record, _, _ = self.run_loop(profile, seconds=1.0, stream=stream, tau=tau)
            self.assertEqual(record['status'], 'stopped_time', record['reason'])
            self.assertEqual(record['tau_s'], tau)
            peaks[tau] = max(float(r['rel_deg']) for r in self.rows(stream))
        self.assertGreater(peaks[.1], 2 * peaks[.5])

    def test_tau_out_of_range_is_rejected_before_devices(self):
        called = []
        for tau in (balance.MIN_TAU_S - .01, limits.BALANCE_MAX_TAU_S + .01, float('nan')):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=.015, kd=.002,
                    target_deg=self.target, tau_s=tau, vbat=11.5, min_duty=.3,
                    driver_factory=lambda: called.append(1), max_seconds=1.)
        self.assertEqual(called, [])

    def test_fast_rotation_near_upright_still_drives(self):
        # 1022 run: |angle| < 0.5 deg while gyro was +56..+93 dps gave zero duty.
        # Alternating +-60 dps keeps the angle near +0.2 deg but the D request large.
        def profile(i):
            return (self.target+.2, 60. if i % 2 else -60.)
        stream = io.StringIO()
        record, _, _ = self.run_loop(profile, kp=.03, kd=.001, seconds=.5, stream=stream,
                                     min_duty=.3, tau=.5)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        rows = self.rows(stream)
        self.assertTrue(all(abs(float(r['rel_deg'])) < limits.BALANCE_DEADBAND_DEG for r in rows))
        self.assertGreater(record['nonzero_commands'], 10)
        for r in rows[1:]:
            self.assertEqual(float(r['u_comp']) > 0, float(r['u_request']) > 0)

    def test_zero_ki_keeps_pd_request_unchanged(self):
        stream = io.StringIO()
        record, _, _ = self.run_loop(lambda i: (self.target+2, 5.), kp=.03, kd=.001, seconds=.5,
                                     stream=stream, min_duty=.2, tau=.5, ki=0.)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        for r in self.rows(stream):
            self.assertEqual(float(r['i_term']), 0.)
            self.assertAlmostEqual(float(r['u_request']), float(r['p_term']) + float(r['d_term']))

    def test_integral_grows_with_a_constant_tilt(self):
        stream = io.StringIO()
        record, _, _ = self.run_loop(lambda i: (self.target-2, 0.), kp=.03, kd=.001, seconds=1.,
                                     stream=stream, min_duty=.2, tau=.5, ki=.02)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        self.assertEqual(record['ki_duty_per_deg_s'], .02)
        rows = self.rows(stream)
        values = [float(r['i_term']) for r in rows]
        self.assertTrue(all(b < a for a, b in zip(values[1:], values[2:])), values)
        expected = sum(.02 * float(r['rel_deg']) * float(r['dt_s']) for r in rows)
        self.assertAlmostEqual(values[-1], expected)
        for r in rows:
            self.assertAlmostEqual(float(r['u_request']),
                                   float(r['p_term']) + float(r['d_term']) + float(r['i_term']))

    def test_integral_is_clamped(self):
        stream = io.StringIO()
        record, _, _ = self.run_loop(lambda i: (self.target+4, 0.), kp=.03, kd=.001, seconds=3.,
                                     stream=stream, min_duty=.2, tau=.5, ki=limits.BALANCE_MAX_KI)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        values = [float(r['i_term']) for r in self.rows(stream)]
        self.assertAlmostEqual(max(values), limits.BALANCE_MAX_I_DUTY)
        self.assertLessEqual(max(values), limits.BALANCE_MAX_I_DUTY)
        self.assertAlmostEqual(balance.integrate(0., limits.BALANCE_MAX_KI, -1e6, .03),
                               -limits.BALANCE_MAX_I_DUTY)

    def test_ki_out_of_range_is_rejected_before_devices(self):
        called = []
        for ki in (-.001, limits.BALANCE_MAX_KI + .001, float('nan')):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=.03, kd=.001,
                    ki=ki, target_deg=self.target, tau_s=.5, vbat=11.5, min_duty=.2,
                    driver_factory=lambda: called.append(1), max_seconds=1.)
        self.assertEqual(called, [])

    def test_fifty_hz_runs_fifty_ticks_per_second_with_a_30_ms_wave(self):
        path = Path(self.directory.name) / 'run50.csv'
        with path.open('w', newline='') as stream:
            record, pi, drivers = self.run_loop(lambda i: (self.target+2, 0.), kp=.03, kd=.001,
                                                seconds=1., stream=stream, min_duty=.2, tau=.5, rate=50.)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        self.assertEqual(record['rate_hz'], 50.)
        self.assertEqual(record['control_ticks'], 50)
        self.assertEqual(record['nonzero_commands'], 50)
        self.assertEqual(record['driver_end']['wave_window_us'], 30_000)
        self.assertEqual(sum(p.delay for p in pi.sent[-1]), 30_000)
        self.assert_stopped(pi, drivers)
        result = subprocess.run([sys.executable, '-B', 'tools/check_log.py', str(path), '--rate', '50'],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_late_sample_deadline_follows_the_rate(self):
        # One sample 15 ms late: the gap becomes 33+15 = 48 ms at 30 Hz (deadline 50 ms)
        # but 20+15 = 35 ms at 50 Hz (deadline 30 ms).
        def late(i):
            if i == 15:
                self.late_pi.advance_us(15_000)
            return (self.target+2, 0.)
        results = {}
        for rate in (30., 50.):
            original = FakeSensor.read
            def read(sensor, original=original):
                self.late_pi = sensor.pi
                return original(sensor)
            FakeSensor.read = read
            try:
                record, pi, drivers = self.run_loop(late, kp=.03, kd=.001, seconds=1., min_duty=.2,
                                                    tau=.5, rate=rate)
            finally:
                FakeSensor.read = original
            results[rate] = record['status']
            self.assert_stopped(pi, drivers)
        self.assertEqual(results, {30.: 'stopped_time', 50.: 'void'})

    def test_unsupported_rate_is_rejected_before_devices(self):
        called = []
        for rate in (40., 150., 200., float('nan')):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=.03, kd=.001,
                    target_deg=self.target, tau_s=.5, vbat=11.5, min_duty=.2, rate_hz=rate,
                    driver_factory=lambda: called.append(1), max_seconds=1.)
        self.assertEqual(called, [])

    def test_target_offset_shifts_error_and_is_logged(self):
        runs = {}
        for offset in (0., 1.):
            stream = io.StringIO()
            record, _, _ = self.run_loop(lambda i: (self.target+2, 0.), kp=.03, kd=.001, seconds=.5,
                                         stream=stream, min_duty=.2, tau=.5, rate=50., offset=offset)
            self.assertEqual(record['status'], 'stopped_time', record['reason'])
            self.assertEqual(record['reference_target_deg'], self.target)
            self.assertEqual(record['target_offset_deg'], offset)
            self.assertAlmostEqual(record['target_deg'], self.target + offset)
            runs[offset] = self.rows(stream)
        for a, b in zip(runs[0.], runs[1.]):
            self.assertAlmostEqual(float(a['rel_deg']) - float(b['rel_deg']), 1.)
            self.assertAlmostEqual(float(a['p_term']) - float(b['p_term']), .03)

    def test_tilt_stop_is_centred_on_the_shifted_target(self):
        tilt = self.target + limits.BALANCE_STOP_TILT_DEG + .5
        def profile(i):
            return (self.target, 0.) if i == 0 else (tilt, 0.)
        unshifted, _, _ = self.run_loop(profile, kp=.03, kd=.001, seconds=1., min_duty=.2, tau=.5,
                                        rate=50., offset=0.)
        shifted, pi, drivers = self.run_loop(profile, kp=.03, kd=.001, seconds=1., min_duty=.2, tau=.5,
                                             rate=50., offset=1.)
        self.assertEqual(unshifted['status'], 'stopped_tilt')
        self.assertEqual(shifted['status'], 'stopped_time', shifted['reason'])
        self.assert_stopped(pi, drivers)

    def test_target_offset_out_of_range_is_rejected_before_devices(self):
        called = []
        for offset in (limits.BALANCE_MAX_TARGET_OFFSET_DEG + .01, -limits.BALANCE_MAX_TARGET_OFFSET_DEG - .01,
                       float('nan')):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=.03, kd=.001,
                    target_deg=self.target, tau_s=.5, vbat=11.5, min_duty=.2, rate_hz=50.,
                    target_offset_deg=offset, driver_factory=lambda: called.append(1), max_seconds=1.)
        self.assertEqual(called, [])

    def test_main_passes_the_unshifted_reference(self):
        # main() adds the offset for display only; run_balance must receive the reference.
        source = Path(balance.__file__).read_text()
        self.assertIn("target_deg=reference_deg, tau_s=c['tau_s']", source)
        self.assertEqual(source.count("target_offset_deg=c['offset']"), 1)

    def test_accel_gate_off_matches_default_and_logs_magnitude(self):
        streams = {}
        for gate in (None, 0.):
            stream = io.StringIO()
            kwargs = {} if gate is None else dict(gate=gate)
            record, _, _ = self.run_loop(lambda i: (self.target+1, 5.), kp=.03, kd=.001, seconds=.5,
                                         stream=stream, min_duty=.2, tau=1., rate=50., **kwargs)
            self.assertEqual(record['status'], 'stopped_time', record['reason'])
            self.assertEqual(record['accel_gated_ticks'], 0)
            streams[gate] = self.rows(stream)
        for a, b in zip(streams[None], streams[0.]):
            self.assertEqual(a['rel_deg'], b['rel_deg'])
            self.assertEqual(a['accel_gated'], '0')
            self.assertAlmostEqual(float(a['accel_g']), 1., places=3)

    def test_accel_gate_skips_off_gravity_samples(self):
        # Ticks 10-14: a +8 deg accel angle at 1.3 g (wheel acceleration), gyro zero.
        def profile(i):
            return (self.target+8, 0., 1.3) if 10 <= i < 15 else (self.target+.2, 0.)
        peaks, gated = {}, {}
        for gate in (0., .1):
            stream = io.StringIO()
            record, pi, drivers = self.run_loop(profile, kp=.03, kd=.001, seconds=1., stream=stream,
                                                min_duty=.2, tau=1., rate=50., gate=gate)
            self.assertEqual(record['status'], 'stopped_time', record['reason'])
            self.assertEqual(record['accel_gate_g'], gate)
            rows = self.rows(stream)
            peaks[gate] = max(float(r['rel_deg']) for r in rows)
            gated[gate] = [int(r['tick']) for r in rows if r['accel_gated'] == '1']
            self.assert_stopped(pi, drivers)
        self.assertEqual(gated[0.], [])
        self.assertEqual(gated[.1], [9, 10, 11, 12, 13])
        self.assertGreater(peaks[0.], .6)
        self.assertLess(peaks[.1], .3)
        self.assertGreater(peaks[0.], 3 * peaks[.1])

    def test_gyro_only_update_is_exact_prediction(self):
        from src.sensing.complementary import ComplementaryPitch
        f = ComplementaryPitch(1., 50.)
        f.update(1., 10., None)
        self.assertAlmostEqual(f.update(30., 20., .02, accel_trusted=False), 1. + .5*(10.+20.)*.02)
        g = ComplementaryPitch(1., 50.)
        g.update(1., 10., None)
        self.assertGreater(g.update(30., 20., .02), 1. + .5*(10.+20.)*.02)
        with self.assertRaises(ValueError):
            ComplementaryPitch(1., 50.).update(1., 0., None, accel_trusted=1)

    def test_accel_gate_out_of_range_is_rejected_before_devices(self):
        called = []
        for gate in (-.01, limits.BALANCE_MAX_ACCEL_GATE_G + .01, float('nan')):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=.03, kd=.001,
                    target_deg=self.target, tau_s=1., vbat=11.5, min_duty=.2, rate_hz=50.,
                    accel_gate_g=gate, driver_factory=lambda: called.append(1), max_seconds=1.)
        self.assertEqual(called, [])

    def test_balance_stop_is_30_deg_and_scouts_keep_10(self):
        self.assertEqual(limits.BALANCE_STOP_TILT_DEG, 30.)
        self.assertEqual(limits.MOTOR_TEST_MAX_TILT_DEG, 10.)
        record, pi, drivers = self.run_loop(lambda i: (self.target, 0.) if i == 0 else (self.target+15, 0.),
                                            seconds=.5)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        self.assertEqual(record['stop_tilt_deg'], 30.)
        self.assert_stopped(pi, drivers)

    def test_raised_gain_ceilings_and_unchanged_output_limits(self):
        self.assertEqual((limits.BALANCE_MAX_KP, limits.BALANCE_MAX_KD, limits.BALANCE_MAX_KI,
                          limits.BALANCE_MAX_I_DUTY, limits.BALANCE_MAX_TAU_S,
                          limits.BALANCE_MAX_TARGET_OFFSET_DEG), (.20, .03, .20, .30, 3., 3.))
        self.assertEqual((limits.MOTOR_GROUND_BALANCE_MAX_DUTY, limits.BALANCE_STOP_TILT_DEG,
                          limits.MAX_TILT_DEG, limits.MOTOR_TEST_START_TILT_DEG), (.80, 30., 35., 5.))
        self.assertEqual(balance.validate_gains(.20, .03), (.20, .03))
        self.assertEqual(balance.validate_ki(.20), .20)
        self.assertEqual(balance.validate_tau(3.), 3.)
        self.assertEqual(balance.validate_target_offset(-3.), -3.)
        stream = io.StringIO()
        record, pi, drivers = self.run_loop(lambda i: (self.target, 0.) if i == 0 else (self.target+3, 0.),
                                            kp=.20, kd=.03, ki=.20, seconds=1., stream=stream,
                                            min_duty=.2, tau=3., rate=50.)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        duties = [abs(float(r['u_l'])) for r in self.rows(stream)]
        self.assertAlmostEqual(max(duties), limits.MOTOR_GROUND_BALANCE_MAX_DUTY)
        self.assertLessEqual(max(duties), limits.MOTOR_GROUND_BALANCE_MAX_DUTY)
        self.assert_stopped(pi, drivers)

    def test_zero_kv_matches_default_control(self):
        streams = {}
        for kv in (None, 0.):
            stream = io.StringIO()
            kwargs = {} if kv is None else dict(kv=kv)
            record, _, _ = self.run_loop(lambda i: (self.target+2, 3.), kp=.03, kd=.001, ki=.02, seconds=.5,
                                         stream=stream, min_duty=.15, tau=1., rate=50., **kwargs)
            self.assertEqual(record['status'], 'stopped_time', record['reason'])
            streams[kv] = self.rows(stream)
        for a, b in zip(streams[None], streams[0.]):
            self.assertEqual(a['u_l'], b['u_l'])
            self.assertEqual(float(b['target_shift_deg']), 0.)

    def test_forward_drive_shifts_target_back_and_raises_forward_request(self):
        runs = {}
        for kv in (0., 2.):
            stream = io.StringIO()
            record, pi, drivers = self.run_loop(lambda i: (self.target+2, 0.), kp=.03, kd=.001, seconds=1.,
                                                stream=stream, min_duty=.15, tau=1., rate=50., kv=kv, v_tau=.3)
            self.assertEqual(record['status'], 'stopped_time', record['reason'])
            self.assertEqual(record['kv_deg_per_duty'], kv)
            runs[kv] = self.rows(stream)
            self.assert_stopped(pi, drivers)
        last0, last2 = runs[0.][-1], runs[2.][-1]
        self.assertGreater(float(last2['v_est']), .1)
        self.assertLess(float(last2['target_shift_deg']), -.2)
        self.assertAlmostEqual(float(last2['target_shift_deg']), -2. * float(last2['v_est']))
        self.assertGreater(float(last2['p_term']), float(last0['p_term']))
        self.assertAlmostEqual(float(last2['p_term']) - float(last0['p_term']),
                               -.03 * float(last2['target_shift_deg']))
        self.assertEqual(float(runs[2.][0]['target_shift_deg']), 0.)
        self.assertEqual(float(runs[2.][0]['v_est']), 0.)

    def test_speed_shift_is_capped(self):
        stream = io.StringIO()
        record, _, _ = self.run_loop(lambda i: (self.target, 0.) if i == 0 else (self.target+8, 0.), kp=.05,
                                     kd=.001, seconds=2., stream=stream,
                                     min_duty=.2, tau=1., rate=50., kv=limits.BALANCE_MAX_KV_DEG, v_tau=.05)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        shifts = [float(r['target_shift_deg']) for r in self.rows(stream)]
        self.assertAlmostEqual(min(shifts), -limits.BALANCE_MAX_SPEED_TILT_DEG)
        self.assertGreaterEqual(min(shifts), -limits.BALANCE_MAX_SPEED_TILT_DEG)

    def test_speed_step_and_target_shift_math(self):
        self.assertAlmostEqual(balance.speed_step(0., .5, .02, .2), .05)
        self.assertEqual(balance.speed_step(.3, .5, 0., .2), .3)
        self.assertEqual(balance.speed_step(0., .5, 1., .2), .5)
        self.assertAlmostEqual(balance.target_shift(2., .25), -.5)
        self.assertEqual(balance.target_shift(10., -1.), limits.BALANCE_MAX_SPEED_TILT_DEG)

    def test_speed_feedback_out_of_range_is_rejected_before_devices(self):
        called = []
        low, high = limits.BALANCE_V_TAU_RANGE_S
        for kv, v_tau in ((-.1, .3), (limits.BALANCE_MAX_KV_DEG + .1, .3), (1., low - .01), (1., high + .1),
                          (float('nan'), .3)):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=.03, kd=.001,
                    target_deg=self.target, tau_s=1., vbat=11.5, min_duty=.15, rate_hz=50., kv=kv,
                    v_tau_s=v_tau, driver_factory=lambda: called.append(1), max_seconds=1.)
        self.assertEqual(called, [])

    def test_gain_schedule_math(self):
        self.assertEqual(balance.scheduled_extra(5., .03, 0., 2.), 0.)
        self.assertEqual(balance.scheduled_extra(1.5, .03, .10, 2.), 0.)
        self.assertAlmostEqual(balance.scheduled_extra(4., .03, .10, 2.), .07 * 2)
        self.assertAlmostEqual(balance.scheduled_extra(-4., .03, .10, 2.), -.07 * 2)

    def test_gain_schedule_leaves_small_tilt_unchanged_and_steepens_large_tilt(self):
        outs = {}
        for tilt in (1., 4.):
            for kp_far in (0., .10):
                stream = io.StringIO()
                record, _, _ = self.run_loop(lambda i, t=tilt: (self.target, 0.) if i == 0 else (self.target+t, 0.),
                                             kp=.03, kd=.001, seconds=.5, stream=stream, min_duty=.15, tau=.1,
                                             rate=50., kp_far=kp_far, knee=2.)
                self.assertEqual(record['status'], 'stopped_time', record['reason'])
                self.assertEqual(record['kp_far_duty_per_deg'], kp_far)
                outs[tilt, kp_far] = self.rows(stream)[-1]
        self.assertEqual(outs[1., 0.]['u_l'], outs[1., .10]['u_l'])
        self.assertEqual(float(outs[1., .10]['p_extra']), 0.)
        rel = float(outs[4., .10]['rel_deg'])
        self.assertAlmostEqual(float(outs[4., .10]['p_extra']), .07 * (rel - 2.))
        self.assertAlmostEqual(float(outs[4., .10]['p_term']) - float(outs[4., 0.]['p_term']), .07 * (rel - 2.))
        self.assertGreater(float(outs[4., .10]['u_l']), float(outs[4., 0.]['u_l']) + .1)

    def test_gain_schedule_out_of_range_is_rejected_before_devices(self):
        called = []
        low, high = limits.BALANCE_KP_KNEE_RANGE_DEG
        for kp_far, knee in ((.02, 2.), (limits.BALANCE_MAX_KP_FAR + .01, 2.), (.1, low - .1), (.1, high + 1),
                             (float('nan'), 2.)):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=.03, kd=.001,
                    target_deg=self.target, tau_s=1., vbat=11.5, min_duty=.15, rate_hz=50., kp_far=kp_far,
                    kp_knee_deg=knee, driver_factory=lambda: called.append(1), max_seconds=1.)
        self.assertEqual(called, [])

    def test_kd_far_math_ramps_in_beyond_the_knee(self):
        self.assertEqual(balance.scheduled_d_extra(5., 40., .001, 0., 2.), 0.)
        self.assertEqual(balance.scheduled_d_extra(1.9, 40., .001, .003, 2.), 0.)
        self.assertAlmostEqual(balance.scheduled_d_extra(2.5, 40., .001, .003, 2.), .5 * .002 * 40.)
        self.assertAlmostEqual(balance.scheduled_d_extra(-4., -40., .001, .003, 2.), .002 * -40.)

    def test_kd_far_leaves_small_tilt_unchanged_and_adds_damping_beyond(self):
        outs = {}
        for tilt in (1., 4.):
            for kd_far in (0., .003):
                stream = io.StringIO()
                record, _, _ = self.run_loop(lambda i, t=tilt: (self.target, 0.) if i == 0 else (self.target+t, 20.),
                                             kp=.03, kd=.001, seconds=.3, stream=stream, min_duty=.15, tau=.1,
                                             rate=50., kp_far=.10, knee=2., kd_far=kd_far)
                self.assertEqual(record['kd_far_duty_per_dps'], kd_far)
                outs[tilt, kd_far] = self.rows(stream)[3]
        self.assertEqual(outs[1., 0.]['u_l'], outs[1., .003]['u_l'])
        self.assertEqual(float(outs[1., .003]['d_extra']), 0.)
        row = outs[4., .003]
        self.assertAlmostEqual(float(row['d_extra']), .002 * float(row['gyro_dps']))
        self.assertAlmostEqual(float(row['d_term']) - float(outs[4., 0.]['d_term']), float(row['d_extra']))

    def test_kd_far_out_of_range_is_rejected_before_devices(self):
        called = []
        for kd_far in (.0005, limits.BALANCE_MAX_KD_FAR + .001, float('nan')):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=.03, kd=.001,
                    target_deg=self.target, tau_s=1., vbat=11.5, min_duty=.15, rate_hz=50., kd_far=kd_far,
                    driver_factory=lambda: called.append(1), max_seconds=1.)
        self.assertEqual(called, [])

    def test_hundred_hz_runs_with_a_15_ms_wave_and_a_200_hz_imu(self):
        path = Path(self.directory.name) / 'run100.csv'
        with path.open('w', newline='') as stream:
            record, pi, drivers = self.run_loop(lambda i: (self.target+2, 0.), kp=.03, kd=.001,
                                                seconds=1., stream=stream, min_duty=.15, tau=1., rate=100.)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        self.assertEqual(record['control_ticks'], 100)
        self.assertEqual((record['sensor_smplrt_div'], record['sensor_rate_hz']), (4, 200.))
        self.assertEqual(record['driver_end']['wave_window_us'], 15_000)
        self.assertEqual(sum(p.delay for p in pi.sent[-1]), 15_000)
        self.assert_stopped(pi, drivers)
        result = subprocess.run([sys.executable, '-B', 'tools/check_log.py', str(path), '--rate', '100'],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_hundred_hz_with_a_100_hz_imu_is_rejected(self):
        record, pi, drivers = self.run_loop(lambda i: (self.target+2, 0.), seconds=.5, rate=100., sensor_div=9)
        self.assertEqual(record['status'], 'void')
        self.assertIn('SMPLRT_DIV', record['reason'])
        self.assertEqual(pi.sent, [])

    def test_sensor_divider_by_rate_and_mpu_register_override(self):
        from src.sensing.mpu6050 import MPU6050
        self.assertEqual([balance.sensor_divider(r) for r in (30., 50., 100.)], [9, 9, 4])
        class Bus:
            def __init__(self): self.mem = {0x75: 0x68, 0x3A: 1}
            def read_byte_data(self, a, reg): return self.mem.get(reg, 0)
            def write_byte_data(self, a, reg, value): self.mem[reg] = 0 if (reg, value) == (0x6B, 0x80) else value
        for div in (9, 4):
            bus = Bus()
            regs = MPU6050(bus, smplrt_div=div).configure(sleep=lambda s: None)
            self.assertEqual(regs['SMPLRT_DIV'], div)
            self.assertEqual(bus.mem[0x19], div)
        self.assertEqual(MPU6050(Bus()).configure(sleep=lambda s: None)['SMPLRT_DIV'], 9)
        for bad in (5, 0, 9.0):
            with self.assertRaises(ValueError):
                MPU6050(Bus(), smplrt_div=bad)

    def parse(self, *argv):
        return balance.resolve_settings(balance.build_parser().parse_args(list(argv)))

    def test_best_preset_matches_the_1408_run_record(self):
        c = self.parse('--preset', 'best')
        record = json.load(open(next(ROOT.glob('logs/balance/2026-12-15-1408-*.csv.json'))))
        pairs = dict(kp='kp_duty_per_deg', kd='kd_duty_per_dps', ki='ki_duty_per_deg_s', min_duty='min_duty',
                     tau_s='tau_s', kp_far='kp_far_duty_per_deg', knee='kp_knee_deg', kd_far='kd_far_duty_per_dps',
                     kv='kv_deg_per_duty', v_tau='v_tau_s', gate='accel_gate_g', offset='target_offset_deg',
                     rate_hz='rate_hz')
        for mine, theirs in pairs.items():
            self.assertEqual(c[mine], record[theirs], mine)
        self.assertEqual(len(pairs), 13)
        self.assertEqual((c['preset'], c['seconds']), ('best', 600.))

    def test_preset_cannot_be_mixed_and_explicit_options_need_core_gains(self):
        with self.assertRaisesRegex(ValueError, 'cannot be combined'):
            self.parse('--preset', 'best', '--kp', '.04')
        with self.assertRaisesRegex(ValueError, 'missing required options'):
            self.parse('--kp', '.03', '--kd', '.001')
        c = self.parse('--kp', '.03', '--kd', '.001', '--min-duty', '.2', '--tau', '.5')
        self.assertEqual((c['ki'], c['kv'], c['kp_far'], c['rate_hz'], c['seconds']),
                         (0., 0., 0., 30., limits.BALANCE_MAX_SECONDS))

    def test_run_time_ceiling_is_600_s(self):
        self.assertEqual(limits.BALANCE_MAX_SECONDS, 600.)
        self.assertEqual(self.parse('--preset', 'best')['seconds'], 600.)
        self.assertEqual(self.parse('--kp', '.03', '--kd', '.001', '--min-duty', '.2', '--tau', '.5',
                                    '--seconds', '600')['seconds'], 600.)
        with self.assertRaises(ValueError):
            self.parse('--kp', '.03', '--kd', '.001', '--min-duty', '.2', '--tau', '.5', '--seconds', '601')

    def test_long_run_still_stops_on_tilt_and_records_max_tilt(self):
        def profile(i):
            return (self.target+.2, 0.) if i < 1200 else (self.target+limits.BALANCE_STOP_TILT_DEG+.5, 0.)
        record, pi, drivers = self.run_loop(profile, kp=.03, kd=.001, seconds=60., min_duty=.15, tau=.1, rate=50.)
        self.assertEqual(record['status'], 'stopped_tilt', record['reason'])
        self.assertGreater(record['control_ticks'], 1100)
        self.assertGreater(record['max_abs_rel_deg'], limits.BALANCE_STOP_TILT_DEG)
        self.assert_stopped(pi, drivers)

    def test_min_ramp_zero_is_the_original_step(self):
        for u in (.016, .02, .05, .3, -.04, .9):
            self.assertEqual(balance.compensate(u, .03, .15, 0.), balance.compensate(u, .03, .15))

    def test_min_ramp_adds_minimum_duty_gradually(self):
        band, low, ramp = .03 * limits.BALANCE_DEADBAND_DEG, .15, .035
        just_above = balance.compensate(band + .001, .03, low, ramp)
        self.assertLess(just_above, .03)
        self.assertGreater(just_above, band)
        self.assertAlmostEqual(balance.compensate(band + ramp / 2, .03, low, ramp), low / 2 + band + ramp / 2)
        self.assertAlmostEqual(balance.compensate(band + ramp, .03, low, ramp), low + band + ramp)
        self.assertAlmostEqual(balance.compensate(.3, .03, low, ramp), low + .3)
        self.assertAlmostEqual(balance.compensate(-(band + ramp / 2), .03, low, ramp), -(low / 2 + band + ramp / 2))
        values = [balance.compensate(band + k * .001, .03, low, ramp) for k in range(1, 80)]
        self.assertTrue(all(b > a for a, b in zip(values, values[1:])))
        self.assertEqual(balance.compensate(.9, .03, low, ramp), limits.MOTOR_GROUND_BALANCE_MAX_DUTY)

    def test_min_ramp_is_logged_and_bounded(self):
        stream = io.StringIO()
        record, _, _ = self.run_loop(lambda i: (self.target+.8, 0.), kp=.03, kd=.001, seconds=.3, stream=stream,
                                     min_duty=.15, tau=.1, rate=50., min_ramp=.035)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        self.assertEqual(record['min_ramp'], .035)
        duty = float(self.rows(stream)[-1]['u_l'])
        self.assertGreater(duty, 0)
        self.assertLess(duty, .15)
        called = []
        for bad in (-.01, limits.BALANCE_MAX_MIN_RAMP + .01, float('nan')):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=.03, kd=.001,
                    target_deg=self.target, tau_s=1., vbat=11.5, min_duty=.15, rate_hz=50., min_ramp=bad,
                    driver_factory=lambda: called.append(1), max_seconds=1.)
        self.assertEqual(called, [])
        self.assertEqual(self.parse('--preset', 'best')['min_ramp'], 0.)

    def test_inside_deadband_sends_no_motion(self):
        record, pi, drivers = self.run_loop(lambda i: (self.target+limits.BALANCE_DEADBAND_DEG*.4, 0.),
                                            seconds=.5)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        self.assertEqual(record['control_ticks'], 15)
        self.assertEqual(record['nonzero_commands'], 0)
        self.assertEqual(pi.sent, [])
        self.assert_stopped(pi, drivers)

    def test_outside_deadband_applies_at_least_min_duty(self):
        stream = io.StringIO()
        record, _, _ = self.run_loop(lambda i: (self.target+2, 0.), seconds=.5, stream=stream)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        parsed = self.rows(stream)
        duties = [float(r['u_l']) for r in parsed]
        self.assertTrue(all(limits.BALANCE_MIN_DUTY - .001 <= d <= limits.MOTOR_GROUND_BALANCE_MAX_DUTY
                            for d in duties), duties)
        self.assertTrue(all(abs(float(r['u_comp']) - (limits.BALANCE_MIN_DUTY + float(r['u_request']))) < 1e-9
                            for r in parsed))

    def test_raw_accelerometer_spike_alone_does_not_stop(self):
        # 0945/1003 runs: wheel acceleration moved the accel angle ~10 deg in one tick
        # while the gyro stayed near zero. A one-tick raw +15 deg spike must not stop.
        def profile(i):
            return (self.target+limits.BALANCE_STOP_TILT_DEG+.5, 0.) if i == 12 else (self.target+.2, 0.)
        stream = io.StringIO()
        record, pi, drivers = self.run_loop(profile, seconds=1.0, stream=stream)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        spike = [r for r in self.rows(stream) if r['tick'] == '11'][0]
        self.assertGreater(float(spike['theta_deg']) - self.target, limits.BALANCE_STOP_TILT_DEG)
        self.assertLess(abs(float(spike['rel_deg'])), limits.BALANCE_STOP_TILT_DEG)
        self.assert_stopped(pi, drivers)

    def test_raw_beyond_final_cutoff_still_zeroes_through_driver(self):
        # Driver-side MAX_TILT_DEG gate on the raw angle stays as the final cutoff.
        def profile(i):
            return (limits.MAX_TILT_DEG+5, 0.) if i == 12 else (self.target+.2, 0.)
        record, pi, drivers = self.run_loop(profile, seconds=1.0)
        self.assertEqual(record['status'], 'void')
        self.assertIn('limit gate', record['reason'])
        self.assert_stopped(pi, drivers)

    def test_tilt_stop_reason_names_raw_and_filtered(self):
        def profile(i):
            return (self.target+2, 0.) if i < 10 else (self.target+limits.BALANCE_STOP_TILT_DEG+.5, 0.)
        record, _, _ = self.run_loop(profile, seconds=5.0)
        self.assertIn('raw +', record['reason'])
        self.assertIn('filtered', record['reason'])

    def test_gain_and_time_caps_rejected_before_devices(self):
        called = []
        for kp, kd, seconds in ((limits.BALANCE_MAX_KP*1.01, 0., 1.), (0., 0., 1.),
                                (.01, limits.BALANCE_MAX_KD*1.01, 1.), (.01, -.001, 1.),
                                (.01, 0., limits.BALANCE_MAX_SECONDS+1), (float('nan'), 0., 1.)):
            with self.assertRaises(ValueError):
                balance.run_balance(None, io.StringIO(), bias=self.bias, body=self.body, kp=kp, kd=kd,
                    target_deg=self.target, tau_s=self.tau, vbat=11.5, min_duty=.3,
                    driver_factory=lambda: called.append(1), max_seconds=seconds)
        self.assertEqual(called, [])

    def test_time_limited_log_passes_check_log(self):
        path = Path(self.directory.name) / 'run.csv'
        with path.open('w', newline='') as stream:
            record, _, _ = self.run_loop(lambda i: (self.target+1, 0.), seconds=2.0, stream=stream)
        self.assertEqual(record['status'], 'stopped_time')
        result = subprocess.run([sys.executable, '-B', 'tools/check_log.py', str(path), '--rate', '30'],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_first_tick_waits_for_a_fresh_sensor_sample(self):
        record, _, _ = self.run_loop(lambda i: (self.target+.2, 0.), seconds=.5)
        self.assertEqual(record['status'], 'stopped_time', record['reason'])
        self.assertEqual(record['control_ticks'], 15)

    def test_fake_sensor_rejects_back_to_back_reads(self):
        sensor = FakeSensor(FakePi(Clock()), self.unit_sample, lambda i: (self.target, 0.))
        sensor.read()
        with self.assertRaisesRegex(ValueError, 'DATA_RDY'):
            sensor.read()

    def test_import_and_help_are_inert(self):
        result = subprocess.run([sys.executable, '-B', '-c',
            "import sys, tools.run_balance; assert 'pigpio' not in sys.modules and 'smbus2' not in sys.modules"],
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = subprocess.run([sys.executable, '-B', '-m', 'tools.run_balance', '--help'],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
