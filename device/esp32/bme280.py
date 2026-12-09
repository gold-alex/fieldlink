"""BME280 driver for the ESP32 port of FieldLink.

The compensation maths is the integer code from the Bosch datasheet
(BST-BME280-DS001-23, section 4.2.3) written as pure functions over raw
register integers and the calibration values — it runs unchanged on CPython
and is tested there against the datasheet's worked example (see
device/tests/test_bme280.py). The small class below it does the I2C.

Units coming back from the pure functions are the datasheet's fixed-point
ones: temperature in 0.01 °C, pressure in Q24.8 (Pa * 256), humidity in
Q22.10 (%RH * 1024). The driver divides once, at the boundary.
"""

CHIP_ID = 0x60  # register 0xD0 on a BME280
BMP280_CHIP_ID = 0x58  # a BMP280 answers 0x58 and has no humidity register

_REG_ID = 0xD0
_REG_CAL_T_P = 0x88  # 26 bytes: dig_T1..T3, dig_P1..P9, dig_H1
_REG_CAL_H = 0xE1  # 7 bytes: dig_H2..H6
_REG_CTRL_HUM = 0xF2
_REG_STATUS = 0xF3
_REG_CTRL_MEAS = 0xF4
_REG_CONFIG = 0xF5
_REG_DATA = 0xF7  # press[3] temp[3] hum[2]


class SensorError(Exception):
    pass


def _s16(lo, hi):
    v = lo | (hi << 8)
    return v - 65536 if v >= 32768 else v


def _s12(hi_byte, lo_nibbles):
    v = (hi_byte << 4) | lo_nibbles
    return v - 4096 if v >= 2048 else v


def parse_calibration(cal_tp, cal_h):
    """cal_tp = 26 bytes from 0x88, cal_h = 7 bytes from 0xE1.
    Returns (dig_t, dig_p, dig_h) tuples of integers."""
    if len(cal_tp) != 26 or len(cal_h) != 7:
        raise SensorError(f"calibration read returned {len(cal_tp)}+{len(cal_h)} bytes, expected 26+7")
    dig_t = (
        cal_tp[0] | (cal_tp[1] << 8),  # T1 unsigned
        _s16(cal_tp[2], cal_tp[3]),
        _s16(cal_tp[4], cal_tp[5]),
    )
    dig_p = (
        cal_tp[6] | (cal_tp[7] << 8),  # P1 unsigned
        _s16(cal_tp[8], cal_tp[9]),
        _s16(cal_tp[10], cal_tp[11]),
        _s16(cal_tp[12], cal_tp[13]),
        _s16(cal_tp[14], cal_tp[15]),
        _s16(cal_tp[16], cal_tp[17]),
        _s16(cal_tp[18], cal_tp[19]),
        _s16(cal_tp[20], cal_tp[21]),
        _s16(cal_tp[22], cal_tp[23]),
    )
    dig_h = (
        cal_tp[25],  # H1 unsigned char
        _s16(cal_h[0], cal_h[1]),  # H2
        cal_h[2],  # H3 unsigned char
        _s12(cal_h[3], cal_h[4] & 0x0F),  # H4 = 0xE4[7:0] 0xE5[3:0]
        _s12(cal_h[5], cal_h[4] >> 4),  # H5 = 0xE6[7:0] 0xE5[7:4]
        cal_h[6] - 256 if cal_h[6] >= 128 else cal_h[6],  # H6 signed char
    )
    return dig_t, dig_p, dig_h


#: Compensation, exactly as the datasheet's integer code. Right shifts on
#: signed values here are Python's floor semantics, which is what the
#: datasheet's C reference does on every common platform.


def compensate_temp(adc_t, dig_t):
    """-> (temperature in 0.01 °C, t_fine). t_fine feeds pressure and humidity."""
    dig_t1, dig_t2, dig_t3 = dig_t
    var1 = (((adc_t >> 3) - (dig_t1 << 1)) * dig_t2) >> 11
    var2 = ((((adc_t >> 4) - dig_t1) * ((adc_t >> 4) - dig_t1)) >> 12) * dig_t3 >> 14
    t_fine = var1 + var2
    return (t_fine * 5 + 128) >> 8, t_fine


def compensate_press(adc_p, t_fine, dig_p):
    """-> pressure in Q24.8 (Pa * 256). Needs 64-bit intermediates;
    MicroPython's arbitrary-precision ints cover that."""
    dig_p1, dig_p2, dig_p3, dig_p4, dig_p5, dig_p6, dig_p7, dig_p8, dig_p9 = dig_p
    var1 = t_fine - 128000
    var2 = var1 * var1 * dig_p6
    var2 = var2 + ((var1 * dig_p5) << 17)
    var2 = var2 + (dig_p4 << 35)
    var1 = ((var1 * var1 * dig_p3) >> 8) + ((var1 * dig_p2) << 12)
    var1 = (((1 << 47) + var1) * dig_p1) >> 33
    if var1 == 0:
        return 0  # the calibration word P1 would divide by zero
    p = 1048576 - adc_p
    p = ((p << 31) - var2) * 3125 // var1
    var1 = (dig_p9 * (p >> 13) * (p >> 13)) >> 25
    var2 = (dig_p8 * p) >> 19
    return ((p + var1 + var2) >> 8) + (dig_p7 << 4)


def compensate_hum(adc_h, t_fine, dig_h):
    """-> humidity in Q22.10 (%RH * 1024), clamped to 0..100 %RH by the
    datasheet's bounds."""
    dig_h1, dig_h2, dig_h3, dig_h4, dig_h5, dig_h6 = dig_h
    v = t_fine - 76800
    v = ((((adc_h << 14) - (dig_h4 << 20) - (dig_h5 * v)) + 16384) >> 15) * (
        ((((((v * dig_h6) >> 10) * (((v * dig_h3) >> 11) + 32768)) >> 10) + 2097152) * dig_h2 + 8192) >> 14
    )
    v = v - (((((v >> 15) * (v >> 15)) >> 7) * dig_h1) >> 4)
    v = 0 if v < 0 else v
    v = 419430400 if v > 419430400 else v
    return v >> 12


def _sleep_ms(ms):
    import time

    time.sleep_ms(ms)


class BME280:
    """Forced-mode, oversampling x1 on all three channels: one-shot readings,
    the lowest noise a battery device can justify paying for per measurement."""

    def __init__(self, i2c, address=0x77, sleep=_sleep_ms):
        self._i2c = i2c
        self._address = address
        self._sleep = sleep
        chip = self._read(_REG_ID, 1)[0]
        if chip == BMP280_CHIP_ID:
            raise SensorError(
                f"chip id 0x58 at 0x{address:02x}: this is a BMP280, which has no humidity sensor; "
                "FieldLink needs a BME280 (chip id 0x60)"
            )
        if chip != CHIP_ID:
            raise SensorError(f"chip id 0x{chip:02x} at 0x{address:02x}, expected 0x60 (BME280)")
        self._dig_t, self._dig_p, self._dig_h = self._read_calibration()
        # osrs_h x1; filter off and t_sb irrelevant in forced mode.
        self._write(_REG_CTRL_HUM, 0x01)
        self._write(_REG_CONFIG, 0x00)

    def describe(self):
        return f"BME280 on I2C 0x{self._address:02x}"

    def _read_calibration(self):
        return parse_calibration(self._read(_REG_CAL_T_P, 26), self._read(_REG_CAL_H, 7))

    def _read(self, reg, n):
        try:
            return self._i2c.readfrom_mem(self._address, reg, n)
        except OSError as e:
            raise SensorError(f"I2C read from BME280 failed: {e}") from e

    def _write(self, reg, value):
        try:
            self._i2c.writeto_mem(self._address, reg, bytes((value,)))
        except OSError as e:
            raise SensorError(f"I2C write to BME280 failed: {e}") from e

    def read(self):
        """One forced measurement -> {"temp_c", "pressure_hpa", "humidity_pct"} floats."""
        self._write(_REG_CTRL_MEAS, 0x25)  # osrs_t x1, osrs_p x1, mode forced
        # Datasheet measurement time for x1 everywhere is ~7 ms typ, 9.3 ms max.
        for _ in range(60):
            if not self._read(_REG_STATUS, 1)[0] & 0x08:
                break
            self._sleep(4)
        else:
            raise SensorError("BME280 measurement did not finish in 240 ms")
        raw = self._read(_REG_DATA, 8)
        adc_p = (raw[0] << 12) | (raw[1] << 4) | (raw[2] >> 4)
        adc_t = (raw[3] << 12) | (raw[4] << 4) | (raw[5] >> 4)
        adc_h = (raw[6] << 8) | raw[7]
        t100, t_fine = compensate_temp(adc_t, self._dig_t)
        p_q24 = compensate_press(adc_p, t_fine, self._dig_p)
        h_q22 = compensate_hum(adc_h, t_fine, self._dig_h)
        return {
            "temp_c": t100 / 100,
            "pressure_hpa": p_q24 / 25600,  # Q24.8 Pa -> hPa
            "humidity_pct": h_q22 / 1024,
        }
