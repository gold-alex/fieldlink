import sys
from pathlib import Path

# Run from a checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# The ESP32 firmware core (flcore, bme280) is plain Python by design and is
# imported unchanged here, so pytest covers it without hardware.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "esp32"))

REPO = Path(__file__).resolve().parents[2]
VECTORS = REPO / "schema" / "vectors"
