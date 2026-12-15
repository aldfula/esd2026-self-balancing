"""Relative pitch fusion for offline analysis; no sensor or actuator access."""

import math

from .mpu6050 import SAMPLE_RATE_HZ


def finite_number(value, name):
    try:
        valid = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def wrap_degrees(value):
    return (value + 180.0) % 360.0 - 180.0


class ComplementaryPitch:
    """Use actual sample spacing and latch faults until explicitly recreated."""

    def __init__(self, tau_s, rate_hz=SAMPLE_RATE_HZ):
        self.tau_s = finite_number(tau_s, "tau_s")
        rate = finite_number(rate_hz, "rate_hz")
        if self.tau_s <= 0 or rate <= 0:
            raise ValueError("tau_s and rate_hz must be positive")
        self.max_dt_s = 1.5 / rate
        if not math.isfinite(self.max_dt_s):
            raise ValueError("unrepresentable sample period")
        self.angle_deg = None
        self.previous_rate_dps = None
        self.alpha = None
        self.faulted = False

    def update(self, accel_deg, gyro_dps, dt_s, *, sensor_ok=True, accel_trusted=True):
        """accel_trusted=False skips the accelerometer correction for this sample."""
        if self.faulted:
            raise ValueError("pitch filter fault is latched")
        try:
            if sensor_ok is not True:
                raise ValueError("invalid sensor sample")
            if type(accel_trusted) is not bool:
                raise ValueError("accel_trusted must be a bool")
            accel = finite_number(accel_deg, "accel_deg")
            rate = finite_number(gyro_dps, "gyro_dps")
            if abs(accel) > 180:
                raise ValueError("accelerometer angle outside atan2 range")
            if self.angle_deg is None:
                if dt_s is not None:
                    raise ValueError("first sample requires dt_s=None")
                angle = wrap_degrees(accel)
                alpha = None
            else:
                dt = finite_number(dt_s, "dt_s")
                if not 0 < dt < self.max_dt_s:
                    raise ValueError("invalid or late sample interval")
                alpha = self.tau_s / (self.tau_s + dt)
                if not 0 < alpha < 1:
                    raise ValueError("unrepresentable filter coefficient")
                predicted = self.angle_deg + 0.5 * (self.previous_rate_dps + rate) * dt
                if not math.isfinite(predicted):
                    raise ValueError("nonfinite pitch prediction")
                if accel_trusted:
                    innovation = wrap_degrees(accel - predicted)
                    angle = wrap_degrees(predicted + (1.0 - alpha) * innovation)
                else:
                    angle = wrap_degrees(predicted)
            self.angle_deg = angle
            self.previous_rate_dps = rate
            self.alpha = alpha
            return angle
        except (ValueError, OverflowError, TypeError) as exc:
            self.faulted = True
            raise ValueError(str(exc)) from exc
