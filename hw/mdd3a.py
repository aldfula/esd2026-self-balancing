"""MDD3A input conversion and memory-only output rehearsal.

No GPIO library, device, daemon or real PWM backend is opened here. Positive
means input A, not robot forward. Low/Low is the datasheet's brake input state;
recording zeros does not prove that a physical motor has stopped. Timing,
watchdogs, battery protection and real direction remain unvalidated.
"""

from copy import deepcopy
import json
import math

from hw import limits


def _number(value):
    try:
        valid = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("command must be a finite number")
    return float(value)


def input_duties(signed_duty):
    """Map a normalized electrical input direction to (A duty, B duty)."""
    value = _number(signed_duty)
    if abs(value) > 1:
        raise ValueError("input duty must be within [-1, 1]")
    return (max(value, 0.0), max(-value, 0.0))


def validate_wiring(config):
    keys = {"schema", "mode", "pin_numbering", "channels", "control_ready",
            "robot_forward_verified", "battery_cutoff_verified"}
    if not isinstance(config, dict) or set(config) != keys:
        raise ValueError("unexpected wiring configuration fields")
    if (config["schema"] != "mdd3a-mock-output-v1" or
            config["mode"] != "mock_only" or config["pin_numbering"] != "BCM"):
        raise ValueError("only explicit BCM mock wiring is supported")
    for flag in ("control_ready", "robot_forward_verified", "battery_cutoff_verified"):
        if config[flag] is not False:
            raise ValueError(f"{flag} must remain false in this preview")
    channels = config["channels"]
    if not isinstance(channels, dict) or set(channels) != {"m1", "m2"}:
        raise ValueError("exactly m1 and m2 are required")
    pins = []
    for name in ("m1", "m2"):
        channel = channels[name]
        if (not isinstance(channel, dict) or
                set(channel) != {"a_bcm", "b_bcm", "student_label"}):
            raise ValueError("each channel requires A/B pins and student label")
        if not isinstance(channel["student_label"], str) or not channel["student_label"]:
            raise ValueError("student label is required")
        for key in ("a_bcm", "b_bcm"):
            pin = channel[key]
            if type(pin) is not int or not 0 <= pin <= 27:
                raise ValueError("BCM pin must be an integer in [0, 27]")
            pins.append(pin)
    if len(set(pins)) != 4:
        raise ValueError("four distinct GPIO pins are required")
    return deepcopy(config)


def load_wiring(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate wiring key: {key}")
            result[key] = value
        return result
    with open(path) as stream:
        return validate_wiring(json.load(stream, object_pairs_hook=unique))


class RecordingPWM:
    """An in-memory pin-state and ordered-write record, never a GPIO backend."""

    def __init__(self, pins):
        self.duties = dict.fromkeys(pins, 0.0)
        self.events = []

    def set_duty(self, pin, duty):
        value = _number(duty)
        if pin not in self.duties or not 0 <= value <= 1:
            raise ValueError("invalid mock GPIO write")
        self.duties[pin] = value
        self.events.append((pin, value))


class MDD3APreview:
    """Rehearse limit/stop/write ordering exclusively with RecordingPWM.

    Nonzero paths can only be exercised with a test fixture while the project's
    motor cap is zero. There is no backend argument or hardware enable option.
    An enabled request rejected by the limit gate latches a fault; intentional
    disarm is a normal stop. Recreate the preview to clear a latched fault.
    """

    def __init__(self, config):
        self._config = validate_wiring(config)
        channels = self._config["channels"]
        self.pins = tuple(channels[name][key] for name in ("m1", "m2")
                          for key in ("a_bcm", "b_bcm"))
        self.gpio = RecordingPWM(self.pins)
        self.faulted = False
        self.closed = False
        self.ticks = 0
        self._signed = (0.0, 0.0)
        self._zero_confirmed = False
        self._zero_all()

    def _zero_all(self):
        failed = []
        for pin in self.pins:
            try:
                self.gpio.set_duty(pin, 0.0)
            except Exception:
                failed.append(pin)
        self._zero_confirmed = not failed
        self._signed = None if failed else (0.0, 0.0)
        return failed

    def _report(self, stopped):
        return {"mode": "mock_only", "actuation_enabled": False,
                "control_ready": False, "config": deepcopy(self._config),
                "ticks": self.ticks, "stopped": stopped,
                "fault_latched": self.faulted,
                "mock_zero_confirmed": self._zero_confirmed,
                "signed_inputs": self._signed,
                "gpio_duties": dict(self.gpio.duties)}

    def stop(self):
        failed = self._zero_all()
        if failed:
            self.faulted = True
            raise ValueError(f"mock zero writes failed on pins {failed}")
        return self._report(True)

    def close(self):
        try:
            return self.stop()
        finally:
            self.closed = True

    def update(self, m1_request, m2_request, theta_deg, *, sensor_ok=False, enabled=False):
        if self.closed:
            raise ValueError("preview is closed")
        self.ticks += 1
        if self.faulted:
            return self.stop()
        try:
            m1, m2, theta = map(_number, (m1_request, m2_request, theta_deg))
            if type(enabled) is not bool or type(sensor_ok) is not bool:
                raise ValueError("enable and sensor flags must be booleans")
            first, second, stopped = limits.limit_motor_commands(
                m1, m2, theta, sensor_ok=sensor_ok, enabled=enabled)
            # Validate the gate before issuing any nonzero mock write.
            target = input_duties(first) + input_duties(second)
            if type(stopped) is not bool:
                raise ValueError("invalid motor gate status")
            if stopped or not enabled or not sensor_ok:
                if first != 0 or second != 0 or not stopped:
                    raise ValueError("motor gate returned a nonzero stopped command")
                if enabled:
                    self.faulted = True
                return self.stop()
            self._zero_confirmed = False
            # Clear all newly inactive inputs before enabling either channel.
            # This is ordering only; no physical dead time is specified here.
            for pin, value in zip(self.pins, target):
                if value == 0:
                    self.gpio.set_duty(pin, 0.0)
            for pin, value in zip(self.pins, target):
                if value != 0:
                    self.gpio.set_duty(pin, value)
            self._signed = (first, second)
            self._zero_confirmed = not any(target)
            return self._report(False)
        except Exception as exc:
            self.faulted = True
            failed = self._zero_all()
            raise ValueError(f"mock output fault latched: {exc}; "
                             f"zero_write_failures={failed}") from exc
