"""MPU6050 raw-to-unit conversion, in sensor axes only.

Source: InvenSense RM-MPU-6000A-00 rev. 4.2, sections 4.17-4.19:
https://www.sigmaelectronica.net/wp-content/uploads/2025/08/MPU-6000.pdf
Optional stationary gyro bias correction remains in sensor axes.
Explicit body-pitch preview calibration is relative to a user-supplied upright.
Its unfiltered accelerometer angle is not a control-ready tilt estimate.
"""

from copy import deepcopy
import json
import math
import struct

RAW_FIELDS = ("ax_raw", "ay_raw", "az_raw", "temp_raw", "gx_raw", "gy_raw", "gz_raw")
UNIT_FIELDS = ("ax_g", "ay_g", "az_g", "temp_c", "gx_dps", "gy_dps", "gz_dps")
CORRECTED_FIELDS = tuple(f"g{axis}_corrected_dps" for axis in "xyz")


def validate_gyro_bias(config):
    """Validate and copy an explicit sensor-axis calibration snapshot."""
    expected = {"schema", "axis_frame", "units", "operation", "bias_dps", "evidence"}
    if not isinstance(config, dict) or set(config) != expected:
        raise ValueError("invalid gyro bias configuration fields")
    schema = config["schema"]
    if schema not in ("mpu6050-gyro-bias-v1", "mpu6050-gyro-bias-candidate-v1"):
        raise ValueError("invalid gyro bias schema")
    for name, value in (("axis_frame", "sensor"), ("units", "deg/s"),
                        ("operation", "g_corrected = g - b")):
        if config[name] != value:
            raise ValueError(f"invalid gyro bias {name}")
    bias = config["bias_dps"]
    if not isinstance(bias, dict) or set(bias) != set("xyz"):
        raise ValueError("gyro bias requires exactly x, y, z")
    for value in bias.values():
        if type(value) not in (int, float) or abs(value) > 250 or not math.isfinite(value):
            raise ValueError("gyro bias must be finite numeric deg/s within sensor range")
    evidence = config["evidence"]
    candidate = schema == "mpu6050-gyro-bias-candidate-v1"
    evidence_fields = ({"source_logs", "estimation_record", "proposal_commit", "method", "scope"}
                       if candidate else
                       {"source_log", "validation_record", "adoption_commit", "scope"})
    if not isinstance(evidence, dict) or set(evidence) != evidence_fields:
        raise ValueError("invalid gyro bias evidence fields")
    if candidate:
        sources = evidence["source_logs"]
        if (not isinstance(sources, list) or not sources or
                any(not isinstance(path, str) or not path.strip() for path in sources) or
                len(set(sources)) != len(sources)):
            raise ValueError("candidate source_logs must contain distinct nonempty paths")
    string_fields = evidence_fields - {"source_logs"}
    if any(not isinstance(evidence[name], str) or not evidence[name].strip()
           for name in string_fields):
        raise ValueError("gyro bias evidence must contain nonempty strings")
    commit_field = "proposal_commit" if candidate else "adoption_commit"
    sha = evidence[commit_field]
    if len(sha) != 40 or any(char not in "0123456789abcdef" for char in sha):
        raise ValueError(f"gyro bias {commit_field} must be a full commit SHA")
    return deepcopy(config)


def _load_calibration(path, validator, label):
    """Read before opening I2C or output files; reject ambiguous JSON."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate {label} configuration key: {key}")
            result[key] = value
        return result

    with open(path) as stream:
        return validator(json.load(stream, object_pairs_hook=unique_object))


def load_gyro_bias(path):
    return _load_calibration(path, validate_gyro_bias, "gyro bias")


def _finite_numbers(values):
    try:
        return all(type(v) in (int, float) and math.isfinite(v) for v in values)
    except OverflowError:
        return False


def _vector(value, name):
    if not isinstance(value, dict) or set(value) != set("xyz"):
        raise ValueError(f"{name} requires exactly x, y, z")
    result = tuple(value[axis] for axis in "xyz")
    if not _finite_numbers(result):
        raise ValueError(f"{name} must contain finite numeric components")
    return result


def _dot(a, b):
    return math.fsum(x * y for x, y in zip(a, b))


def validate_body_pitch(config):
    """Validate a relative pitch preview; no filtering or motor authorization."""
    fixed = {
        "schema": "mpu6050-body-pitch-preview-v1", "angle_units": "deg",
        "rate_units": "deg/s", "positive_direction": "forward",
        "angle_source": "accelerometer_unfiltered",
        "intended_use": "motor_disconnected_preview_only",
    }
    expected = set(fixed) | {"up_reference_sensor", "pitch_axis_sensor",
                             "gyro_bias_dps", "evidence"}
    if not isinstance(config, dict) or set(config) != expected:
        raise ValueError("invalid body pitch configuration fields")
    for name, value in fixed.items():
        if config[name] != value:
            raise ValueError(f"invalid body pitch {name}")
    up = _vector(config["up_reference_sensor"], "upright reference")
    axis = _vector(config["pitch_axis_sensor"], "pitch axis")
    for name, vector in (("upright reference", up), ("pitch axis", axis)):
        if not math.isclose(math.hypot(*vector), 1.0, rel_tol=0, abs_tol=1e-9):
            raise ValueError(f"{name} must be a unit vector")
    if abs(_dot(up, axis)) > 1e-9:
        raise ValueError("upright reference and pitch axis must be perpendicular")
    bias = _vector(config["gyro_bias_dps"], "body pitch gyro bias")
    if any(abs(value) > 250 for value in bias):
        raise ValueError("body pitch gyro bias exceeds sensor range")
    evidence = config["evidence"]
    fields = {"source_logs", "motion_log", "measurement_commit", "motion_commit",
              "zero_reference", "scope"}
    if not isinstance(evidence, dict) or set(evidence) != fields:
        raise ValueError("invalid body pitch evidence fields")
    logs = evidence["source_logs"]
    if (not isinstance(logs, list) or len(logs) != 3 or
            any(not isinstance(p, str) or not p.strip() for p in logs) or
            len(set(logs)) != 3):
        raise ValueError("body pitch requires three distinct reference logs")
    if any(not isinstance(evidence[name], str) or not evidence[name].strip()
           for name in fields - {"source_logs"}):
        raise ValueError("body pitch evidence requires nonempty strings")
    for name in ("measurement_commit", "motion_commit"):
        sha = evidence[name]
        if len(sha) != 40 or any(char not in "0123456789abcdef" for char in sha):
            raise ValueError(f"body pitch {name} must be a full commit SHA")
    return deepcopy(config)


def load_body_pitch(path):
    return _load_calibration(path, validate_body_pitch, "body pitch")


def apply_body_pitch(sample, config):
    """Project an already bias-corrected sensor sample using validated config.

    The angle is unfiltered and relative to the recorded eyeballed upright.
    The projection is undefined when acceleration is zero or along the pitch
    axis; stop rather than emitting a plausible zero angle in those cases.
    """
    if any(name in sample and sample[name] != "" for name in ("theta_deg", "gyro_dps")):
        raise ValueError("body pitch correction already present")
    acc = tuple(sample[f"a{axis}_g"] for axis in "xyz")
    gyro = tuple(sample[f"g{axis}_corrected_dps"] for axis in "xyz")
    if not _finite_numbers((*acc, *gyro)):
        raise ValueError("nonfinite or nonnumeric body pitch input")
    up = tuple(config["up_reference_sensor"][axis] for axis in "xyz")
    axis = tuple(config["pitch_axis_sensor"][name] for name in "xyz")
    cross = (acc[1] * up[2] - acc[2] * up[1],
             acc[2] * up[0] - acc[0] * up[2],
             acc[0] * up[1] - acc[1] * up[0])
    sine, cosine = _dot(axis, cross), _dot(acc, up)
    magnitude = math.hypot(*acc)
    if magnitude == 0 or math.hypot(sine, cosine) <= 1e-9 * magnitude:
        raise ValueError("body pitch angle is unobservable")
    angle = math.degrees(math.atan2(sine, cosine))
    rate = _dot(axis, gyro)
    if not math.isfinite(angle) or not math.isfinite(rate):
        raise ValueError("nonfinite body pitch output")
    return dict(sample, theta_deg=angle, gyro_dps=rate)


def apply_gyro_bias(sample, config):
    """Return an additive correction; never overwrite raw/pre-correction data."""
    if any(name in sample for name in CORRECTED_FIELDS):
        raise ValueError("gyro bias correction already present")
    corrected = {}
    for axis, name in zip("xyz", CORRECTED_FIELDS):
        value = sample[f"g{axis}_dps"]
        if not math.isfinite(value):
            raise ValueError("nonfinite gyro sample")
        corrected[name] = value - config["bias_dps"][axis]
    return dict(sample, **corrected)


def convert_sample(block):
    """Decode one coherent 14-byte burst at +/-2 g and +/-250 deg/s."""
    if len(block) != 14:
        raise ValueError("expected exactly 14 sensor bytes")
    raw = struct.unpack(">7h", bytes(block))
    values = dict(zip(RAW_FIELDS, raw))
    for axis, value in zip("xyz", raw[:3]):
        values[f"a{axis}_g"] = value / 16384.0
    values["temp_c"] = raw[3] / 340.0 + 36.53
    for axis, value in zip("xyz", raw[4:]):
        values[f"g{axis}_dps"] = value / 131.0
    return values
