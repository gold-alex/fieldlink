"""Real sensors on Linux (Raspberry Pi and similar), read from sysfs.

    temp_c      /sys/class/thermal/thermal_zone0/temp   millidegrees Celsius (SoC temperature)
    on_mains    /sys/class/power_supply/*/online        for a supply of type Mains or USB
    battery_pct /sys/class/power_supply/*/capacity      for a supply of type Battery
    current_ma  /sys/class/power_supply/*/current_now   microamps
    voltage_mv  /sys/class/power_supply/*/voltage_now   microvolts

A bare Raspberry Pi has no power-supply node at all. In that case ``on_mains``
is reported as true, because a Pi that is running is by definition powered;
add a UPS HAT (which registers a Battery supply) to get a real mains contact.

Status: exercised by unit tests against a fake sysfs tree. It has not been run
on physical Linux hardware as part of this project; the Mac driver is the one
that was used for the documented runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import SensorError


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    raw = _read(path)
    try:
        return int(raw) if raw is not None else None
    except ValueError:
        return None


class LinuxSysfs:
    def __init__(self, root: str = "/sys", thermal_zone: str = "thermal_zone0"):
        self.root = Path(root)
        self.zone = self.root / "class" / "thermal" / thermal_zone / "temp"

    def read(self) -> dict[str, Any]:
        milli = _read_int(self.zone)
        if milli is None:
            raise SensorError(f"cannot read {self.zone}")
        reading: dict[str, Any] = {"temp_c": round(milli / 1000, 2), "on_mains": True}

        external: list[bool] = []
        discharging = False
        supplies = self.root / "class" / "power_supply"
        for supply in sorted(supplies.iterdir()) if supplies.is_dir() else []:
            kind = (_read(supply / "type") or "").lower()
            if kind in ("mains", "usb"):
                online = _read_int(supply / "online")
                if online is not None:
                    external.append(bool(online))
            elif kind == "battery":
                capacity = _read_int(supply / "capacity")
                if capacity is not None:
                    reading["battery_pct"] = float(max(0, min(100, capacity)))
                current = _read_int(supply / "current_now")
                if current is not None:
                    reading["current_ma"] = round(current / 1000)
                voltage = _read_int(supply / "voltage_now")
                if voltage is not None:
                    reading["voltage_mv"] = round(voltage / 1000)
                discharging = (_read(supply / "status") or "").lower() == "discharging"
        if external:
            reading["on_mains"] = any(external)  # any connected external supply
        elif discharging:
            reading["on_mains"] = False
        return reading

    def describe(self) -> str:
        return f"Linux sysfs ({self.zone}, power_supply)"
