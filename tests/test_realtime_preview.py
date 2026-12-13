"""PC-only realtime path checks: fake I2C, virtual clocks and preserved raw data."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
import csv
from decimal import Decimal as D, localcontext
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

from hw import limits
from hw.mdd3a import load_wiring
from src.sensing.imu_calib import (RAW_FIELDS, UNIT_FIELDS, CORRECTED_FIELDS,
                                 convert_sample, load_body_pitch, load_gyro_bias)
from src.sensing.mpu6050 import MPU6050
from tools import preview_balance as preview
from tools.check_balance_preview import check_capture, validate_rows
from tools.replay_balance import load_config
from test_imu import Bus, Clock

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT/"logs/imu-body-pitch-preview-2026-12-12-r01.csv"


class RealtimePreviewTests(unittest.TestCase):
    def setUp(self):
        self.options = dict(bias=load_gyro_bias(ROOT/"config/imu_gyro_bias.json"),
            body=load_body_pitch(ROOT/"config/imu_body_pitch_preview.json"),
            wiring=load_wiring(ROOT/"config/mdd3a_mock_output.json"),
            analysis_config=load_config(ROOT/"config/balance_offline_replay.json"), tau_s=0.1)

    def acquire(self, fault=None, seconds=1, bus_class=Bus):
        clock = Clock()
        bus = bus_class(clock,fault)
        stream = io.StringIO(newline="")
        record = preview.run_preview(MPU6050(bus),stream,seconds=seconds,
            clock=clock,sleep=clock.sleep,**self.options)
        rows = list(csv.DictReader(io.StringIO(stream.getvalue())))
        # Model the actual JSON serialization, including string GPIO keys.
        return json.loads(json.dumps(record)),rows,stream.getvalue(),bus,clock

    def stored_check(self, text, record):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory)/"preview.csv"
            p.write_text(text)
            Path(str(p)+".json").write_text(json.dumps(record))
            return check_capture(p)

    def test_virtual_run_executes_sensor_filter_pd_and_disabled_gate(self):
        gate = limits.limit_motor_commands
        with patch.object(limits,"MOTOR_MAX_DUTY",0.5), \
                patch.object(limits,"limit_motor_commands",wraps=gate) as checked:
            record,rows,_,bus,_ = self.acquire()
        self.assertEqual(record["status"],"complete",record)
        self.assertEqual((len(rows),record["control_ticks"],bus.samples),(30,30,30))
        self.assertEqual(list(rows[0]),list(preview.FIELDS))
        self.assertEqual(len(rows[0]),42)
        self.assertGreater(record["request_span"],0)
        self.assertEqual(record["mock_write_count"],128)
        self.assertTrue(all(c.kwargs=={"sensor_ok":True,"enabled":False} for c in checked.call_args_list))
        self.assertEqual(checked.call_count,30)
        self.assertEqual(record["final_mock_pin_duties"],dict.fromkeys(("27","17","24","23"),0))
        self.assertIs(record["actuation_enabled"],False)
        self.assertIs(record["control_ready"],False)
        self.assertEqual(limits.MOTOR_MAX_DUTY,0.10)

    def test_complete_capture_passes_external_timing_and_derived_checker(self):
        record,rows,text,_,_ = self.acquire()
        result = self.stored_check(text,record)
        self.assertEqual(result["samples"],30)
        self.assertGreater(result["recomputed_numeric_fields"],0)
        self.assertEqual(result["max_abs_output"],0)
        self.assertAlmostEqual(result["mean_dt_s"],1/30,places=12)
        self.assertEqual(record["writer_diagnostics"]["final"]["rows_completed"],30)

    def test_preserved_900_raw_samples_and_independent_decimal_path(self):
        checked = subprocess.run([sys.executable,"-B",str(ROOT/"tools/check_log.py"),
            str(SOURCE),"--rate","30","--imu"],cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(checked.returncode,0,checked.stdout+checked.stderr)
        with SOURCE.open() as f:
            original = list(csv.DictReader(f))
        class ReplayBus(Bus):
            def read_i2c_block_data(self,address,register,length):
                self.clock.now += 0.001
                raw = [int(original[self.samples][field]) for field in RAW_FIELDS]
                self.samples += 1
                return list(struct.pack(">7h",*raw))
        record,rows,text,_,_ = self.acquire(seconds=30,bus_class=ReplayBus)
        self.assertEqual(record["status"],"complete",record)
        self.assertEqual(self.stored_check(text,record)["samples"],900)
        source_fields=0; calculated=0
        with localcontext() as ctx:
            ctx.prec=50
            theta=previous=previous_rate=None
            def wrap(x):
                return x-360*((x+180)/360).to_integral_value(rounding="ROUND_FLOOR")
            for before,row in zip(original,rows):
                for field in (*RAW_FIELDS,*UNIT_FIELDS,*CORRECTED_FIELDS,"theta_deg","gyro_dps"):
                    self.assertEqual(D(before[field]),D(row[field]))
                    source_fields+=1
                t,accel,rate = (D(row[f]) for f in ("t","theta_deg","gyro_dps"))
                if previous is None:
                    theta=wrap(accel)
                else:
                    dt=t-previous; alpha=D("0.1")/(D("0.1")+dt)
                    predicted=theta+(previous_rate+rate)*dt/2
                    theta=wrap(predicted+(1-alpha)*wrap(accel-predicted))
                    self.assertLessEqual(abs(D(row["alpha"])-alpha),D("1e-12"));calculated+=1
                p=D("0.01")*theta; d=D("0.002")*rate
                for field,value in (("theta_filtered_deg",theta),("p_term",p),
                                    ("d_term",d),("u_request",p+d)):
                    self.assertLessEqual(abs(D(row[field])-value),D("1e-10"));calculated+=1
                previous=t;previous_rate=rate
        self.assertEqual(source_fields,17100)
        self.assertEqual(calculated,4499)

    def test_checker_positive_controls_reject_modified_values_and_metadata(self):
        record,rows,_,_,_ = self.acquire()
        self.assertEqual(validate_rows(rows,record)["samples"],30)
        for field,value in (("theta_filtered_deg","1"),("u_request","9"),("u_l","0.1"),
                            ("mock_m2b","0.1"),("gx_raw","999"),("dt_s","0"),
                            ("compute_s","0.05"),("valid","0"),("alpha","0.1"),
                            ("tick","99"),("gyro_dps","nan")):
            bad=deepcopy(rows);bad[3][field]=value
            with self.assertRaises(ValueError):validate_rows(bad,record)
        for field,value in (("control_ready",True),("actuation_enabled",True),
                            ("status","void"),("mock_write_count",0),("tau_s",0.3),
                            ("control_ticks",0),("max_dt_s",1),("fault_latched",True)):
            with self.assertRaises(ValueError):validate_rows(rows,dict(record,**{field:value}))

    def test_sensor_faults_stop_on_first_invalid_sample(self):
        for fault in ("i2c","stale","short","late","settings"):
            record,rows,_,bus,_ = self.acquire(fault=fault)
            self.assertEqual(record["status"],"void",record)
            self.assertTrue(record["fault_latched"])
            self.assertEqual(len(rows),0 if fault=="settings" else 4)
            if rows:self.assertEqual(rows[-1]["valid"],"0")
            self.assertEqual(record["i2c_err"],1 if fault=="i2c" else 0)
            self.assertTrue(record["mock_closed"])
            self.assertFalse(any(record["final_mock_pin_duties"].values()))

    def test_compute_deadline_stops_the_same_tick(self):
        clock=Clock();bus=Bus(clock);stream=io.StringIO()
        original=preview.pd_terms
        calls=0
        def delayed(*args,**kwargs):
            nonlocal calls
            calls+=1
            result=original(*args,**kwargs)
            if calls==4:clock.now+=0.06
            return result
        with patch.object(preview,"pd_terms",side_effect=delayed):
            record=preview.run_preview(MPU6050(bus),stream,seconds=1,
                clock=clock,sleep=clock.sleep,**self.options)
        self.assertEqual(record["status"],"void")
        self.assertIn("processing deadline",record["reason"])
        rows=list(csv.DictReader(io.StringIO(stream.getvalue())))
        self.assertEqual((calls,len(rows),rows[-1]["valid"]),(4,4,"0"))

    def test_writer_queue_failure_stops_instead_of_continuing(self):
        original=preview.CSVWriter.put
        def failing(writer,row):
            if row["tick"]==3:raise OSError("injected queue failure")
            return original(writer,row)
        with patch.object(preview.CSVWriter,"put",new=failing):
            record,rows,_,bus,_=self.acquire()
        self.assertEqual((record["status"],len(rows),bus.samples),("void",3,4))
        self.assertIn("queue failure",record["reason"])
        self.assertTrue(record["fault_latched"])
        self.assertTrue(record["mock_closed"])

    def test_keyboard_interrupt_stops_and_preserves_earlier_rows(self):
        class InterruptedBus(Bus):
            def read_i2c_block_data(self,*args):
                if self.samples==3:raise KeyboardInterrupt
                return super().read_i2c_block_data(*args)
        record,rows,_,_,_=self.acquire(bus_class=InterruptedBus)
        self.assertEqual((record["status"],record["reason"],len(rows)),
                         ("void","interrupted by user",3))
        self.assertTrue(record["mock_closed"])

    def test_bad_timing_and_latched_state_never_resume(self):
        sample=convert_sample(struct.pack(">7h",0,0,16384,340,-159,189,-290))
        for second_time in (0.001,-0.001,0.061):
            runtime=preview.RealtimePreview(**self.options)
            runtime.step(sample,0.001,0.001)
            with self.assertRaises(ValueError):runtime.step(sample,second_time,0.001)
            self.assertTrue(runtime.faulted)
            with self.assertRaises(ValueError):runtime.step(sample,0.1,0.001)
            self.assertEqual(runtime.motor.gpio.events,[])
        for t,read in ((0.05,0.001),(0.001,0.05),(math.nan,0.001),(0.001,-0.1)):
            runtime=preview.RealtimePreview(**self.options)
            with self.assertRaises(ValueError):runtime.step(sample,t,read)
            self.assertTrue(runtime.faulted)

    def test_tilt_cutoff_uses_existing_limits_and_stops_both_directions(self):
        for ax in (-15000,15000):
            runtime=preview.RealtimePreview(**self.options)
            sample=convert_sample(struct.pack(">7h",ax,0,6000,340,-159,189,-290))
            with self.assertRaisesRegex(ValueError,"tilt cutoff"):
                runtime.step(sample,0.001,0.001)
            self.assertEqual(runtime.ticks,0)
            self.assertFalse(any(runtime.motor.gpio.duties.values()))

    def test_broken_gate_detected_at_first_tick_without_nonzero_output(self):
        with patch.object(limits,"limit_motor_commands",return_value=(0.1,0,False)) as gate:
            record,rows,_,_,_=self.acquire()
        self.assertEqual((record["status"],len(rows),gate.call_count),("void",1,1))
        self.assertFalse(any(record["final_mock_pin_duties"].values()))

    def test_configuration_mismatch_and_unknown_tau_fail_before_acquisition(self):
        for kwargs in (dict(self.options,tau_s=0.3),dict(self.options,tau_s=True)):
            with self.assertRaises(ValueError):preview.RealtimePreview(**kwargs)
        bad=deepcopy(self.options);bad["body"]["gyro_bias_dps"]["x"]+=0.1
        with self.assertRaisesRegex(ValueError,"must match"):preview.RealtimePreview(**bad)
        for seconds in (0,-1,True,math.nan):
            with self.assertRaises(ValueError):
                preview.run_preview(None,io.StringIO(),seconds=seconds,**self.options)

    def test_cli_with_fake_i2c_creates_checked_pair_and_refuses_overwrite(self):
        clock=Clock();bus=Bus(clock)
        original=preview.run_preview
        def virtual(*args,**kwargs):
            return original(*args,clock=clock,sleep=clock.sleep,**kwargs)
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"preview.csv"
            argv=["preview_balance","--output",str(path),"--seconds","1","--tau-s","0.1"]
            for flag,name in (("--gyro-bias","imu_gyro_bias.json"),("--body-pitch","imu_body_pitch_preview.json"),
                              ("--wiring","mdd3a_mock_output.json"),("--analysis-config","balance_offline_replay.json")):
                argv.extend((flag,str(ROOT/"config"/name)))
            with patch.dict(sys.modules,{"smbus2":SimpleNamespace(SMBus=lambda n:nullcontext(bus))}), \
                    patch.object(preview,"run_preview",side_effect=virtual), \
                    patch.object(sys,"argv",argv),redirect_stdout(io.StringIO()):
                self.assertEqual(preview.main(),0)
            self.assertEqual(check_capture(path)["samples"],30)
            record=json.loads(Path(str(path)+".json").read_text())
            self.assertEqual(record["analysis_config"],self.options["analysis_config"])
            self.assertEqual(record["gyro_bias"]["config"],self.options["bias"])
            self.assertEqual(record["body_pitch"]["config"],self.options["body"])
            original_text=path.read_text()
            with patch.object(sys,"argv",argv),redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:preview.main()
                self.assertEqual(exc.exception.code,2)
            self.assertEqual(path.read_text(),original_text)
            cli=subprocess.run([sys.executable,"-B","-m","tools.check_balance_preview",str(path)],
                cwd=ROOT,capture_output=True,text=True)
            self.assertEqual(cli.returncode,0,cli.stdout+cli.stderr)

    def test_checker_rejects_bad_timing_duplicate_header_and_metadata(self):
        record,rows,text,_,_=self.acquire()
        bad=deepcopy(rows);bad[3]["t"]=bad[2]["t"]
        stream=io.StringIO();writer=csv.DictWriter(stream,fieldnames=preview.FIELDS)
        writer.writeheader();writer.writerows(bad)
        with self.assertRaisesRegex(ValueError,"timing integrity"):
            self.stored_check(stream.getvalue(),record)
        duplicate=text.replace("t,tick,","t,t,",1)
        with self.assertRaises(ValueError):self.stored_check(duplicate,record)
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"bad.csv";path.write_text(text)
            Path(str(path)+".json").write_text('{"schema":"a","schema":"b"}')
            with self.assertRaisesRegex(ValueError,"duplicate"):check_capture(path)


if __name__ == "__main__":
    unittest.main()
