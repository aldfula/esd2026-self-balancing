"""Sensor-only I2C access; no GPIO or motor interfaces.

Registers follow InvenSense RM-MPU-6000A-00 rev. 4.2.
The device runs at 100 Hz by default (SMPLRT_DIV=9); the host logs at 30 Hz.
The balance loop may select 200 Hz (SMPLRT_DIV=4) for its 100 Hz mode.
DLPF_CFG=5 (10 Hz) is an initial acquisition setting, not a tuned filter.
"""

import time

from .imu_calib import convert_sample

SAMPLE_RATE_HZ = 30.0
REGISTERS = {
    "PWR_MGMT_1": (0x6B, 0x01),
    "PWR_MGMT_2": (0x6C, 0x00),
    "SMPLRT_DIV": (0x19, 9),
    "CONFIG": (0x1A, 5),
    "GYRO_CONFIG": (0x1B, 0),
    "ACCEL_CONFIG": (0x1C, 0),
    "FIFO_EN": (0x23, 0),
    "USER_CTRL": (0x6A, 0),
    "INT_PIN_CFG": (0x37, 0),
    "INT_ENABLE": (0x38, 1),
}


SMPLRT_DIVIDERS = {9: 100.0, 4: 200.0}  # divider -> output rate [Hz] with DLPF on (1 kHz base)


class MPU6050:
    def __init__(self, bus, address=0x68, smplrt_div=9):
        if address not in (0x68, 0x69):
            raise ValueError("MPU6050 address must be 0x68 or 0x69")
        if type(smplrt_div) is not int or smplrt_div not in SMPLRT_DIVIDERS:
            raise ValueError(f"SMPLRT_DIV must be one of {sorted(SMPLRT_DIVIDERS)}")
        self.bus = bus
        self.address = address
        self.output_rate_hz = SMPLRT_DIVIDERS[smplrt_div]
        self.registers = dict(REGISTERS, SMPLRT_DIV=(REGISTERS["SMPLRT_DIV"][0], smplrt_div))

    def verify_settings(self):
        actual = {name: self.bus.read_byte_data(self.address, reg)
                  for name, (reg, _) in self.registers.items()}
        actual["WHO_AM_I"] = self.bus.read_byte_data(self.address, 0x75)
        expected = {name: value for name, (_, value) in self.registers.items()}
        expected["WHO_AM_I"] = 0x68  # Independent of the AD0 address bit.
        if actual != expected:
            raise ValueError(f"sensor register readback mismatch: {actual!r}")
        return actual

    def configure(self, sleep=time.sleep):
        if self.bus.read_byte_data(self.address, 0x75) != 0x68:
            raise ValueError("WHO_AM_I is not 0x68; stop and check the device")
        self.bus.write_byte_data(self.address, 0x6B, 0x80)
        sleep(0.1)
        for name, (reg, value) in self.registers.items():
            self.bus.write_byte_data(self.address, reg, value)
            if name == "PWR_MGMT_1":
                sleep(0.1)
        actual = self.verify_settings()
        self.bus.read_byte_data(self.address, 0x3A)
        sleep(0.1)  # Settle and wait for fresh data before starting host timing.
        return actual

    def read(self):
        if not self.bus.read_byte_data(self.address, 0x3A) & 1:
            raise ValueError("no fresh DATA_RDY sample")
        return convert_sample(self.bus.read_i2c_block_data(self.address, 0x3B, 14))
