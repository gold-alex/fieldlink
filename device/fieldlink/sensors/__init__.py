"""Sensor drivers.

A driver is a class with ``read() -> dict`` returning at least ``temp_c``,
plus any of the optional metrics in the telemetry schema (``on_mains``,
``humidity_pct``, ``pressure_hpa``, ``battery_pct``, ``current_ma``,
``voltage_mv``), and a ``describe()`` string for the logs. ``read()`` raises
``SensorError`` when the hardware cannot be read; the agent logs it and skips
that sample rather than inventing a value.

Adding a sensor (a DS18B20, a BME280, an INA219 current clamp) means adding a
module here and a line to ``DRIVERS``. Nothing else in the agent changes.
"""

from __future__ import annotations

import os
import platform
from typing import Any, Protocol


class SensorError(Exception):
    pass


class Sensor(Protocol):
    def read(self) -> dict[str, Any]: ...

    def describe(self) -> str: ...


DRIVERS = ("macos_battery", "linux_sysfs", "synthetic")


def autodetect() -> str:
    system = platform.system()
    if system == "Darwin":
        return "macos_battery"
    if system == "Linux":
        return "linux_sysfs"
    raise SensorError(f"no real sensor driver for {system}; pass --sensor explicitly")


def load(name: str, **options: Any) -> Sensor:
    if name == "auto":
        name = autodetect()
    if name == "macos_battery":
        from .macos_battery import MacBattery

        return MacBattery()
    if name == "linux_sysfs":
        from .linux_sysfs import LinuxSysfs

        # FIELDLINK_SYSFS_ROOT points the driver at another tree. CI uses it to run the
        # agent against a fixture, since hosted runners expose no thermal zone.
        options.setdefault("root", os.environ.get("FIELDLINK_SYSFS_ROOT", "/sys"))
        return LinuxSysfs(**options)
    if name == "synthetic":
        from .synthetic import Synthetic

        return Synthetic(**options)
    raise SensorError(f"unknown sensor '{name}' (choose from: auto, {', '.join(DRIVERS)})")
