"""Offline-only filter/PD tests using known motion and preserved CSV samples."""

from copy import deepcopy
import csv
from decimal import Decimal as D, localcontext
import io
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from hw import limits
from src.control.pd import pd_terms
from src.sensing.complementary import ComplementaryPitch
from tools.replay_balance import load_config, replay_rows, run_replay, validate_config

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT/"config/balance_offline_replay.json"
SOURCE = ROOT/"logs/imu-body-pitch-preview-2026-12-12-r01.csv"


class BalanceReplayTests(unittest.TestCase):
    def setUp(self):
        self.config=load_config(CONFIG)
        with SOURCE.open() as stream:self.rows=list(csv.DictReader(stream))
        self.record=json.loads(Path(str(SOURCE)+".json").read_text())

    def test_known_constant_rate_with_measured_irregular_periods(self):
        fusion=ComplementaryPitch(0.2)
        self.assertEqual(fusion.update(0,5,None),0)
        time=0
        for i in range(240):
            dt=(0.031,0.034,0.033)[i%3];time+=dt
            result=fusion.update(5*time,5,dt)
            self.assertAlmostEqual(result,5*time,places=10)
            self.assertAlmostEqual(fusion.alpha,0.2/(0.2+dt),places=14)

    def test_wrap_crossing_follows_short_rotation(self):
        fusion=ComplementaryPitch(0.1)
        self.assertEqual(fusion.update(179,60,None),179)
        self.assertAlmostEqual(fusion.update(-179,60,1/30),-179,places=12)
        self.assertAlmostEqual(fusion.update(-177,60,1/30),-177,places=12)

    def test_faults_latch_and_do_not_recover_on_good_input(self):
        for dt in (None,0,-0.01,0.05,0.06,float("nan"),True):
            f=ComplementaryPitch(0.1);f.update(0,0,None)
            with self.assertRaises(ValueError):f.update(0,0,dt)
            self.assertTrue(f.faulted)
            with self.assertRaisesRegex(ValueError,"latched"):f.update(0,0,1/30)
        for angle,rate,ok in [(float("nan"),0,True),(0,float("inf"),True),
                              (0,0,False),(181,0,True),(0,True,True)]:
            f=ComplementaryPitch(0.1)
            with self.assertRaises(ValueError):f.update(angle,rate,None,sensor_ok=ok)
            self.assertTrue(f.faulted)

    def test_invalid_filter_parameters(self):
        for tau in (0,-1,True,float("nan"),float("inf"),"0.1",10**500):
            with self.assertRaises(ValueError):ComplementaryPitch(tau)
        for rate in (0,-1,False,float("inf")):
            with self.assertRaises(ValueError):ComplementaryPitch(0.1,rate)
        f=ComplementaryPitch(0.1)
        with self.assertRaisesRegex(ValueError,"first sample"):f.update(0,0,1/30)

    def test_wrong_gyro_sign_positive_control_fails_known_motion(self):
        good=ComplementaryPitch(0.2);bad=ComplementaryPitch(0.2)
        good.update(0,5,None);bad.update(0,-5,None)
        for i in range(1,31):
            expected=5*i/30
            correct=good.update(expected,5,1/30)
            wrong=bad.update(expected,-5,1/30)
        self.assertAlmostEqual(correct,5,places=10)
        self.assertGreater(abs(wrong-5),0.5)

    def test_pd_terms_forward_sign_target_and_invalid_inputs(self):
        result=pd_terms(10,3,kp=0.01,kd=0.002)
        self.assertAlmostEqual(result["p_term"],0.1)
        self.assertAlmostEqual(result["d_term"],0.006)
        self.assertAlmostEqual(result["u_request"],0.106)
        self.assertAlmostEqual(pd_terms(-10,-3,kp=0.01,kd=0.002)["u_request"],-0.106)
        self.assertEqual(pd_terms(5,0,kp=1,kd=0,target_deg=5)["u_request"],0)
        for arguments in [dict(theta_deg=float("nan"),gyro_dps=0,kp=1,kd=0),
                          dict(theta_deg=0,gyro_dps=0,kp=-1,kd=0),
                          dict(theta_deg=0,gyro_dps=True,kp=1,kd=0),
                          dict(theta_deg=181,gyro_dps=0,kp=1,kd=0)]:
            with self.assertRaises(ValueError):pd_terms(**arguments)

    def test_same_input_activates_all_candidates_and_disabled_gate(self):
        original=deepcopy(self.rows);record=deepcopy(self.record)
        gate=limits.limit_motor_commands
        with patch.object(limits,"MOTOR_MAX_DUTY",0.5), \
                patch.object(limits,"limit_motor_commands",wraps=gate) as checked:
            traces,summary=replay_rows(self.rows,self.record,self.config)
        self.assertEqual(len(traces),4)
        self.assertEqual(checked.call_count,3600)
        self.assertTrue(all(call.kwargs=={"sensor_ok":False,"enabled":False} for call in checked.call_args_list))
        self.assertEqual(self.rows,original);self.assertEqual(self.record,record)
        for tau,trace,entry in zip(self.config["tau_candidates_s"],traces,summary):
            self.assertEqual(len(trace),900)
            self.assertEqual(entry["ticks"],900)
            self.assertGreater(entry["u_request_span"],0)
            self.assertEqual(entry["max_abs_applied_output"],0)
            self.assertEqual(trace[0]["alpha"],"")
            for i,row in enumerate(trace):
                self.assertEqual(row["tick"],i)
                self.assertEqual((row["u_l"],row["u_r"],row["stopped"]),(0,0,1))
                self.assertEqual(row["theta_accel_deg"],float(original[i]["theta_deg"]))
                if i:self.assertAlmostEqual(row["alpha"],tau/(tau+row["dt_s"]),places=14)
        self.assertNotEqual(traces[0],traces[-1])
        self.assertEqual(limits.MOTOR_MAX_DUTY,0.10)

    def test_all_recurrence_and_pd_values_against_decimal(self):
        traces,_=replay_rows(self.rows,self.record,self.config)
        compared=0
        with localcontext() as ctx:
            ctx.prec=50
            gains=self.config["pd"]
            def wrap(x):
                # Decimal remainder has a different sign convention; use floor.
                turns=((x+180)/360).to_integral_value(rounding="ROUND_FLOOR")
                return x-turns*360
            for tau,trace in zip(self.config["tau_candidates_s"],traces):
                previous=None;last_rate=None;angle=None
                tau=D(str(tau))
                for source,actual in zip(self.rows,trace):
                    time=D(source["t"]);accel=D(source["theta_deg"]);rate=D(source["gyro_dps"])
                    if previous is None:
                        angle=wrap(accel)
                    else:
                        dt=time-previous
                        alpha=tau/(tau+dt)
                        predicted=angle+(last_rate+rate)*dt/2
                        angle=wrap(predicted+(1-alpha)*wrap(accel-predicted))
                        self.assertLessEqual(abs(D(str(actual["alpha"]))-alpha),D("1e-12"))
                        compared+=1
                    p=D(str(gains["kp_duty_per_deg"]))*wrap(angle-D(str(gains["target_deg"])))
                    d=D(str(gains["kd_duty_per_dps"]))*rate
                    for field,expected in [("theta_filtered_deg",angle),("p_term",p),
                                           ("d_term",d),("u_request",p+d)]:
                        self.assertLessEqual(abs(D(str(actual[field]))-expected),D("1e-10"))
                        compared+=1
                    previous=time;last_rate=rate
        self.assertEqual(compared,17996)

    def test_source_faults_and_broken_motor_gate_stop_immediately(self):
        for field,value in [("valid","0"),("i2c_err","1"),("error","fault"),("tick","99"),
                            ("t","0"),("theta_deg","nan")]:
            bad=deepcopy(self.rows);bad[1][field]=value
            with self.assertRaises(ValueError):replay_rows(bad,self.record,self.config)
        bad=deepcopy(self.rows);bad[1]["t"]=str(float(bad[0]["t"])+0.06)
        with self.assertRaises(ValueError):replay_rows(bad,self.record,self.config)
        with patch.object(limits,"limit_motor_commands",return_value=(0.1,0,False)) as gate:
            with self.assertRaisesRegex(ValueError,"offline motor gate"):
                replay_rows(self.rows,self.record,self.config)
            self.assertEqual(gate.call_count,1)
        no_motion=deepcopy(self.rows)
        for row in no_motion:row.update(theta_deg="0",gyro_dps="0")
        with self.assertRaisesRegex(ValueError,"never changed"):
            replay_rows(no_motion,self.record,self.config)

    def test_invalid_configuration_and_duplicate_json(self):
        bad=[{},dict(self.config,mode="live"),dict(self.config,tau_candidates_s=[0.1,0.1]),
             dict(self.config,tau_candidates_s=[]),dict(self.config,rate_hz=100)]
        for field,value in [("ki",1),("kp_duty_per_deg",-1),("kd_duty_per_dps",True)]:
            cfg=deepcopy(self.config);cfg["pd"][field]=value;bad.append(cfg)
        cfg=deepcopy(self.config);cfg["pd"].update(kp_duty_per_deg=0,kd_duty_per_dps=0);bad.append(cfg)
        cfg=deepcopy(self.config);cfg["windows_s"][0]["end"]=0;bad.append(cfg)
        for cfg in bad:
            with self.assertRaises(ValueError):validate_config(cfg)
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"bad.json";path.write_text('{"mode":"offline_only","mode":"live"}')
            with self.assertRaisesRegex(ValueError,"duplicate"):load_config(path)

    def test_cli_artifacts_snapshots_and_no_overwrite(self):
        original=deepcopy(self.rows)
        with tempfile.TemporaryDirectory() as temp:
            prefix=Path(temp)/"replay"
            run=subprocess.run([sys.executable,"-B","-m","tools.replay_balance",str(SOURCE),
                "--config",str(CONFIG),"--output-prefix",str(prefix)],cwd=ROOT,capture_output=True,text=True)
            self.assertEqual(run.returncode,0,run.stdout+run.stderr)
            self.assertIn("OFFLINE_ONLY",run.stdout)
            report=json.loads(Path(str(prefix)+"-summary.json").read_text())
            self.assertEqual((report["mode"],report["source_samples"],report["physical_repeats"]),("offline_only",900,0))
            self.assertIs(report["actuation_enabled"],False)
            self.assertIs(report["control_ready"],False)
            self.assertEqual(report["source_body_pitch"],self.record["body_pitch"])
            self.assertEqual(report["replay_config"],self.config)
            for output in report["output_files"]:
                with Path(output).open() as f:rows=list(csv.DictReader(f))
                self.assertEqual(len(rows),900)
                self.assertTrue(all(float(row["u_l"])==float(row["u_r"])==0 for row in rows))
            with self.assertRaisesRegex(ValueError,"already exists"):
                run_replay(SOURCE,CONFIG,prefix)
        with SOURCE.open() as f:self.assertEqual(list(csv.DictReader(f)),original)

    def test_invalid_source_produces_no_outputs(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"bad.csv"
            altered=deepcopy(self.rows);altered[0]["theta_deg"]=str(float(altered[0]["theta_deg"])+1)
            with path.open("w",newline="") as f:
                writer=csv.DictWriter(f,fieldnames=altered[0]);writer.writeheader();writer.writerows(altered)
            Path(str(path)+".json").write_text(json.dumps(self.record))
            cfg=deepcopy(self.config);cfg["evidence"]["source_log"]=str(path)
            cp=Path(temp)/"config.json";cp.write_text(json.dumps(cfg))
            prefix=Path(temp)/"out"
            with self.assertRaisesRegex(ValueError,"source integrity failed"):
                run_replay(path,cp,prefix)
            self.assertFalse(list(Path(temp).glob("out*")))


if __name__=="__main__":
    unittest.main()
