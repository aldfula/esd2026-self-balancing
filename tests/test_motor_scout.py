"""One-scout safety checks using a fake IMU, clock and GPIO daemon exclusively."""

from copy import deepcopy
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
import unittest
from unittest.mock import patch

from hw import limits
from hw.mdd3a_gpio import MDD3AGPIO, load_gpio_config
from src.sensing.imu_calib import convert_sample, load_body_pitch, load_gyro_bias
from src.sensing.mpu6050 import REGISTERS
from tools import run_motor_scout as scout
from tools.check_motor_scout import check_capture, validate_rows
from test_mdd3a_gpio import Clock, FakePi, audit_wave

ROOT = Path(__file__).resolve().parents[1]


class Sensor:
    def __init__(self, pi, body, fault=None, fault_tick=34, angle=0):
        self.pi, self.body, self.fault = pi, body, fault
        self.reads = 0
        self.fault_tick = fault_tick
        self.angle = angle
        self.regs = {k: v for k, (_, v) in REGISTERS.items()}
        self.regs["WHO_AM_I"] = 0x68

    def configure(self, **kwargs):
        if self.fault == "settings":
            raise ValueError("injected configuration failure")
        return dict(self.regs)

    def verify_settings(self):
        return dict(self.regs)

    def read(self):
        tick = self.reads
        self.reads += 1
        self.pi.advance_us(1000)
        angle = self.angle
        if tick == self.fault_tick:
            if self.fault == "i2c":
                raise OSError("injected I2C failure")
            if self.fault == "interrupt":
                raise KeyboardInterrupt
            if self.fault == "late":
                self.pi.advance_us(60000)
            if self.fault == "tilt":
                angle = 11
        # Independent Rodrigues rotation of the recorded up vector about pitch.
        up = [self.body["up_reference_sensor"][a] for a in "xyz"]
        axis = [self.body["pitch_axis_sensor"][a] for a in "xyz"]
        cross = [axis[1]*up[2]-axis[2]*up[1], axis[2]*up[0]-axis[0]*up[2],
                 axis[0]*up[1]-axis[1]*up[0]]
        r = math.radians(-angle)
        accel = [round(16384*(a*math.cos(r)+c*math.sin(r))) for a,c in zip(up,cross)]
        return convert_sample(struct.pack(">7h", *accel, 0, -159, 189, -290))


class ScoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = load_gpio_config(ROOT/"config/mdd3a_gpio.json")
        self.bias = load_gyro_bias(ROOT/"config/imu_gyro_bias.json")
        self.body = load_body_pitch(ROOT/"config/imu_body_pitch_preview.json")
        self.lock = str(Path(self.temp.name)/"gpio.lock")

    def acquire(self, *, fault=None, angle=0, confirm=True, pi_failure=None, queue_fail=False):
        return self.acquire_with_power(fault=fault, angle=angle, confirm=confirm,
                                       pi_failure=pi_failure, queue_fail=queue_fail)

    def acquire_with_power(self, *, fault=None, angle=0, confirm=True, pi_failure=None,
                           queue_fail=False, power_sequence="isolated_setup",
                           cold_boot_no_motion_reported=False, trace=None,
                           single_start_confirmed=False, notify=None, fault_tick=34,
                           confirm_callback=None, advance_preparation=True):
        clock = Clock()
        pi = FakePi(clock)
        sensor = Sensor(pi, self.body, fault=fault, angle=angle, fault_tick=fault_tick)
        stream = io.StringIO(newline="")
        made = []
        original_configure = sensor.configure
        def configure(**kwargs):
            if trace is not None:
                trace.append("sensor_configure")
            return original_configure(**kwargs)
        sensor.configure = configure
        def factory():
            driver = MDD3AGPIO(self.config, student_present=True, pi=pi, clock=clock, lock_path=self.lock)
            made.append(driver)
            if trace is not None:
                self.assertFalse(any(pi.state.values()))
                self.assertTrue(all(("write", (pin, 0)) in pi.calls for pin in (27,17,24,23)))
                trace.append("gpio_low_ready")
            if pi_failure:
                pi.failures.update(pi_failure)
            return driver
        def sleep(delay):
            if advance_preparation or delay != 1.0:
                pi.advance_us(round(delay*1e6))
            time.sleep(0)
        def countdown(remaining):
            if notify is not None:
                notify(remaining, pi, sensor, clock)
        original = scout.CSVWriter.put
        def put(writer, row):
            if queue_fail and row["tick"] == 34:
                raise OSError("injected full logging queue")
            return original(writer, row)
        with patch.object(scout.CSVWriter, "put", put):
            record = scout.run_trial(sensor, stream, bias=self.bias, body=self.body,
                config=self.config, vbat=11.4, driver_factory=factory,
                confirm=confirm_callback if confirm_callback is not None else lambda: confirm,
                clock=clock, sleep=sleep,
                power_sequence=power_sequence,
                cold_boot_no_motion_reported=cold_boot_no_motion_reported,
                single_start_confirmed=single_start_confirmed, countdown_notify=countdown)
        rows = list(csv.DictReader(io.StringIO(stream.getvalue())))
        return record, rows, pi, sensor, made, stream.getvalue()

    def store(self, record, text):
        path = Path(self.temp.name)/"scout.csv"
        path.write_text(text)
        Path(str(path)+".json").write_text(json.dumps(record))
        return path

    def test_checker_positive_controls_detect_known_unsafe_commands_and_forged_evidence(self):
        record, rows, _, _, _, _ = self.acquire()
        active = next(i for i, row in enumerate(rows) if row["phase"] == "drive")
        for field, value in (("u_r", "0.1"), ("u_l", "0.2"),
                             ("wave_end_bound_s", "1.31"), ("command_t", "0.9"),
                             ("theta_deg", "0.5"), ("gy_corrected_dps", "999")):
            bad = deepcopy(rows); bad[active][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_rows(bad, record)
        for field, value in (("nonzero_commands", 0), ("student_arm_confirmed", False),
                             ("physical_verdict", "passed")):
            bad = deepcopy(record); bad[field] = value
            with self.assertRaises(ValueError):
                validate_rows(rows, bad)
        bad = deepcopy(record); bad["driver_end"]["zero_command_confirmed"] = False
        with self.assertRaises(ValueError):
            validate_rows(rows, bad)

    def test_full_api_path_single_burst_wave_oracle_and_external_checker(self):
        record, rows, pi, sensor, drivers, text = self.acquire()
        self.assertEqual(record["status"], "complete", record)
        self.assertEqual((len(rows), sensor.reads), (69, 70))
        result = check_capture(self.store(record, text))
        self.assertGreater(result["nonzero_commands"], 0)
        self.assertEqual(result["nonzero_commands"], len(pi.sent))
        self.assertLessEqual(result["command_span_bound_s"], .3)
        self.assertTrue(drivers[0].closed)
        self.assertFalse(any(pi.state.values()))
        self.assertEqual(result["physical_verdict"], "pending_student_observation")
        for wave in pi.sent:
            high = audit_wave(wave, .1, 0)
            self.assertEqual(high, {27: 5000, 17: 0, 24: 0, 23: 0})
        run = subprocess.run([sys.executable, "-B", "-m", "tools.check_motor_scout",
                              str(Path(self.temp.name)/"scout.csv")], cwd=ROOT,
                             text=True, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stdout+run.stderr)
        self.assertIn("PHYSICAL_MOTION_AND_STOP_PENDING_STUDENT", run.stdout)

    def test_unapproved_start_angle_or_settings_never_construct_gpio(self):
        for options in ({"angle": 6}, {"fault": "settings"}):
            record, rows, pi, _, drivers, _ = self.acquire(**options)
            self.assertEqual(record["status"], "void")
            self.assertFalse(drivers)
            self.assertFalse(pi.calls)
            self.assertFalse(rows)

    def test_declined_arm_closes_zero_without_wave(self):
        record, rows, pi, _, drivers, _ = self.acquire(confirm=False)
        self.assertEqual(record["status"], "void")
        self.assertFalse(pi.sent)
        self.assertFalse(rows)
        self.assertTrue(drivers[0].closed)

    def test_first_i2c_tilt_and_late_fault_stop_without_another_wave(self):
        for fault in ("i2c", "tilt", "late"):
            record, rows, pi, sensor, drivers, _ = self.acquire(fault=fault)
            self.assertEqual(record["status"], "void", record)
            self.assertEqual(sensor.reads, 35)
            self.assertEqual(rows[-1]["valid"], "0")
            self.assertEqual(record["i2c_err"], int(fault == "i2c"))
            self.assertEqual(len(pi.sent), record["nonzero_commands"])
            self.assertFalse(any(pi.state.values()))
            self.assertTrue(drivers[0].closed)

    def test_interrupt_or_queue_failure_stops_immediately_and_preserves_earlier_rows(self):
        for options in ({"fault": "interrupt"}, {"queue_fail": True}):
            record, rows, pi, sensor, drivers, _ = self.acquire(**options)
            self.assertEqual(record["status"], "void")
            self.assertEqual(len(rows), 34 if options.get("queue_fail") else 33)
            self.assertFalse(any(pi.state.values()))
            self.assertTrue(drivers[0].closed)

    def test_transport_or_final_stop_failure_never_claims_completion(self):
        for failures in ({"wave_send_once": -5}, {"write": lambda pin, value: -5 if pin == 27 else None}):
            record, _, _, _, drivers, _ = self.acquire(pi_failure=failures)
            self.assertEqual(record["status"], "void")
            self.assertTrue(drivers[0].closed)
        self.assertFalse(record["driver_end"]["zero_command_confirmed"])

    def test_limits_and_calibration_reject_before_any_device(self):
        for name, value in (("MOTOR_MAX_DUTY", .11), ("MOTOR_TEST_DUTY", .2),
                            ("MOTOR_TEST_MAX_SECONDS", .31), ("MOTOR_TEST_MAX_TILT_DEG", 11)):
            with patch.object(limits, name, value), self.assertRaises(ValueError):
                scout.validate_setup(self.bias, self.body, self.config)
        wrong = deepcopy(self.body); wrong["gyro_bias_dps"]["x"] += .1
        with self.assertRaises(ValueError):
            scout.validate_setup(self.bias, wrong, self.config)

    def test_import_help_presence_and_existing_file_guards_never_connect(self):
        run = subprocess.run([sys.executable, "-B", "-c",
            "import sys; import tools.run_motor_scout; assert 'pigpio' not in sys.modules; "
            "assert 'smbus2' not in sys.modules"], cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        help_run = subprocess.run([sys.executable, "-B", "-m", "tools.run_motor_scout", "--help"],
                                  cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(help_run.returncode, 0)
        path = Path(self.temp.name)/"existing.csv"
        path.write_text("preserve original")
        for flags in ([], ["--student-present"],
                      ["--student-present", "--cold-boot-connected"]):
            run = subprocess.run([sys.executable, "-B", "-m", "tools.run_motor_scout",
                "--output", str(path), "--vbat", "11.4", *flags], cwd=ROOT,
                text=True, capture_output=True)
            self.assertEqual(run.returncode, 2)
            self.assertEqual(path.read_text(), "preserve original")
            self.assertFalse(Path(str(path)+".json").exists())

    def test_timing_header_and_snapshot_positive_controls_fail_external_checker(self):
        record, rows, _, _, _, text = self.acquire()
        path = self.store(record, text)
        lines = text.splitlines()
        lines[1] = lines[1].replace(rows[0]["t"], "0.2", 1)
        path.write_text("\n".join(lines)+"\n")
        with self.assertRaisesRegex(ValueError, "integrity"):
            check_capture(path)
        path.write_text(text.replace("tick,", "t,", 1))
        with self.assertRaises(ValueError):
            check_capture(path)

    def cold_acquire(self, **kwargs):
        return self.acquire_with_power(power_sequence="cold_boot_connected",
                                       cold_boot_no_motion_reported=True, **kwargs)

    def test_cold_boot_checker_positive_controls_reject_false_isolation_or_boot_measurement(self):
        record, rows, _, _, _, _ = self.cold_acquire()
        for field, value in (("prepared_under_isolation", True),
                             ("cold_boot_no_motion_reported", False),
                             ("boot_observation_source", "software_measurement"),
                             ("boot_gpio_waveform_measured", True),
                             ("pre_program_output_limit_verified", True),
                             ("power_sequence", "isolated_setup"),
                             ("schema", "m1-single-scout-v1")):
            bad = deepcopy(record); bad[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_rows(rows, bad)
        old, old_rows, _, _, _, _ = self.acquire()
        old["power_sequence"] = "cold_boot_connected"
        with self.assertRaises(ValueError):
            validate_rows(old_rows, old)

    def test_cold_boot_full_path_preserves_legacy_2346_row_fields_and_external_checker(self):
        old, old_rows, _, _, _, _ = self.acquire()
        record, rows, pi, _, drivers, text = self.cold_acquire()
        self.assertEqual(record["status"], "complete", record)
        self.assertEqual(record["schema"], "m1-single-scout-v2")
        self.assertIs(record["prepared_under_isolation"], False)
        self.assertEqual(old["schema"], "m1-single-scout-v1")
        compared = 0
        for previous, current in zip(old_rows, rows):
            for field in scout.FIELDS:
                self.assertEqual(previous[field], current[field], field)
                compared += 1
        self.assertEqual(compared, 2346)
        path = self.store(record, text)
        result = check_capture(path)
        self.assertEqual(result["samples"], 69)
        self.assertEqual(result["physical_verdict"], "pending_student_observation")
        for wave in pi.sent:
            self.assertEqual(audit_wave(wave, .1, 0), {27:5000,17:0,24:0,23:0})
        self.assertTrue(drivers[0].closed)
        run = subprocess.run([sys.executable, "-B", "-m", "tools.check_motor_scout", str(path)],
                              cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stdout+run.stderr)

    def test_cold_boot_low_initialization_precedes_sensor_setup(self):
        cold_trace, old_trace = [], []
        self.cold_acquire(trace=cold_trace)
        self.acquire_with_power(trace=old_trace)
        self.assertEqual(cold_trace, ["gpio_low_ready", "sensor_configure"])
        self.assertEqual(old_trace, ["sensor_configure", "gpio_low_ready"])

    def test_cold_boot_unconfirmed_observation_rejected_before_any_device(self):
        for reported in (False, None, 1, "yes"):
            with self.assertRaisesRegex(ValueError, "observation"):
                self.acquire_with_power(power_sequence="cold_boot_connected",
                                        cold_boot_no_motion_reported=reported)
        with self.assertRaisesRegex(ValueError, "unknown power"):
            self.acquire_with_power(power_sequence="anything_else")

    def test_cold_boot_sensor_setup_or_start_angle_failure_closes_low(self):
        for options in ({"angle":6}, {"fault":"settings"}):
            record, rows, pi, _, drivers, _ = self.cold_acquire(**options)
            self.assertEqual(record["status"], "void")
            self.assertEqual(len(drivers), 1)
            self.assertFalse(pi.sent)
            self.assertFalse(any(pi.state.values()))
            self.assertTrue(drivers[0].closed)
            self.assertFalse(rows)

    def test_cold_boot_faults_and_declined_arm_never_resume(self):
        for options in ({"fault":"i2c"}, {"fault":"tilt"}, {"fault":"late"},
                        {"fault":"interrupt"}, {"queue_fail":True}, {"confirm":False}):
            record, _, pi, _, drivers, _ = self.cold_acquire(**options)
            self.assertEqual(record["status"], "void")
            self.assertFalse(any(pi.state.values()))
            self.assertTrue(drivers[0].closed)

    def test_cold_boot_human_gate_requires_exact_confirmation_and_discloses_limit(self):
        prompts, messages = [], []
        def answer(prompt):
            prompts.append(prompt)
            return "START_M1_ONCE"
        self.assertTrue(scout.confirm_single_start(answer, messages.append))
        self.assertIn("cannot guarantee", " ".join(messages))
        self.assertIn("wiring unchanged", " ".join(messages))
        self.assertIn("ONE M1 electrical +10%", " ".join(messages))
        self.assertEqual(len(prompts), 1)
        self.assertIn("single run", prompts[0])
        self.assertFalse(scout.confirm_single_start(lambda _: "COLD_BOOT_STILL", lambda _: None))

    def test_cold_boot_cli_declined_setup_creates_no_log_or_device(self):
        from contextlib import redirect_stdout
        path = Path(self.temp.name)/"declined.csv"
        args = ["scout", "--output", str(path), "--vbat", "11.4",
                "--student-present", "--cold-boot-connected"]
        with patch.object(sys, "argv", args), patch.object(scout, "confirm_single_start", return_value=False), \
                patch.object(scout, "MDD3AGPIO") as gpio, redirect_stdout(io.StringIO()):
            self.assertEqual(scout.main(), 1)
        gpio.assert_not_called()
        self.assertFalse(path.exists())
        self.assertFalse(Path(str(path)+".json").exists())

    def single_acquire(self, **kwargs):
        return self.cold_acquire(single_start_confirmed=True, **kwargs)

    def test_single_start_checker_positive_controls_reject_missing_preparation_or_forged_probe(self):
        record, rows, _, _, _, _ = self.single_acquire()
        for field, value in (("preparation_completed", False), ("preparation_elapsed_s", 9.99),
                             ("preparation_seconds", 0), ("start_authorization_kind", "automatic"),
                             ("schema", "m1-single-scout-v2")):
            bad = deepcopy(record); bad[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_rows(rows, bad)
        for field, value in (("angle_gate", "FAIL"), ("timing_gate", "FAIL"), ("read_convert_s", .05)):
            bad = deepcopy(record); bad["initial_probe"][field] = value
            with self.assertRaises(ValueError):
                validate_rows(rows, bad)
        bad = deepcopy(record); bad["initial_probe"]["sample"]["theta_deg"] += 1
        with self.assertRaises(ValueError):
            validate_rows(rows, bad)

    def test_single_start_full_path_uses_existing_limits_and_external_checker(self):
        from unittest.mock import Mock
        confirm = Mock(side_effect=AssertionError("second confirmation must not run"))
        record, rows, pi, _, drivers, text = self.single_acquire(confirm_callback=confirm)
        self.assertEqual(record["status"], "complete", record)
        self.assertEqual(record["schema"], "m1-single-scout-v3")
        self.assertTrue(record["preparation_completed"])
        self.assertAlmostEqual(record["preparation_elapsed_s"], 10)
        confirm.assert_not_called()
        result = check_capture(self.store(record, text))
        self.assertEqual(result["samples"], 69)
        self.assertLessEqual(result["command_span_bound_s"], .3)
        self.assertFalse(any(pi.state.values()))
        self.assertTrue(drivers[0].closed)
        for wave in pi.sent:
            self.assertEqual(audit_wave(wave, .1, 0), {27:5000,17:0,24:0,23:0})
        run = subprocess.run([sys.executable, "-B", "-m", "tools.check_motor_scout",
                              str(Path(self.temp.name)/"scout.csv")], cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stdout+run.stderr)

    def test_single_start_countdown_has_no_wave_and_no_sensor_sample_until_ready(self):
        seen = []
        def notify(remaining, pi, sensor, clock):
            seen.append((remaining, clock.value))
            self.assertFalse(pi.sent)
            self.assertFalse(any(pi.state.values()))
            self.assertEqual(sensor.reads, 0)
        record, _, _, _, _, _ = self.single_acquire(notify=notify)
        self.assertEqual(record["status"], "complete", record)
        self.assertEqual([item[0] for item in seen], list(range(10,0,-1)))
        self.assertEqual([item[1] for item in seen], list(range(10)))

    def test_single_start_probe_angle_time_and_both_failures_are_preserved_without_wave(self):
        for options, angle_gate, timing_gate in (
                ({"angle":6}, "FAIL", "PASS"),
                ({"fault":"late", "fault_tick":0}, "PASS", "FAIL"),
                ({"angle":6, "fault":"late", "fault_tick":0}, "FAIL", "FAIL")):
            record, rows, pi, _, drivers, _ = self.single_acquire(**options)
            self.assertEqual(record["status"], "void")
            self.assertFalse(pi.sent)
            self.assertFalse(rows)
            self.assertTrue(drivers[0].closed)
            probe = record["initial_probe"]
            self.assertEqual((probe["angle_gate"], probe["timing_gate"]), (angle_gate, timing_gate))
            self.assertIn("theta_deg=", record["reason"])
            self.assertIn("read_convert_ms=", record["reason"])
            self.assertEqual(record["nonzero_commands"], 0)

    def test_single_start_initial_sensor_error_never_arms(self):
        record, rows, pi, _, drivers, _ = self.single_acquire(fault="i2c", fault_tick=0)
        self.assertEqual(record["status"], "void")
        self.assertIn("I2C", record["reason"])
        self.assertFalse(pi.sent)
        self.assertFalse(rows)
        self.assertTrue(drivers[0].closed)

    def test_single_start_interrupt_during_preparation_preserves_partial_time_and_stops(self):
        def notify(remaining, *args):
            if remaining == 8:
                raise KeyboardInterrupt
        record, rows, pi, sensor, drivers, _ = self.single_acquire(notify=notify)
        self.assertEqual(record["status"], "void")
        self.assertFalse(record["preparation_completed"])
        self.assertEqual(record["preparation_elapsed_s"], 2)
        self.assertEqual(sensor.reads, 0)
        self.assertFalse(pi.sent)
        self.assertFalse(rows)
        self.assertTrue(drivers[0].closed)

    def test_single_start_unelapsed_preparation_is_rejected(self):
        record, rows, pi, sensor, drivers, _ = self.single_acquire(advance_preparation=False)
        self.assertEqual(record["status"], "void")
        self.assertIn("preparation interval", record["reason"])
        self.assertEqual(sensor.reads, 0)
        self.assertFalse(pi.sent)
        self.assertFalse(rows)
        self.assertTrue(drivers[0].closed)

    def test_single_start_later_faults_still_stop_without_resume(self):
        for options in ({"fault":"tilt"}, {"fault":"late"}, {"fault":"interrupt"}, {"queue_fail":True}):
            record, _, pi, _, drivers, _ = self.single_acquire(**options)
            self.assertEqual(record["status"], "void")
            self.assertFalse(any(pi.state.values()))
            self.assertTrue(drivers[0].closed)

    def test_single_start_invalid_authorization_is_rejected_before_setup(self):
        for flag in (1, None, "yes"):
            trace = []
            with self.assertRaisesRegex(ValueError, "authorization"):
                self.acquire_with_power(single_start_confirmed=flag, trace=trace)
            self.assertFalse(trace)
        trace = []
        with self.assertRaisesRegex(ValueError, "authorization"):
            self.acquire_with_power(single_start_confirmed=True, trace=trace)
        self.assertFalse(trace)

    def test_single_start_cli_one_authorization_with_fake_devices(self):
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        from unittest.mock import Mock, MagicMock
        path = Path(self.temp.name)/"single-cli.csv"
        clock = Clock(); pi = FakePi(clock)
        sensor = Sensor(pi, self.body)
        manager = MagicMock()
        factory = Mock(return_value=manager)
        original_run = scout.run_trial
        def run(sensor_arg, stream, **kwargs):
            def sleep(delay):
                pi.advance_us(round(delay*1e6)); time.sleep(0)
            kwargs.update(clock=clock, sleep=sleep, countdown_notify=lambda _:None)
            return original_run(sensor_arg, stream, **kwargs)
        def driver(*args, **kwargs):
            return MDD3AGPIO(self.config, student_present=True, pi=pi, clock=clock, lock_path=self.lock)
        args = ["scout", "--output", str(path), "--vbat", "11.4", "--student-present", "--cold-boot-connected"]
        with patch.object(sys, "argv", args), patch.dict(sys.modules, {"smbus2":SimpleNamespace(SMBus=factory)}), \
                patch.object(scout, "MPU6050", return_value=sensor), \
                patch.object(scout, "MDD3AGPIO", side_effect=driver), \
                patch.object(scout, "confirm_single_start", return_value=True) as gate, \
                patch.object(scout, "run_trial", side_effect=run), \
                patch('builtins.input', side_effect=AssertionError('unexpected second prompt')), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(scout.main(), 0)
        gate.assert_called_once_with()
        self.assertIn("INITIAL_THETA_DEG:", output.getvalue())
        self.assertEqual(check_capture(path)["samples"], 69)


if __name__ == "__main__":
    unittest.main()
