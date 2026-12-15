"""Student-operated MDD3A output using finite, terminal-low pigpio waves.

Import is inert. Construction with student_present=True touches GPIO unless a
fake pi object is injected. The caller must provide exclusive daemon waveform
use, battery protection and physical stop. Setup requires either motor power
isolation or an explicit student-supervised cold-boot procedure: all wiring
completed unpowered, the required restraint installed, no observed motion since power-on, and Low
initialization before sensor setup. This module cannot verify pre-program boot
signals; an observation is not a waveform measurement or a boot safety guarantee.
No CLI, daemon startup or safety-limit override is provided here.

One-shot waves end Low without requiring a later Python callback. This is not
a guarantee under daemon/OS/power/wiring faults. PWM and stop latency still need
physical validation. Electrical A/B direction is not calibrated robot forward.
"""

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR
import fcntl
import json
import time

from hw import limits
from hw.mdd3a import _number, input_duties, validate_wiring
from src.sensing.mpu6050 import SAMPLE_RATE_HZ


def validate_rate(rate_hz):
    rate = _number(rate_hz)
    if not 0 < rate <= max(SAMPLE_RATE_HZ, limits.BALANCE_MAX_RATE_HZ):
        raise ValueError(f"unsupported control rate {rate_hz!r}")
    return rate


def command_deadline_s(rate_hz=SAMPLE_RATE_HZ):
    return 1.5 / validate_rate(rate_hz)


def wave_window_us(rate_hz=SAMPLE_RATE_HZ):
    return int(command_deadline_s(rate_hz) * 1_000_000)


def validate_gpio_config(config, rate_hz=SAMPLE_RATE_HZ):
    if not isinstance(config,dict) or set(config) != {"schema","mode","pin_numbering","channels","pwm_hz"}:
        raise ValueError("invalid GPIO configuration fields")
    if config["schema"] != "mdd3a-pigpio-wave-v1" or config["mode"] != "student_supervised_only":
        raise ValueError("explicit supervised GPIO configuration required")
    # Reuse the channel/pin validator without treating the preview as hardware.
    validate_wiring(dict(schema="mdd3a-mock-output-v1",mode="mock_only",
        pin_numbering=config["pin_numbering"],channels=config["channels"],
        control_ready=False,robot_forward_verified=False,battery_cutoff_verified=False))
    frequency=config["pwm_hz"]
    if (type(frequency) is not int or not 0 < frequency <= 20_000 or
            1_000_000 % frequency or wave_window_us(rate_hz) % (1_000_000//frequency)):
        raise ValueError("PWM must fit MDD3A rating and complete integer-us cycles")
    return deepcopy(config)


def load_gpio_config(path):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError(f"duplicate GPIO key: {key}")
            result[key]=value
        return result
    with open(path) as stream:
        return validate_gpio_config(json.load(stream,object_pairs_hook=unique))


def _pins(config):
    return tuple(config["channels"][channel][key] for channel in ("m1","m2")
                 for key in ("a_bcm","b_bcm"))


@dataclass(frozen=True)
class Pulse:
    # pigpio.wave_add_generic consumes these three integer attributes.
    gpio_on: int
    gpio_off: int
    delay: int


def plan_wave(config, m1, m2, rate_hz=SAMPLE_RATE_HZ):
    """Pure pulse plan. Duty rounds down; first/last intervals clear all pins."""
    config=validate_gpio_config(config, rate_hz)
    window=wave_window_us(rate_hz)
    period=1_000_000//config["pwm_hz"]
    pins=_pins(config)
    mask=sum(1<<pin for pin in pins)
    duties=input_duties(m1)+input_duties(m2)
    widths=tuple(int((Decimal(str(v))*period).to_integral_value(rounding=ROUND_FLOOR))
                 for v in duties)
    end=window-1
    events={0:[0,mask],end:[0,mask]}
    for start in range(1,end,period):
        for pin,width in zip(pins,widths):
            if width == 0:continue
            events.setdefault(start,[0,0])[0] |= 1<<pin
            off=start+width
            if width < period and off < end:
                events.setdefault(off,[0,0])[1] |= 1<<pin
    times=sorted(events)
    pulses=tuple(Pulse(*events[t],(times[i+1] if i+1<len(times) else window)-t)
                 for i,t in enumerate(times))
    quantized=((widths[0]-widths[1])/period,(widths[2]-widths[3])/period)
    return pulses,quantized


def _checked(value,operation):
    if type(value) is not int or value < 0:
        raise OSError(f"pigpio {operation} failed: {value!r}")
    return value


class MDD3AGPIO:
    """Explicitly connected, disarmed-by-default output; faults require recreation."""

    def __init__(self,config,*,student_present=False,ground_balance=False,pi=None,clock=time.monotonic,
                 lock_path="/tmp/esd2026-mdd3a-gpio.lock",rate_hz=SAMPLE_RATE_HZ):
        if student_present is not True:
            raise ValueError("student presence confirmation is required before GPIO setup")
        if type(ground_balance) is not bool:
            raise ValueError("invalid ground balance duty profile")
        self._ground_balance=ground_balance
        self.rate_hz=validate_rate(rate_hz)
        self._deadline_s=command_deadline_s(self.rate_hz)
        self.config=validate_gpio_config(config,self.rate_hz)
        self.pins=_pins(self.config)
        self.clock=clock
        self.pi=pi
        self._owns_connection=pi is None
        self._lock=None
        self._wave_id=None
        self._initialised=False
        self.armed=False
        self.faulted=False
        self.closed=False
        self.zero_command_confirmed=False
        self.stop_errors=[]
        self.last_limited=(0.0,0.0)
        self.last_quantized=(0.0,0.0)
        self._last_update=None
        self._last_sample=None
        try:
            self._lock=open(lock_path,"a")
            fcntl.flock(self._lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            if self.pi is None:
                import pigpio  # Only an explicit, student-operated construction imports/connects.
                self.pi=pigpio.pi("localhost",8888)
            if not self.pi.connected:
                raise OSError("local pigpio daemon is not connected")
            if _checked(self.pi.wave_tx_busy(),"wave_tx_busy") != 0:
                raise OSError("another waveform is active; require exclusive daemon use")
            self.daemon_version=_checked(self.pi.get_pigpio_version(),"get_pigpio_version")
            self._initialised=True
            # Preload Low before switching the pins to OUTPUT (pigpio mode 1).
            for pin in self.pins:
                _checked(self.pi.write(pin,0),"initial write")
                _checked(self.pi.set_mode(pin,1),"set_mode")
            self._quiesce()
        except BaseException:
            if self._initialised:self._best_zero()
            self._release()
            self.closed=True
            raise

    def _release(self):
        try:
            if self._owns_connection and self.pi is not None:self.pi.stop()
        finally:
            if self._lock is not None:
                self._lock.close()
                self._lock=None

    def _best_zero(self):
        errors=[]
        stopped=True
        if self._wave_id is not None:
            try:
                current=_checked(self.pi.wave_tx_at(),"wave_tx_at")
                if current == self._wave_id:
                    _checked(self.pi.wave_tx_stop(),"wave_tx_stop")
                elif current != 9999:
                    raise OSError("unexpected waveform owner; stop not confirmed")
            except Exception as exc:
                stopped=False;errors.append(str(exc))
        for pin in self.pins:
            try:_checked(self.pi.write(pin,0),f"zero GPIO{pin}")
            except Exception as exc:errors.append(str(exc))
        if self._wave_id is not None and stopped:
            try:
                _checked(self.pi.wave_delete(self._wave_id),"wave_delete")
                self._wave_id=None
            except Exception as exc:errors.append(str(exc))
        self.stop_errors=errors
        self.zero_command_confirmed=not errors
        if not errors:
            self.last_limited=self.last_quantized=(0.0,0.0)
        return errors

    def _quiesce(self):
        errors=self._best_zero()
        if errors:raise OSError("zero command not confirmed: "+"; ".join(errors))

    def _trip(self):
        self.faulted=True
        self.armed=False
        self._best_zero()

    def snapshot(self):
        snapshot = dict(backend="pigpio_one_shot_wave",config=deepcopy(self.config),
            daemon_version=self.daemon_version,armed=self.armed,fault_latched=self.faulted,
            closed=self.closed,zero_command_confirmed=self.zero_command_confirmed,
            last_limited=self.last_limited,last_quantized=self.last_quantized,
            wave_window_us=wave_window_us(self.rate_hz),robot_forward_verified=False,
            control_ready=False,stop_confirmation_kind="daemon_command_ack_only",
            stop_errors=list(self.stop_errors))
        if self._ground_balance:
            snapshot["ground_balance_duty_cap"] = limits.MOTOR_GROUND_BALANCE_MAX_DUTY
        return snapshot

    def arm(self,*,student_present=False):
        if self.closed or self.faulted:raise ValueError("driver is closed or fault latched")
        if self.armed:raise ValueError("already armed; disarm before another arm")
        if student_present is not True:raise ValueError("explicit student-operated arm required")
        cap=_number(limits.MOTOR_GROUND_BALANCE_MAX_DUTY if self._ground_balance else limits.MOTOR_MAX_DUTY)
        if not 0 < cap <= 1:raise ValueError("motor duty cap is not enabled")
        try:
            if not self.pi.connected:raise OSError("pigpio connection lost")
            self._quiesce()
        except BaseException:
            self._trip()
            raise
        self.armed=True
        self._last_update=self._last_sample=None
        return self.snapshot()

    def disarm(self):
        if self.closed:return self.snapshot()
        self.armed=False
        try:self._quiesce()
        except Exception:
            self.faulted=True
            raise
        return self.snapshot()

    def update(self,m1,m2,theta_deg,*,sample_time_s,sensor_ok=False):
        if self.closed or self.faulted:raise ValueError("driver is closed or fault latched")
        if not self.armed:return self.disarm()
        try:
            now=_number(self.clock())
            sample=_number(sample_time_s)
            first,second,theta=map(_number,(m1,m2,theta_deg))
            if (sensor_ok is not True or not 0 <= now-sample < self._deadline_s or
                    (self._last_sample is not None and sample <= self._last_sample) or
                    (self._last_update is not None and not 0 < now-self._last_update < self._deadline_s)):
                raise ValueError("sensor state, sample freshness or command deadline violation")
            a,b,stopped=limits.limit_motor_commands(first,second,theta,sensor_ok=True,enabled=True,
                                                    ground_balance=self._ground_balance)
            cap=limits.MOTOR_GROUND_BALANCE_MAX_DUTY if self._ground_balance else limits.MOTOR_MAX_DUTY
            if stopped is not False or max(abs(_number(a)),abs(_number(b))) > cap:
                raise ValueError("motor limit gate rejected command")
            pulses,quantized=plan_wave(self.config,a,b,self.rate_hz)
            self._quiesce()  # Stop/delete the old wave before allocating another.
            if a != 0 or b != 0:
                if _checked(self.pi.wave_tx_busy(),"wave_tx_busy") != 0:
                    raise OSError("another waveform claimed the daemon")
                _checked(self.pi.wave_add_new(),"wave_add_new")
                _checked(self.pi.wave_add_generic(pulses),"wave_add_generic")
                self._wave_id=_checked(self.pi.wave_create(),"wave_create")
                if not 0 <= _number(self.clock())-sample < self._deadline_s:
                    raise ValueError("sample expired during waveform preparation")
                self.zero_command_confirmed=False
                _checked(self.pi.wave_send_once(self._wave_id),"wave_send_once")
                if not 0 <= _number(self.clock())-sample < self._deadline_s:
                    raise ValueError("sample expired during waveform transmission")
            self.last_limited=(a,b)
            self.last_quantized=quantized
            self._last_sample=sample
            self._last_update=_number(self.clock())
            return self.snapshot()
        except BaseException:
            self._trip()
            raise

    def close(self):
        if self.closed:return self.snapshot()
        self.armed=False
        try:
            self._quiesce()
        except Exception:
            self.faulted=True
            raise
        finally:
            self.closed=True
            self._release()
        return self.snapshot()

    def __enter__(self):return self

    def __exit__(self,exc_type,exc,traceback):
        if exc_type is not None:self.faulted=True
        try:self.close()
        except Exception:
            if exc_type is None:raise
        return False
