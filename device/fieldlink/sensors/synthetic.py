"""Synthetic readings, for the simulator and for tests only.

This driver makes numbers up. It exists so that people without hardware can
exercise the backend, and so scenarios (an over-temperature excursion, a power
cut) can be produced on demand. The device agent refuses to use it unless
``--allow-synthetic`` is passed, so it cannot end up in a real deployment by
accident, and the simulator names its devices ``sim-*`` so synthetic data is
recognisable on the backend.
"""

from __future__ import annotations

import math
import random
from typing import Any


class Synthetic:
    def __init__(self, seed: int = 1, base_c: float = 24.0, on_mains: bool = True):
        self._rng = random.Random(seed)
        self._n = 0
        self.base_c = base_c
        self.on_mains = on_mains
        self.battery_pct = 100.0

    def read(self) -> dict[str, Any]:
        self._n += 1
        drift = 1.5 * math.sin(self._n / 20)
        temp = self.base_c + drift + self._rng.gauss(0, 0.15)
        if not self.on_mains:
            self.battery_pct = max(0.0, self.battery_pct - 0.2)
        elif self.battery_pct < 100:
            self.battery_pct = min(100.0, self.battery_pct + 0.5)
        return {
            "temp_c": round(temp, 2),
            "on_mains": self.on_mains,
            "battery_pct": round(self.battery_pct, 1),
            "current_ma": round(self._rng.gauss(900 if self.on_mains else -750, 40)),
            "voltage_mv": round(self._rng.gauss(12400 if self.on_mains else 11900, 30)),
        }

    def describe(self) -> str:
        return "SYNTHETIC (made-up values; simulator and tests only)"
