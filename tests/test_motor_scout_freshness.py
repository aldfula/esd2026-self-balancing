"""Real MPU6050 read path against periodic, read-to-clear fake I2C only."""

import csv
import io
import json
from pathlib import Path
import struct
import tempfile
import time
import unittest

from hw.mdd3a_gpio import MDD3AGPIO, load_gpio_config
from src.sensing.imu_calib import load_body_pitch, load_gyro_bias
from src.sensing.mpu6050 import MPU6050
from tools.check_motor_scout import check_capture
from tools.run_motor_scout import run_trial
from test_mdd3a_gpio import Clock, FakePi, audit_wave

ROOT = Path(__file__).resolve().parents[1]


class PeriodicReadyBus:
    """Model assumptions: 10 ms generation, 1 ms byte I/O, 2.8 ms burst.

    Status latches on a new generation and clears on an INT_STATUS read.
    These durations and phase offsets are synthetic, not measured Pi timing.
    """

    def __init__(self, pi, raw, phase_us=0, freeze_after_bursts=None):
        self.pi, self.raw = pi, raw
        self.phase_us = phase_us
        self.freeze_after_bursts = freeze_after_bursts
        self.regs = {0x75: 0x68}
        self.generation = -1
        self.ready = False
        self.status_events, self.bursts = [], []

    def now_us(self):
        return round(self.pi.clock.value*1_000_000)

    def update(self):
        generation = (self.now_us()-self.phase_us)//10_000
        if generation > self.generation:
            if self.freeze_after_bursts is None or len(self.bursts) < self.freeze_after_bursts:
                self.ready = True
            self.generation = generation

    def write_byte_data(self, address, register, value):
        assert address == 0x68
        self.pi.advance_us(1000)
        if register == 0x6B and value == 0x80:
            self.regs = {0x75: 0x68}
            self.ready = False
            self.generation = (self.now_us()-self.phase_us)//10_000
        self.regs[register] = value

    def read_byte_data(self, address, register):
        assert address == 0x68
        self.pi.advance_us(1000)
        if register != 0x3A:
            return self.regs.get(register, 0)
        self.update()
        result = int(self.ready)
        self.status_events.append((self.now_us(), result))
        self.ready = False
        return result

    def read_i2c_block_data(self, address, register, length):
        assert (address, register, length) == (0x68, 0x3B, 14)
        self.update()
        self.bursts.append(self.generation)
        self.pi.advance_us(2800)
        return list(struct.pack('>7h', *self.raw))


class FreshnessTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = load_gpio_config(ROOT/'config/mdd3a_gpio.json')
        self.bias = load_gyro_bias(ROOT/'config/imu_gyro_bias.json')
        self.body = load_body_pitch(ROOT/'config/imu_body_pitch_preview.json')
        # Synthetic upright gravity vector and near-bias raw gyro values.
        self.raw = tuple(round(self.body['up_reference_sensor'][a]*16384) for a in 'xyz')
        self.raw += (0, -159, 189, -290)

    def acquire(self, *, phase_us=0, freeze_after_bursts=None, interrupt_first_wait=False):
        clock = Clock()
        pi = FakePi(clock)
        bus = PeriodicReadyBus(pi, self.raw, phase_us, freeze_after_bursts)
        stream = io.StringIO(newline='')
        drivers = []

        def factory():
            driver = MDD3AGPIO(self.config, student_present=True, pi=pi, clock=clock,
                              lock_path=str(Path(self.directory.name)/'fake.lock'))
            drivers.append(driver)
            return driver

        def sleep(delay):
            self.assertGreaterEqual(delay, 0)
            if interrupt_first_wait and len(bus.bursts) == 1 and delay < .05:
                self.assertFalse(drivers[0].armed)
                self.assertFalse(pi.sent)
                raise KeyboardInterrupt
            pi.advance_us(round(delay*1_000_000))
            time.sleep(0)

        record = run_trial(MPU6050(bus), stream, bias=self.bias, body=self.body,
            config=self.config, vbat=11.45, driver_factory=factory, confirm=None,
            clock=clock, sleep=sleep, power_sequence='cold_boot_connected',
            cold_boot_no_motion_reported=True, single_start_confirmed=True,
            countdown_notify=lambda _:None)
        self.assertTrue(drivers[0].closed)
        self.assertFalse(drivers[0].armed)
        self.assertFalse(any(pi.state.values()))
        self.assertEqual(record['stop_errors'], [])
        rows = list(csv.DictReader(io.StringIO(stream.getvalue())))
        self.assertEqual(len(rows), record['samples'])
        return record, rows, pi, bus, stream.getvalue()

    def test_real_read_rejects_consumed_status_and_accepts_next_generation(self):
        pi = FakePi(Clock())
        bus = PeriodicReadyBus(pi, self.raw)
        sensor = MPU6050(bus)
        pi.advance_us(20_000)
        sensor.read()
        with self.assertRaisesRegex(ValueError, 'no fresh DATA_RDY sample'):
            sensor.read()
        self.assertEqual(len(bus.bursts), 1)
        pi.advance_us(10_000)
        sensor.read()
        with self.assertRaisesRegex(ValueError, 'no fresh DATA_RDY sample'):
            sensor.read()
        self.assertEqual([value for _, value in bus.status_events], [1, 0, 1, 0])
        self.assertEqual(len(bus.bursts), 2)
        self.assertGreater(bus.bursts[1], bus.bursts[0])

    def test_full_scout_uses_fresh_samples_across_ten_generation_phases(self):
        for phase_us in range(0, 10_000, 1000):
            with self.subTest(phase_us=phase_us):
                record, rows, pi, bus, text = self.acquire(phase_us=phase_us)
                self.assertEqual(record['status'], 'complete', record['reason'])
                self.assertEqual((len(rows), record['control_ticks'], len(bus.bursts)), (69, 69, 70))
                self.assertGreater(record['nonzero_commands'], 0)
                self.assertTrue(all(b > a for a, b in zip(bus.bursts, bus.bursts[1:])))
                # configure() consumes the first status read; probe consumes the second.
                self.assertGreaterEqual(bus.status_events[2][0]-bus.status_events[1][0], 33_333)
                self.assertEqual(rows[0]['phase'], 'baseline')
                for wave in pi.sent:
                    self.assertEqual(audit_wave(wave, .1, 0), {27:5000, 17:0, 24:0, 23:0})
                path = Path(self.directory.name)/f'phase-{phase_us}.csv'
                path.write_text(text)
                Path(str(path)+'.json').write_text(json.dumps(record))
                checked = check_capture(path)
                self.assertEqual(checked['samples'], 69)
                self.assertEqual(checked['recomputed_fields'], 1055)
                self.assertLessEqual(checked['command_span_bound_s'], .3)

    def test_missing_generation_after_probe_stops_before_nonzero_command(self):
        record, rows, pi, bus, _ = self.acquire(freeze_after_bursts=1)
        self.assertEqual(record['status'], 'void')
        self.assertIn('no fresh DATA_RDY sample', record['reason'])
        self.assertEqual((record['samples'], record['control_ticks'], record['nonzero_commands']), (1, 0, 0))
        self.assertEqual(rows[0]['valid'], '0')
        self.assertEqual(len(bus.bursts), 1)
        self.assertFalse(pi.sent)

    def test_missing_generation_during_drive_stops_without_resume(self):
        record, rows, pi, bus, _ = self.acquire(freeze_after_bursts=35)
        self.assertEqual(record['status'], 'void')
        self.assertIn('no fresh DATA_RDY sample', record['reason'])
        self.assertGreater(record['nonzero_commands'], 0)
        self.assertEqual(len(pi.sent), record['nonzero_commands'])
        self.assertEqual(len(bus.bursts), 35)
        self.assertEqual(rows[-1]['valid'], '0')
        self.assertEqual(record['samples'], record['control_ticks']+1)
        self.assertEqual(bus.status_events[-1][1], 0)

    def test_interrupt_before_first_baseline_sample_never_arms(self):
        record, rows, pi, bus, _ = self.acquire(interrupt_first_wait=True)
        self.assertEqual(record['status'], 'void')
        self.assertEqual(record['reason'], 'interrupted by student')
        self.assertEqual(record['initial_probe']['angle_gate'], 'PASS')
        self.assertEqual(len(bus.bursts), 1)
        self.assertEqual(record['control_ticks'], 0)
        self.assertFalse(rows)
        self.assertFalse(pi.sent)
