"""Memory-only MDD3A tests; no GPIO device, daemon or motor is accessed."""

from copy import deepcopy
from itertools import product
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hw import limits
from hw.mdd3a import MDD3APreview, input_duties, load_wiring, validate_wiring

CONFIG = Path(__file__).resolve().parents[1]/"config/mdd3a_mock_output.json"
PINS = (27, 17, 24, 23)  # Student's A/B wiring, independently specified.
# Explicit Table-3 expectations, not the converter under test.
TRUTH = {-1.0: (0.0, 1.0), -0.25: (0.0, 0.25), 0.0: (0.0, 0.0),
         0.5: (0.5, 0.0), 1.0: (1.0, 0.0)}


def audit_writes(events):
    """Reconstruct every intermediate pin state, including channel reversals."""
    state = dict.fromkeys(PINS, 0.0)
    for pin, value in events:
        assert pin in state and 0 <= value <= 1, "unexpected GPIO write"
        state[pin] = value
        assert not (state[27] and state[17]), "M1 inputs overlap"
        assert not (state[24] and state[23]), "M2 inputs overlap"
    return state


def assert_expected(test, state, first, second):
    test.assertEqual(tuple(state[pin] for pin in PINS), TRUTH[first] + TRUTH[second])


class MDD3ATests(unittest.TestCase):
    def setUp(self):
        self.config = load_wiring(CONFIG)

    def preview(self):
        return MDD3APreview(self.config)

    def test_actual_config_pin_labels_and_snapshot_isolation(self):
        preview = self.preview()
        self.assertEqual(preview.pins, PINS)
        self.assertEqual(self.config["channels"]["m1"]["student_label"], "left_from_front")
        self.assertEqual(self.config["channels"]["m2"]["student_label"], "right_from_front")
        self.assertEqual(preview.gpio.events, [(pin, 0.0) for pin in PINS])
        self.config["channels"]["m1"]["a_bcm"] = 22
        report = preview.stop()
        self.assertEqual(report["config"]["channels"]["m1"]["a_bcm"], 27)
        report["gpio_duties"][27] = 1
        report["config"]["mode"] = "live"
        later = preview.stop()
        self.assertEqual(later["mode"], "mock_only")
        self.assertEqual(later["gpio_duties"][27], 0)
        self.assertIs(later["actuation_enabled"], False)
        self.assertIs(later["control_ready"], False)

    def test_electrical_truth_table_and_invalid_converter_inputs(self):
        for command, expected in TRUTH.items():
            self.assertEqual(input_duties(command), expected)
        for bad in (1.001, -1.001, True, False, None, "0.1", math.nan,
                    math.inf, -math.inf, 10**1000):
            with self.assertRaises(ValueError):
                input_duties(bad)

    @patch.object(limits, "MOTOR_MAX_DUTY", 0.0)
    def test_zero_cap_and_defaults_never_record_nonzero(self):
        self.assertEqual(limits.MOTOR_MAX_DUTY, 0)
        preview = self.preview()
        gate = limits.limit_motor_commands
        with patch.object(limits, "limit_motor_commands", wraps=gate) as checked:
            preview.update(0.9, -0.9, 0)
            preview.update(-0.9, 0.9, 0, sensor_ok=True, enabled=False)
            report = preview.update(0.9, -0.9, 0, sensor_ok=True, enabled=True)
        self.assertEqual(checked.call_count, 3)
        self.assertEqual(report["ticks"], 3)
        self.assertTrue(report["fault_latched"])
        self.assertTrue(report["mock_zero_confirmed"])
        self.assertTrue(all(duty == 0 for _, duty in preview.gpio.events))

    @patch.object(limits, "MOTOR_MAX_DUTY", 1.0)  # Mock fixture, never a hardware setting.
    def test_all_625_transitions_and_5000_expected_pin_fields(self):
        states = list(product(TRUTH, repeat=2))
        compared = 0
        nonzero_writes = 0
        for before, after in product(states, repeat=2):
            preview = self.preview()
            for command in (before, after):
                report = preview.update(*command, 0, sensor_ok=True, enabled=True)
                self.assertFalse(report["stopped"])
                assert_expected(self, report["gpio_duties"], *command)
                compared += 4
            self.assertEqual(audit_writes(preview.gpio.events), report["gpio_duties"])
            nonzero_writes += sum(duty != 0 for _, duty in preview.gpio.events)
        self.assertEqual(compared, 5000)
        self.assertGreater(nonzero_writes, 0)

    @patch.object(limits, "MOTOR_MAX_DUTY", 1.0)
    def test_reverse_clears_old_active_inputs_before_new_ones(self):
        preview = self.preview()
        preview.update(0.5, -0.25, 0, sensor_ok=True, enabled=True)
        start = len(preview.gpio.events)
        report = preview.update(-0.25, 0.5, 0, sensor_ok=True, enabled=True)
        self.assertEqual(preview.gpio.events[start:],
                         [(27, 0), (23, 0), (17, 0.25), (24, 0.5)])
        self.assertEqual(audit_writes(preview.gpio.events), report["gpio_duties"])

    @patch.object(limits, "MOTOR_MAX_DUTY", 0.2)
    def test_gate_clamps_each_channel_before_conversion(self):
        preview = self.preview()
        result = preview.update(3, -2, 0, sensor_ok=True, enabled=True)
        self.assertEqual(result["signed_inputs"], (0.2, -0.2))
        self.assertEqual(result["gpio_duties"], {27: 0.2, 17: 0, 24: 0, 23: 0.2})

    @patch.object(limits, "MOTOR_MAX_DUTY", 0.2)
    def test_explicit_stop_and_disarm_are_normal_stops(self):
        preview = self.preview()
        preview.update(0.1, -0.1, 0, sensor_ok=True, enabled=True)
        for action in (lambda: preview.stop(),
                       lambda: preview.update(0.1, -0.1, 0, sensor_ok=True)):
            report = action()
            self.assertTrue(report["stopped"])
            self.assertFalse(report["fault_latched"])
            self.assertTrue(report["mock_zero_confirmed"])
            self.assertEqual(tuple(report["gpio_duties"].values()), (0, 0, 0, 0))
            # Resume only after an explicit enabled=True in the mock fixture.
            self.assertFalse(preview.update(0.1, -0.1, 0, sensor_ok=True, enabled=True)["stopped"])

    @patch.object(limits, "MOTOR_MAX_DUTY", 0.2)
    def test_sensor_fault_and_fall_latch_and_never_auto_resume(self):
        for angle, ok in ((0, False), (35.001, True), (-35.001, True)):
            preview = self.preview()
            preview.update(0.1, 0.1, 0, sensor_ok=True, enabled=True)
            stopped = preview.update(0.1, 0.1, angle, sensor_ok=ok, enabled=True)
            self.assertTrue(stopped["fault_latched"])
            self.assertTrue(stopped["mock_zero_confirmed"])
            start = len(preview.gpio.events)
            restored = preview.update(0.1, 0.1, 0, sensor_ok=True, enabled=True)
            self.assertTrue(restored["stopped"])
            self.assertTrue(restored["fault_latched"])
            self.assertTrue(all(duty == 0 for _, duty in preview.gpio.events[start:]))
        for angle in (-35, 35):
            self.assertFalse(self.preview().update(0.1, 0.1, angle,
                             sensor_ok=True, enabled=True)["stopped"])

    @patch.object(limits, "MOTOR_MAX_DUTY", 0.2)
    def test_malformed_requests_and_flags_zero_and_latch(self):
        bad_values = (None, "1", True, math.nan, math.inf, -math.inf, 10**1000)
        cases = []
        for value in bad_values:
            cases.extend(((value, 0.1, 0, True, True),
                          (0.1, value, 0, True, True),
                          (0.1, 0.1, value, True, True)))
        for value in (1, 0, "false", None):
            cases.extend(((0.1, 0.1, 0, value, True), (0.1, 0.1, 0, True, value)))
        for first, second, angle, sensor, enabled in cases:
            preview = self.preview()
            preview.update(0.1, 0.1, 0, sensor_ok=True, enabled=True)
            with self.assertRaises(ValueError):
                preview.update(first, second, angle, sensor_ok=sensor, enabled=enabled)
            self.assertTrue(preview.faulted)
            self.assertEqual(preview.gpio.duties, dict.fromkeys(PINS, 0))
            self.assertTrue(preview.update(0.1, 0.1, 0, sensor_ok=True, enabled=True)["stopped"])

    def test_broken_gate_positive_controls_fail_before_nonzero_writes(self):
        for broken in ((0.1, 0, True), (0.1, 0, False),
                       (math.nan, 0, False), (0, 0, 1), (2, 0, False)):
            preview = self.preview()
            with patch.object(limits, "limit_motor_commands", return_value=broken):
                with self.assertRaises(ValueError):
                    preview.update(0.1, 0.1, 0)
            self.assertTrue(preview.faulted)
            self.assertTrue(all(duty == 0 for _, duty in preview.gpio.events))

    @patch.object(limits, "MOTOR_MAX_DUTY", 0.2)
    def test_nonzero_write_exception_attempts_all_four_zero_writes(self):
        preview = self.preview()
        original = preview.gpio.set_duty
        attempted = []
        def failing(pin, duty):
            attempted.append((pin, duty))
            if duty:
                raise OSError("injected mock write failure")
            return original(pin, duty)
        with patch.object(preview.gpio, "set_duty", side_effect=failing):
            with self.assertRaisesRegex(ValueError, "fault latched"):
                preview.update(0.1, 0.1, 0, sensor_ok=True, enabled=True)
        self.assertEqual(attempted[-4:], [(pin, 0) for pin in PINS])
        self.assertEqual(preview.gpio.duties, dict.fromkeys(PINS, 0))
        self.assertTrue(preview.faulted)

    @patch.object(limits, "MOTOR_MAX_DUTY", 0.2)
    def test_persistent_zero_failure_does_not_skip_other_pins_or_claim_stop(self):
        preview = self.preview()
        preview.update(0.1, 0.1, 0, sensor_ok=True, enabled=True)
        original = preview.gpio.set_duty
        attempted = []
        def failing(pin, duty):
            attempted.append((pin, duty))
            if pin == 27:
                raise OSError("injected stuck output")
            return original(pin, duty)
        with patch.object(preview.gpio, "set_duty", side_effect=failing):
            with self.assertRaisesRegex(ValueError, "failed on pins \\[27\\]"):
                preview.stop()
            self.assertEqual(attempted, [(pin, 0) for pin in PINS])
            self.assertEqual(preview.gpio.duties, {27: 0.1, 17: 0, 24: 0, 23: 0})
            self.assertFalse(preview._zero_confirmed)
            with self.assertRaises(ValueError):
                preview.update(0.1, 0.1, 0, sensor_ok=True, enabled=True)
        self.assertTrue(preview.faulted)
        self.assertTrue(all(duty == 0 for _, duty in attempted))

    @patch.object(limits, "MOTOR_MAX_DUTY", 0.2)
    def test_close_clears_inputs_and_rejects_further_updates(self):
        preview = self.preview()
        preview.update(0.1, -0.1, 0, sensor_ok=True, enabled=True)
        self.assertTrue(preview.close()["mock_zero_confirmed"])
        start = len(preview.gpio.events)
        with self.assertRaisesRegex(ValueError, "closed"):
            preview.update(0.1, 0.1, 0, sensor_ok=True, enabled=True)
        self.assertEqual(len(preview.gpio.events), start)

    @patch.object(limits, "MOTOR_MAX_DUTY", 1.0)
    def test_independent_audits_detect_overlap_and_swapped_pin_positive_controls(self):
        with self.assertRaisesRegex(AssertionError, "M1 inputs overlap"):
            audit_writes([(27, 0.5), (17, 0.5)])
        preview = self.preview()
        preview.pins = (17, 27, 24, 23)  # Deliberate corruption; no configuration rewrite.
        report = preview.update(0.5, 0, 0, sensor_ok=True, enabled=True)
        with self.assertRaises(AssertionError):
            assert_expected(self, report["gpio_duties"], 0.5, 0)

    def test_invalid_wiring_and_duplicate_json_rejected(self):
        invalid = [{}, [], dict(self.config, mode="live"),
                   dict(self.config, pin_numbering="physical"),
                   dict(self.config, control_ready=True),
                   dict(self.config, robot_forward_verified=True),
                   dict(self.config, battery_cutoff_verified=True),
                   dict(self.config, extra="ignored"),
                   dict(self.config, channels={"m1": {}})]
        for bad in (True, -1, 28, "27", 17):
            config = deepcopy(self.config)
            config["channels"]["m1"]["a_bcm"] = bad
            invalid.append(config)
        for config in invalid:
            with self.assertRaises(ValueError):
                validate_wiring(config)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"bad.json"
            path.write_text('{"mode":"mock_only","mode":"live"}')
            with self.assertRaisesRegex(ValueError, "duplicate"):
                load_wiring(path)
            config = deepcopy(self.config)
            config["channels"]["m1"] = {"a_bcm": 27, "b_bcm": 17, "b_bcm_ignored": 18,
                                         "student_label": "left"}
            path.write_text(json.dumps(config))
            with self.assertRaises(ValueError):
                load_wiring(path)


if __name__ == "__main__":
    unittest.main()
