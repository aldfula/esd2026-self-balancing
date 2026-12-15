"""Limits for the two-wheel DC-motor robot (AGENTS.md sections 3 and 8).

Pure calculations only: the motor driver must apply the returned commands.
Signed duty is normalized to [-1, 1]; hardware wiring determines direction.
Changes to limits require student approval and a documented hardware test.
"""

import math

# Source: AGENTS.md section 8-B. This is a cutoff, not an operating target.
MAX_TILT_DEG = 35.0

# Student-approved ceiling for the first supervised, wheels-clear M1 scout.
# This is an exploratory ceiling, not a measured motor or balancing limit.
MOTOR_MAX_DUTY = 0.10
MOTOR_TEST_DUTY = 0.10
MOTOR_TEST_MAX_SECONDS = 0.30
MOTOR_TEST_START_TILT_DEG = 5.0
MOTOR_TEST_MAX_TILT_DEG = 10.0
MOTOR_GROUND_RELEASE_TILT_DEG = 2.0
MOTOR_GROUND_RELEASE_WAIT_S = 2.0
MOTOR_GROUND_BALANCE_MAX_DUTY = 0.80
MOTOR_GROUND_BALANCE_MAX_SECONDS = 2.0
MOTOR_GROUND_BALANCE_RECOVERY_S = 0.30
MOTOR_GROUND_BALANCE_UPRIGHT_HOLD_S = 0.30
MOTOR_GROUND_BALANCE_DISTURBANCE_MARGIN_S = 0.50

# Student-approved 2026-12-15 09:23 for the supervised continuous balance loop
# (tools/run_balance.py). Run-time and gain ceilings only; the duty cap stays
# MOTOR_GROUND_BALANCE_MAX_DUTY and the tilt stop stays MOTOR_TEST_MAX_TILT_DEG.
# 2026-12-15 14:27 student-approved raise for long demo runs: 30 -> 600 s.
BALANCE_MAX_SECONDS = 600.0
# 2026-12-15 13:04 student-approved raise for gain exploration: Kp 0.05 -> 0.20,
# Kd 0.01 -> 0.03. Output stays bounded by MOTOR_GROUND_BALANCE_MAX_DUTY.
BALANCE_MAX_KP = 0.20
BALANCE_MAX_KD = 0.03
# Student-approved 2026-12-15 09:39: ground-balance duty cap raised 0.60 -> 0.80
# above. Minimum moving duty 0.50 is a student-provided value, not yet measured.
# Outside the deadband a nonzero PD request becomes sign(u) * (min + |u|).
# 2026-12-15: min is now chosen per run (--min-duty); this value is its ceiling.
BALANCE_MIN_DUTY = 0.50
# 2026-12-15: the deadband applies to the PD request, |u| < Kp * this value,
# not to the angle alone, so fast rotation through upright still drives.
BALANCE_DEADBAND_DEG = 0.5
# Student-approved 2026-12-15 14:48: optional minimum-duty ramp (--min-ramp). The
# minimum duty grows linearly from 0 at the deadband edge to its full value over
# this much extra |PD| request; 0 keeps the original step.
BALANCE_MAX_MIN_RAMP = 0.20
# Student-approved 2026-12-15 10:12: complementary filter time constant for the
# balance loop is chosen per run (--tau) in [0.1, BALANCE_MAX_TAU_S] seconds.
# 2026-12-15 13:04 student-approved raise: tau ceiling 1.0 -> 3.0 s.
BALANCE_MAX_TAU_S = 3.0
# Student-approved 2026-12-15 10:47: optional integral term for the balance loop.
# Ki ceiling, and the integral's duty contribution is clamped to +-BALANCE_MAX_I_DUTY.
# 2026-12-15 13:04 student-approved raise: Ki 0.05 -> 0.20, integral share 0.10 -> 0.30.
BALANCE_MAX_KI = 0.20
BALANCE_MAX_I_DUTY = 0.30
# Student-approved 2026-12-15 11:03: the balance loop may run at 30 or 50 Hz
# (--rate). The motor driver's finite wave window and deadline follow the rate
# (1.5 periods: 50 ms at 30 Hz, 30 ms at 50 Hz). The IMU stays at 100 Hz.
BALANCE_RATES_HZ = (30.0, 50.0, 100.0)
BALANCE_MAX_RATE_HZ = 100.0
# 2026-12-15 14:06 student-approved: 100 Hz added (wave window 15 ms). In 100 Hz
# mode the balance loop sets the IMU to 200 Hz (SMPLRT_DIV=4); other tools keep 100 Hz.
# Student-approved 2026-12-15 11:51: the balance target may be shifted from the
# supported-pose reference (+4.089 deg) by --target-offset within +-this value.
# The start gate and the tilt stop are centred on the shifted target.
# 2026-12-15 13:04 student-approved raise: target offset +-2.0 -> +-3.0 deg.
BALANCE_MAX_TARGET_OFFSET_DEG = 3.0
# Student-approved 2026-12-15 12:13: optional accelerometer magnitude gate for
# the balance loop (--accel-gate). When | |a| - 1 g | exceeds the gate the
# complementary filter skips the accelerometer correction for that sample.
BALANCE_MAX_ACCEL_GATE_G = 0.5
# Student-decided 2026-12-15 12:21: the balance loop stops on filtered tilt beyond
# +-BALANCE_STOP_TILT_DEG from its target (was MOTOR_TEST_MAX_TILT_DEG = 10).
# Scouts keep MOTOR_TEST_MAX_TILT_DEG; the driver's raw MAX_TILT_DEG cutoff stays.
BALANCE_STOP_TILT_DEG = 30.0
# Student-approved 2026-12-15 13:31: command-based speed feedback (no encoders).
# v_est is the applied duty low-passed with time constant --v-tau; the target tilt
# moves by -Kv * v_est, limited to +-BALANCE_MAX_SPEED_TILT_DEG.
BALANCE_MAX_KV_DEG = 10.0
BALANCE_MAX_SPEED_TILT_DEG = 3.0
BALANCE_V_TAU_RANGE_S = (0.05, 2.0)
# Student-approved 2026-12-15 13:45: tilt-scheduled proportional gain. Beyond
# --kp-knee degrees the slope becomes --kp-far (>= Kp); inside it Kp is unchanged.
BALANCE_MAX_KP_FAR = 0.20
BALANCE_KP_KNEE_RANGE_DEG = (0.5, 10.0)
# Student-approved 2026-12-15 14:03: tilt-scheduled derivative gain. Beyond the
# same knee the D gain ramps from Kd to --kd-far over BALANCE_KD_FAR_RAMP_DEG.
BALANCE_MAX_KD_FAR = 0.03
BALANCE_KD_FAR_RAMP_DEG = 1.0


def clamp(value, low, high, name="command"):
    """Return (bounded value, clipped); reject non-finite input and bounds."""
    if not all(math.isfinite(item) for item in (value, low, high)):
        raise ValueError(f"{name}: value and bounds must be finite")
    if low > high:
        raise ValueError(f"{name}: low limit {low} is above high limit {high}")
    if value < low:
        return low, True
    if value > high:
        return high, True
    return value, False


def limit_motor_commands(left, right, theta_deg, *, sensor_ok, enabled=False, ground_balance=False):
    """Return (left duty, right duty, stopped) without accessing hardware.

    theta_deg must be calibrated body tilt. sensor_ok must reflect a fresh,
    valid IMU sample, including I2C errors; this function cannot detect stale
    samples itself. The caller must latch a fall/fault and require a deliberate
    re-arm, handle driver faults/watchdogs and battery protection separately.
    A stopped result requests zero duty, not a hardware-specific brake mode.
    """
    if enabled is not True or sensor_ok is not True or type(ground_balance) is not bool:
        return 0.0, 0.0, True
    cap = MOTOR_GROUND_BALANCE_MAX_DUTY if ground_balance else MOTOR_MAX_DUTY
    try:
        finite = all(math.isfinite(value) for value in
                     (left, right, theta_deg, cap, MAX_TILT_DEG))
    except (TypeError, ValueError, OverflowError):
        return 0.0, 0.0, True
    if not finite:
        return 0.0, 0.0, True
    if not 0.0 < cap <= 1.0 or MAX_TILT_DEG <= 0.0:
        return 0.0, 0.0, True
    if abs(theta_deg) > MAX_TILT_DEG:
        return 0.0, 0.0, True
    left, _ = clamp(left, -cap, cap, "left duty")
    right, _ = clamp(right, -cap, cap, "right duty")
    return left, right, False
