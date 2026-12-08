"""Real sensors on a Mac laptop: the battery pack's own gauge, read through IOKit.

``ioreg -r -n AppleSmartBattery -a`` prints the battery controller's registry
entry as a property list. The fields used:

    Temperature        pack thermistor, hundredths of a degree Celsius (3064 = 30.64 °C)
    Voltage            pack voltage, mV
    Amperage           pack current, mA; negative while discharging
    CurrentCapacity    state of charge, percent (Apple Silicon)
    ExternalConnected  true while a charger is attached

That makes a laptop a serviceable stand-in for a field asset with battery
backup: a temperature that moves with load, a current draw, and a mains
contact that changes the moment the charger is pulled.

Needs no privileges and no third-party package. Desktops (no battery) raise
SensorError.
"""

from __future__ import annotations

import plistlib
import subprocess
from typing import Any

from . import SensorError

IOREG = "/usr/sbin/ioreg"


def parse(plist_bytes: bytes) -> dict[str, Any]:
    """Turn ``ioreg -a`` output into a reading (without seq/ts)."""
    try:
        entries = plistlib.loads(plist_bytes) if plist_bytes.strip() else []
    except Exception as e:
        raise SensorError(f"could not parse ioreg output: {e}") from e
    if not entries:
        raise SensorError("no AppleSmartBattery entry (is this a desktop Mac?)")
    b = entries[0]
    if "Temperature" not in b or "ExternalConnected" not in b:
        raise SensorError("battery entry lacks Temperature/ExternalConnected")

    reading: dict[str, Any] = {
        "temp_c": round(b["Temperature"] / 100, 2),
        "on_mains": bool(b["ExternalConnected"]),
    }
    capacity, maximum = b.get("CurrentCapacity"), b.get("MaxCapacity")
    if isinstance(capacity, int) and isinstance(maximum, int) and maximum > 0:
        # Apple Silicon reports percent directly (MaxCapacity == 100); Intel reports mAh.
        reading["battery_pct"] = round(min(100.0, capacity * 100 / maximum), 1)
    amperage = b.get("Amperage")
    if isinstance(amperage, int):
        # Some macOS versions expose the signed 64-bit value as unsigned.
        if amperage >= 2**63:
            amperage -= 2**64
        reading["current_ma"] = amperage
    voltage = b.get("Voltage")
    if isinstance(voltage, int):
        reading["voltage_mv"] = voltage
    return reading


class MacBattery:
    def read(self) -> dict[str, Any]:
        try:
            out = subprocess.run(
                [IOREG, "-r", "-n", "AppleSmartBattery", "-a"],
                capture_output=True,
                timeout=5,
                check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError) as e:
            raise SensorError(f"ioreg failed: {e}") from e
        return parse(out)

    def describe(self) -> str:
        return "macOS AppleSmartBattery (pack temperature, current, voltage, charge, charger contact)"
