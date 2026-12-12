"""Analysis-only forward-positive PD requests; no GPIO or actuator access.

The request polarity is a robot-forward candidate, not tested motor wiring.
Hardware limits and a separate deliberate arm are still required for actuation.
"""

import math

from src.sensing.complementary import finite_number, wrap_degrees


def pd_terms(theta_deg, gyro_dps, *, kp, kd, target_deg=0.0):
    angle = finite_number(theta_deg, "theta_deg")
    rate = finite_number(gyro_dps, "gyro_dps")
    proportional = finite_number(kp, "kp")
    derivative = finite_number(kd, "kd")
    target = finite_number(target_deg, "target_deg")
    if proportional < 0 or derivative < 0:
        raise ValueError("PD gains must be nonnegative")
    if abs(angle) > 180 or abs(target) > 180:
        raise ValueError("angle and target must be in the pitch coordinate range")
    error = wrap_degrees(angle - target)
    p_term = proportional * error
    d_term = derivative * rate
    request = p_term + d_term
    if not all(math.isfinite(x) for x in (p_term, d_term, request)):
        raise ValueError("nonfinite PD request")
    return {"p_term": p_term, "d_term": d_term, "u_request": request}
