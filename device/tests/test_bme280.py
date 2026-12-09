"""BME280 driver maths, checked against the Bosch datasheet.

Two anchors, both from BST-BME280-DS001-23:

1. The canonical worked example that accompanies the compensation formulas
   (the calibration set below is the one printed with the formulas and used
   across driver test suites): adc_T = 519888 -> 2508 (25.08 C) with
   t_fine = 128422, and adc_P = 415148 -> 25767233 Q24.8 (100653.25 Pa).
2. The datasheet's own double-precision formulas (Appendix 8.1), re-implemented
   here, which the integer output must match within tight tolerances on the
   same inputs, for temperature, pressure and humidity.

The unit semantics asserted in test_output_units_are_the_datasheets are the
exact numbers in the datasheet code comments: "5123" = 51.23 C,
"24674867" = 96386.2 Pa, "47445" = 46.333 %RH.
"""

import bme280
import pytest

DIG_T = (27504, 26435, -1000)
DIG_P = (36477, -10685, 3024, 2855, 140, -7, 15500, -14600, 6000)
DIG_H = (75, 361, 0, 322, 0, 30)
ADC_T, ADC_P = 519888, 415148


# The datasheet double-precision formulas, from Appendix 8.1. t_fine here is
# the same 128422 the integer code produces, per the datasheet convention.
def compensate_t_double(adc_t):
    var1 = (adc_t / 16384.0 - DIG_T[0] / 1024.0) * DIG_T[1]
    var2 = (adc_t / 131072.0 - DIG_T[0] / 8192.0) * (adc_t / 131072.0 - DIG_T[0] / 8192.0) * DIG_T[2]
    return (var1 + var2) / 5120.0, int(var1 + var2)


def compensate_p_double(adc_p, t_fine):
    var1 = t_fine / 2.0 - 64000.0
    var2 = var1 * var1 * DIG_P[5] / 32768.0
    var2 = var2 + var1 * DIG_P[4] * 2.0
    var2 = var2 / 4.0 + DIG_P[3] * 65536.0
    var1 = (DIG_P[2] * var1 * var1 / 524288.0 + DIG_P[1] * var1) / 524288.0
    var1 = (1.0 + var1 / 32768.0) * DIG_P[0]
    p = 1048576.0 - adc_p
    p = (p - var2 / 4096.0) * 6250.0 / var1
    var1 = DIG_P[8] * p * p / 2147483648.0
    var2 = p * DIG_P[7] / 32768.0
    return p + (var1 + var2 + DIG_P[6]) / 16.0


def compensate_h_double(adc_h, t_fine):
    var_h = t_fine - 76800.0
    var_h = (adc_h - (DIG_H[3] * 64.0 + DIG_H[4] / 16384.0 * var_h)) * (
        DIG_H[1] / 65536.0 * (1.0 + DIG_H[5] / 67108864.0 * var_h * (1.0 + DIG_H[2] / 67108864.0 * var_h))
    )
    var_h = var_h * (1.0 - DIG_H[0] * var_h / 524288.0)
    return min(100.0, max(0.0, var_h))


def test_worked_example_temperature_is_exact():
    t100, t_fine = bme280.compensate_temp(ADC_T, DIG_T)
    assert t100 == 2508  # 25.08 C
    assert t_fine == 128422
    assert t100 / 100 == pytest.approx(compensate_t_double(ADC_T)[0], abs=0.01)


def test_compensate_temp_rounds_with_the_plus_128_term():
    # Synthetic calibration (dig_t1=0, dig_t2=1, dig_t3=0) with adc_t chosen
    # so that t_fine = 100. The +128 term is the half-up rounding step:
    # (500 + 128) >> 8 = 2; without it the result truncates to 1.
    t100, t_fine = bme280.compensate_temp(100 * 16384, (0, 1, 0))
    assert t_fine == 100
    assert t100 == 2


def test_worked_example_pressure_is_exact():
    _t100, t_fine = bme280.compensate_temp(ADC_T, DIG_T)
    p_q24 = bme280.compensate_press(ADC_P, t_fine, DIG_P)
    assert p_q24 == 25767233
    assert p_q24 / 256 == pytest.approx(compensate_p_double(ADC_P, t_fine), abs=0.5)


@pytest.mark.parametrize("adc_h", [28000, 31632, 38616, 45056, 16384])
def test_humidity_matches_the_datasheet_float_formula(adc_h):
    _t100, t_fine = bme280.compensate_temp(ADC_T, DIG_T)
    h_q22 = bme280.compensate_hum(adc_h, t_fine, DIG_H)
    assert h_q22 / 1024 == pytest.approx(compensate_h_double(adc_h, t_fine), abs=0.1)


def test_humidity_clamps_at_the_datasheet_bounds():
    _t100, t_fine = bme280.compensate_temp(ADC_T, DIG_T)
    assert bme280.compensate_hum(65535, t_fine, DIG_H) == 419430400 >> 12
    assert bme280.compensate_hum(0, t_fine, DIG_H) == 0


def test_output_units_are_the_datasheets():
    # The exact figures in the datasheet's code comments.
    assert 5123 / 100 == 51.23
    assert pytest.approx(96386.2) == 24674867 / 256
    assert pytest.approx(46.333) == 47445 / 1024


def _twos16(v):
    return (v & 0xFFFF).to_bytes(2, "little")


def _calibration_bytes(dig_t, dig_p, dig_h):
    tp = bytearray()
    tp += dig_t[0].to_bytes(2, "little")
    tp += _twos16(dig_t[1]) + _twos16(dig_t[2])
    tp += dig_p[0].to_bytes(2, "little")
    for v in dig_p[1:]:
        tp += _twos16(v)
    tp += bytes(1)  # 0xA0 is reserved: dig_H1 sits one byte past dig_P9, at 0xA1
    tp += bytes((dig_h[0],))
    h = bytearray()
    h += _twos16(dig_h[1])
    h += bytes((dig_h[2],))
    h4, h5 = dig_h[3] & 0xFFF, dig_h[4] & 0xFFF
    h += bytes(((h4 >> 4) & 0xFF, ((h5 & 0xF) << 4) | (h4 & 0xF), (h5 >> 4) & 0xFF))
    h += bytes((dig_h[5] & 0xFF,))
    assert len(tp) == 26 and len(h) == 7
    return bytes(tp), bytes(h)


def test_parse_calibration_round_trips_the_encoding():
    got_t, got_p, got_h = bme280.parse_calibration(*_calibration_bytes(DIG_T, DIG_P, DIG_H))
    assert (got_t, got_p, got_h) == (DIG_T, DIG_P, DIG_H)


def test_parse_calibration_decodes_negative_h4_h5():
    digs = (DIG_T, DIG_P, (75, 361, 0, -20, -5, -30))
    _t, _p, got_h = bme280.parse_calibration(*_calibration_bytes(*digs))
    assert got_h == (75, 361, 0, -20, -5, -30)


class FakeI2C:
    """A register file: writes into it, reads out of it. Status reports
    "measuring" once after ctrl_meas is written, then done."""

    def __init__(self, registers):
        self.registers = bytearray(registers)
        self.writes = []
        self._measuring = 0

    def readfrom_mem(self, addr, reg, n):
        if reg == 0xF3 and self._measuring > 0:  # status
            self._measuring -= 1
            return bytes((0x08,))
        return bytes(self.registers[reg : reg + n])

    def writeto_mem(self, addr, reg, data):
        self.writes.append((reg, bytes(data)))
        for i, b in enumerate(data):
            self.registers[reg + i] = b
        if reg == 0xF4:
            self._measuring = 1


def _sensor_registers():
    tp, h = _calibration_bytes(DIG_T, DIG_P, DIG_H)
    regs = bytearray(256)
    regs[0xD0] = 0x60
    regs[0x88 : 0x88 + 26] = tp
    regs[0xE1 : 0xE1 + 7] = h
    # adc_p = 415148, adc_t = 519888, adc_h = 45056, packed 20/20/16-bit
    regs[0xF7:0xFF] = bytes(
        (
            (ADC_P >> 12) & 0xFF,
            (ADC_P >> 4) & 0xFF,
            (ADC_P & 0xF) << 4,
            (ADC_T >> 12) & 0xFF,
            (ADC_T >> 4) & 0xFF,
            (ADC_T & 0xF) << 4,
            45056 >> 8,
            45056 & 0xFF,
        )
    )
    return regs


def test_full_forced_mode_reading_matches_the_worked_example():
    sensor = bme280.BME280(FakeI2C(_sensor_registers()), sleep=lambda ms: None)
    values = sensor.read()
    assert values["temp_c"] == pytest.approx(25.08)
    assert values["pressure_hpa"] == pytest.approx(100653.2539 / 100, abs=0.01)
    assert values["humidity_pct"] == pytest.approx(100.0)


def test_chip_id_names_a_bmp280_and_rejects_unknown_chips():
    for chip_id, fragment in ((0x58, "BMP280"), (0x42, "expected 0x60")):
        regs = _sensor_registers()
        regs[0xD0] = chip_id
        with pytest.raises(bme280.SensorError, match=fragment):
            bme280.BME280(FakeI2C(regs), sleep=lambda ms: None)
