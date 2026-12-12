"""PC-only body-pitch preview tests; no real I2C or motor commands."""

from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
import csv
from decimal import Decimal as D
import io
import json
import math
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.sensing.imu_calib import (RAW_FIELDS, UNIT_FIELDS, CORRECTED_FIELDS,
    apply_body_pitch, apply_gyro_bias, convert_sample, load_body_pitch,
    load_gyro_bias, validate_body_pitch)
from src.sensing.mpu6050 import MPU6050
from tools.collect_imu import collect
from test_imu import Bus, Clock

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/imu_body_pitch_preview.json"
BIAS = ROOT / "config/imu_gyro_bias.json"


def vector(config, name):
    return tuple(config[name][a] for a in "xyz")


def cross(a, b):
    return (a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0])


def unit(a):
    length = math.sqrt(sum(x*x for x in a))
    return tuple(x/length for x in a)


def sample(acc, gyro):
    return dict(zip(("ax_g", "ay_g", "az_g", *CORRECTED_FIELDS), (*acc, *gyro)))


class BodyPitchTests(unittest.TestCase):
    def setUp(self):
        self.config = load_body_pitch(CONFIG)
        self.bias = load_gyro_bias(BIAS)

    def acquire(self, *, body=True, bias=True, fault=None, seconds=1):
        clock = Clock()
        bus = Bus(clock, fault)
        stream = io.StringIO(newline="")
        result = collect(MPU6050(bus), stream, seconds, clock=clock, sleep=clock.sleep,
                         gyro_bias=self.bias if bias else None,
                         body_pitch=self.config if body else None,
                         writer_diagnostics=True)
        return result, list(csv.DictReader(io.StringIO(stream.getvalue()))), stream.getvalue(), bus

    def check(self, rows, record):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "run.csv"
            with path.open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=rows[0])
                writer.writeheader(); writer.writerows(rows)
            Path(str(path)+".json").write_text(json.dumps(record))
            return subprocess.run([sys.executable,"-B","tools/check_log.py",str(path),
                "--rate","30","--imu"], cwd=ROOT, capture_output=True, text=True)

    def test_reference_geometry_is_derived_from_preserved_raw_logs(self):
        evidence = self.config["evidence"]
        means = []
        for path in evidence["source_logs"]:
            with (ROOT/path).open() as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 300)
            means.append(unit([sum(int(row[f"a{a}_raw"]) for row in rows)/
                               (16384*len(rows)) for a in "xyz"]))
        up, forward, back = means
        nf, nb = unit(cross(forward, up)), unit(cross(up, back))
        axis = unit([a+b for a,b in zip(nf, nb)])
        for actual, expected in zip(vector(self.config,"up_reference_sensor"), up):
            self.assertAlmostEqual(actual, expected, places=14)
        for actual, expected in zip(vector(self.config,"pitch_axis_sensor"), axis):
            self.assertAlmostEqual(actual, expected, places=14)
        self.assertEqual(self.config["gyro_bias_dps"], self.bias["bias_dps"])
        self.assertTrue((ROOT/evidence["motion_log"]).is_file())
        self.assertIn("eyeballed", evidence["zero_reference"])
        self.assertEqual(self.config["intended_use"], "motor_disconnected_preview_only")

    def test_known_rotations_sweep_full_circle_and_forward_rate(self):
        up = vector(self.config, "up_reference_sensor")
        axis = vector(self.config, "pitch_axis_sensor")
        tangent = cross(axis, up)
        for tenth in range(-1799,1801):
            angle = tenth/10
            r = math.radians(angle)
            acc = [up[i]*math.cos(r)-tangent[i]*math.sin(r) for i in range(3)]
            result = apply_body_pitch(sample(acc, [12*x for x in axis]), self.config)
            error = (result["theta_deg"]-angle+180)%360-180
            self.assertAlmostEqual(error, 0, places=9)
            self.assertAlmostEqual(result["gyro_dps"], 12, places=12)

    def test_full_signed_raw_range_in_each_accelerometer_and_gyro_channel(self):
        up = vector(self.config, "up_reference_sensor")
        axis = vector(self.config, "pitch_axis_sensor")
        # Independent scalar coefficients use a dot with (up cross axis).
        sine_coeff = cross(up, axis)
        checked = 0
        for channel in range(3):
            for raw in range(-32768,32768):
                acc = list(up); acc[channel] = raw/16384
                expected = math.degrees(math.atan2(
                    sum(a*b for a,b in zip(acc,sine_coeff)),
                    sum(a*b for a,b in zip(acc,up))))
                result = apply_body_pitch(sample(acc,(0,0,0)),self.config)
                self.assertAlmostEqual(result["theta_deg"],expected,places=11)
                self.assertEqual(result["gyro_dps"],0)
                gyro = [0,0,0]
                corrected = D(raw)/131-D(str(self.bias["bias_dps"]["xyz"[channel]]))
                gyro[channel] = float(corrected)
                result = apply_body_pitch(sample(up,gyro),self.config)
                expected_rate = D(str(axis[channel]))*corrected
                self.assertLessEqual(abs(D(str(result["gyro_dps"]))-expected_rate),D("1e-12"))
                self.assertAlmostEqual(result["theta_deg"],0,places=11)
                checked += 2
        self.assertEqual(checked,393216)

    def test_zero_parallel_nonfinite_and_double_application_stop(self):
        axis = vector(self.config,"pitch_axis_sensor")
        for acc in ((0,0,0),axis,tuple(-x for x in axis)):
            with self.assertRaisesRegex(ValueError,"unobservable"):
                apply_body_pitch(sample(acc,(0,0,0)),self.config)
        for name in ("ax_g","gy_corrected_dps"):
            for value in (float("nan"),float("inf"),True,"1",10**500):
                bad=sample((0,0,1),(0,0,0));bad[name]=value
                with self.assertRaises(ValueError):apply_body_pitch(bad,self.config)
        original=sample((0,0,1),(1,2,3))
        projected=apply_body_pitch(original,self.config)
        self.assertNotIn("theta_deg",original)
        with self.assertRaisesRegex(ValueError,"already present"):
            apply_body_pitch(projected,self.config)

    def test_acquisition_preserves_v2_fields_and_requires_real_ticks(self):
        baseline,old,_,_=self.acquire(body=False)
        result,rows,_,bus=self.acquire()
        self.assertEqual((bus.samples,result["samples"],len(rows)),(30,30,30))
        self.assertEqual(result["schema"],"mpu6050-sensor-v3")
        self.assertEqual(result["axis_frame"],"body_pitch_preview")
        self.assertIs(result["body_pitch"]["applied"],True)
        self.assertIs(result["body_pitch"]["control_ready"],False)
        self.assertEqual(result["body_pitch"]["config"],self.config)
        self.assertEqual(len(rows[0]),30)
        self.assertNotEqual(rows[0]["theta_deg"],rows[-1]["theta_deg"])
        for before,after in zip(old,rows):
            self.assertEqual({k:v for k,v in before.items() if k not in ("theta_deg","gyro_dps")},
                             {k:v for k,v in after.items() if k not in ("theta_deg","gyro_dps")})
        self.assertEqual(self.check(rows,result).returncode,0)
        self.assertEqual(baseline["schema"],"mpu6050-sensor-v2")
        legacy,rows,_,_=self.acquire(body=False,bias=False)
        self.assertEqual(legacy["schema"],"mpu6050-sensor-v1")
        self.assertEqual(len(rows[0]),27)
        self.assertEqual(self.check(rows,legacy).returncode,0)

    def test_first_bad_sensor_or_unobservable_angle_stops(self):
        result,rows,_,bus=self.acquire(fault="i2c")
        self.assertEqual((result["status"],bus.samples,len(rows)),("void",4,4))
        self.assertEqual(rows[-1]["theta_deg"],"")
        self.assertEqual(self.check(rows,result).returncode,1)
        clock=Clock();bus=Bus(clock);sensor=MPU6050(bus)
        read=sensor.read
        def invalid_angle():
            row=read()
            if bus.samples==4:row.update(ax_g=0,ay_g=0,az_g=0)
            return row
        with patch.object(sensor,"read",side_effect=invalid_angle):
            stream=io.StringIO()
            result=collect(sensor,stream,1,clock=clock,sleep=clock.sleep,
                           gyro_bias=self.bias,body_pitch=self.config)
        self.assertEqual(result["status"],"void")
        self.assertEqual(result["samples"],4)
        self.assertIn("unobservable",result["reason"])

    def test_checker_rejects_wrong_sign_fabricated_angle_and_snapshot(self):
        record,rows,_,_=self.acquire()
        self.assertEqual(self.check(rows,record).returncode,0)
        for field in ("theta_deg","gyro_dps"):
            for value in ("", "nan", str(-float(rows[0][field]))):
                changed=deepcopy(rows);changed[0][field]=value
                self.assertEqual(self.check(changed,record).returncode,1)
        for flag in (True,0,None):
            altered=deepcopy(record);altered["body_pitch"]["control_ready"]=flag
            self.assertEqual(self.check(rows,altered).returncode,1)
        altered=deepcopy(record)
        axis=altered["body_pitch"]["config"]["pitch_axis_sensor"]
        for a in "xyz":axis[a]=-axis[a]
        self.assertEqual(self.check(rows,altered).returncode,1)
        altered=deepcopy(record);altered["schema"]="mpu6050-sensor-v2"
        self.assertEqual(self.check(rows,altered).returncode,1)
        altered=deepcopy(record);del altered["gyro_bias"]
        self.assertEqual(self.check(rows,altered).returncode,1)
        altered=deepcopy(record);altered["body_pitch"]["config"]["gyro_bias_dps"]["x"]+=1
        self.assertEqual(self.check(rows,altered).returncode,1)

    def test_invalid_configuration_or_missing_bias_touches_no_sensor_or_output(self):
        from tools import collect_imu
        bad=[{},dict(self.config,unknown=1),dict(self.config,angle_units="rad"),
             dict(self.config,intended_use="motor_control")]
        for section in ("up_reference_sensor","pitch_axis_sensor","gyro_bias_dps"):
            for value in (True,float("nan"),10**500):
                config=deepcopy(self.config);config[section]["x"]=value;bad.append(config)
        config=deepcopy(self.config);config["pitch_axis_sensor"]=config["up_reference_sensor"]
        bad.append(config)
        config=deepcopy(self.config);config["evidence"]["source_logs"]=["same"]*3;bad.append(config)
        config=deepcopy(self.config);config["evidence"]["motion_commit"]="bad";bad.append(config)
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"bad.json";output=Path(temp)/"unused.csv"
            for config in bad:
                with self.assertRaises(ValueError):validate_body_pitch(config)
                path.write_text(json.dumps(config))
                with patch.object(sys,"argv",["collect_imu","--output",str(output),
                        "--gyro-bias",str(BIAS),"--body-pitch",str(path)]), \
                        patch.dict(sys.modules,{"smbus2":SimpleNamespace(
                            SMBus=lambda n:self.fail("invalid config touched I2C"))}), \
                        patch("sys.stderr",io.StringIO()),self.assertRaises(SystemExit) as stopped:
                    collect_imu.main()
                self.assertEqual(stopped.exception.code,2)
                self.assertFalse(output.exists())
            for text in ('{"schema":"x","schema":"y"}','{bad'):
                path.write_text(text)
                with self.assertRaises(ValueError):load_body_pitch(path)
            with patch.object(sys,"argv",["collect_imu","--output",str(output),"--body-pitch",str(CONFIG)]), \
                    patch("sys.stderr",io.StringIO()),self.assertRaises(SystemExit) as stopped:
                collect_imu.main()
            self.assertEqual(stopped.exception.code,2)
            self.assertFalse(output.exists())
        clock=Clock();bus=Bus(clock);stream=io.StringIO()
        with self.assertRaisesRegex(ValueError,"matching"):
            collect(MPU6050(bus),stream,1,body_pitch=self.config)
        self.assertEqual(bus.config_writes,[])
        self.assertEqual(stream.getvalue(),"")

    def test_cli_preview_snapshot_and_external_checker(self):
        from tools import collect_imu
        clock=Clock();bus=Bus(clock)
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"preview.csv"
            def virtual_collect(*args,**kwargs):
                return collect(*args,clock=clock,sleep=clock.sleep,**kwargs)
            with patch.object(sys,"argv",["collect_imu","--output",str(path),"--seconds","1",
                            "--gyro-bias",str(BIAS),"--body-pitch",str(CONFIG)]), \
                    patch.dict(sys.modules,{"smbus2":SimpleNamespace(SMBus=lambda n:nullcontext(bus))}), \
                    patch.object(collect_imu,"collect",side_effect=virtual_collect),redirect_stdout(io.StringIO()):
                self.assertEqual(collect_imu.main(),0)
            record=json.loads(Path(str(path)+".json").read_text())
            self.assertEqual(record["body_pitch_config_path"],str(CONFIG))
            self.assertEqual(record["gyro_bias_config_path"],str(BIAS))
            self.assertIs(record["body_pitch"]["control_ready"],False)
            self.assertEqual(bus.samples,30)
            checked=subprocess.run([sys.executable,"-B","tools/check_log.py",str(path),
                "--rate","30","--imu"],cwd=ROOT,capture_output=True,text=True)
            self.assertEqual(checked.returncode,0,checked.stdout+checked.stderr)

    def test_all_reference_and_motion_samples_replay_independently(self):
        up=vector(self.config,"up_reference_sensor");axis=vector(self.config,"pitch_axis_sensor")
        coefficients=cross(up,axis)
        paths=[*self.config["evidence"]["source_logs"],self.config["evidence"]["motion_log"]]
        compared=0
        for name in paths:
            path=ROOT/name
            with path.open() as stream:source=list(csv.DictReader(stream))
            original_record=json.loads(Path(str(path)+".json").read_text())
            clock=Clock()
            class Replay:
                samples=0
                def configure(self,**kwargs):return dict(original_record["registers_start"])
                def verify_settings(self):return dict(original_record["registers_end"])
                def read(self):
                    raw=[int(source[self.samples][name]) for name in RAW_FIELDS]
                    self.samples+=1;clock.now+=0.001
                    return convert_sample(struct.pack(">7h",*raw))
            sensor=Replay();stream=io.StringIO(newline="")
            result=collect(sensor,stream,original_record["seconds"],original_record["vbat"],
                clock=clock,sleep=clock.sleep,gyro_bias=self.bias,body_pitch=self.config)
            rows=list(csv.DictReader(io.StringIO(stream.getvalue())))
            self.assertEqual((result["status"],sensor.samples,len(rows)),("complete",len(source),len(source)))
            for original,actual in zip(source,rows):
                for name in RAW_FIELDS+UNIT_FIELDS+CORRECTED_FIELDS:
                    self.assertEqual(actual[name],original[name]);compared+=1
                acc=[int(original[f'a{a}_raw'])/16384 for a in "xyz"]
                expected_angle=math.degrees(math.atan2(sum(a*b for a,b in zip(acc,coefficients)),
                                                       sum(a*b for a,b in zip(acc,up))))
                expected_rate=sum(D(str(n))*(D(original[f'g{a}_raw'])/131-D(str(self.bias['bias_dps'][a])))
                                  for n,a in zip(axis,"xyz"))
                self.assertAlmostEqual(float(actual["theta_deg"]),expected_angle,places=10)
                self.assertLessEqual(abs(D(actual["gyro_dps"])-expected_rate),D("1e-12"))
                compared+=2
            self.assertEqual(self.check(rows,result).returncode,0)
            with path.open() as input_stream:self.assertEqual(list(csv.DictReader(input_stream)),source)
            self.assertEqual(json.loads(Path(str(path)+".json").read_text()),original_record)
        self.assertEqual(compared,34200)


if __name__=="__main__":
    unittest.main()
