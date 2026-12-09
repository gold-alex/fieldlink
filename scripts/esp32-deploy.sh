#!/usr/bin/env bash
# Copy the FieldLink ESP32 firmware (precompiled .mpy) and config.json to the board.
#
# Compiles flcore, flapp, storage, bme280 and the agent module with mpy-cross,
# copies the .mpy files, and leaves main.py as a tiny stub. Removes stale .py
# copies of those modules from the board.
#
# Refuses to run when config.json is missing or still has REPLACE_WITH_
# placeholders, and never prints any config value.
#
#   scripts/esp32-deploy.sh                 # uses /dev/cu.usbserial-0001
#   ESP32_PORT=/dev/cu.usbserial-XXXX scripts/esp32-deploy.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ESP32="$ROOT/device/esp32"
PORT="${ESP32_PORT:-/dev/cu.usbserial-0001}"
MP="${MPREMOTE:-$ROOT/device/.venv/bin/mpremote}"
MPCROSS="${MPCROSS:-$ROOT/device/.venv/bin/mpy-cross}"
CFG="$ESP32/config.json"
TMPDIR="$(mktemp -d)"
trap 'rm -rf "$TMPDIR"' EXIT

fail() { echo "deploy: FAIL: $*" >&2; exit 1; }

[[ -x "$MP" ]] || fail "mpremote not found at $MP (create the device venv first)"
[[ -x "$MPCROSS" ]] || MPCROSS="$(command -v mpy-cross || true)"
[[ -x "$MPCROSS" ]] || fail "mpy-cross not found (install via 'uv add --dev mpy-cross' or put it on PATH)"
[[ -f "$CFG" ]] || fail "config.json missing: cp device/esp32/config.example.json device/esp32/config.json and fill it in"
grep -q "REPLACE_WITH" "$CFG" && fail "config.json still contains REPLACE_WITH_ placeholders - fill in every value first"

# Validate the config the same way the device will, printing only problem
# descriptions - never values.
python3 - "$CFG" <<'PY'
import json
import sys

cfg = json.load(open(sys.argv[1]))
problems = []
for key in ("wifi_ssid", "wifi_password", "ingest_url", "device_id", "device_kid", "device_secret", "ca_file"):
    if not cfg.get(key):
        problems.append(f"missing {key!r}")
secret = cfg.get("device_secret", "")
if secret and not (len(secret) == 64 and all(c in "0123456789abcdef" for c in secret)):
    problems.append("device_secret must be 64 lowercase hex as printed by `fieldlink provision`")
if not cfg.get("ingest_url", "").startswith("https://") and not cfg.get("allow_insecure_http"):
    problems.append("ingest_url is not https and allow_insecure_http is not true")
if cfg.get("ingest_url", "").startswith("http://"):
    print("deploy: note: allow_insecure_http is set - the device will send PLAIN HTTP (local dev only)")
if problems:
    print("deploy: FAIL: " + "; ".join(problems), file=sys.stderr)
    sys.exit(1)
PY

# Compile portable logic and agent module to .mpy.
for mod in flcore flapp storage bme280 flmain; do
  src="$ESP32/$mod.py"
  [[ -f "$src" ]] || fail "missing device/esp32/$mod.py"
  "$MPCROSS" -march=xtensawin -o "$TMPDIR/$mod.mpy" "$src"
  echo "deploy: compiled $mod.mpy"
done

# Copy compiled modules.
for mod in flcore flapp storage bme280 flmain; do
  "$MP" connect "$PORT" fs cp "$TMPDIR/$mod.mpy" ":$mod.mpy" >/dev/null
  echo "deploy: copied $mod.mpy"
done

# Copy the stub and self-test as .py.
for f in main.py selftest.py; do
  [[ -f "$ESP32/$f" ]] || fail "missing device/esp32/$f"
  "$MP" connect "$PORT" fs cp "$ESP32/$f" ":$f" >/dev/null
  echo "deploy: copied $f"
done

# Remove stale .py copies of compiled modules from the board.
for mod in flcore flapp storage bme280 flmain; do
  "$MP" connect "$PORT" fs rm ":$mod.py" >/dev/null 2>&1 || true
done
# Remove any differently-named stale agent module that might exist.
for stale in agent.mpy agent.py; do
  "$MP" connect "$PORT" fs rm ":$stale" >/dev/null 2>&1 || true
done

"$MP" connect "$PORT" fs cp "$CFG" ":config.json" >/dev/null
echo "deploy: copied config.json (contents not printed)"

# CA files named by the config: ca_file (required for https) and ca_fallback (optional).
while IFS= read -r CA; do
  [[ -n "$CA" ]] || continue
  if [[ -f "$ESP32/$CA" ]]; then
    "$MP" connect "$PORT" fs cp "$ESP32/$CA" ":$CA" >/dev/null
    echo "deploy: copied $CA"
  else
    echo "deploy: WARNING: no local CA file at device/esp32/$CA - if ingest_url is https and the board does" >&2
    echo "deploy: WARNING: not already have it, the agent stops at boot (scripts/esp32-ca.py fetches both files)" >&2
  fi
done < <(python3 -c 'import json,sys,os
c = json.load(open(sys.argv[1]))
for k in ("ca_file", "ca_fallback"):
    print(os.path.basename(c.get(k) or ""))' "$CFG")

echo "deploy: done. Run: $MP connect $PORT run device/esp32/selftest.py   # or reset the board to start main.py"
