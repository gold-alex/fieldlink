#!/usr/bin/env bash
# Copy the FieldLink ESP32 firmware (and config.json) to the board over USB.
#
# Refuses to run when config.json is missing or still has REPLACE_WITH_
# placeholders, and never prints any config value (certainly not the secret).
#
#   scripts/esp32-deploy.sh                 # uses /dev/cu.usbserial-0001
#   ESP32_PORT=/dev/cu.usbserial-XXXX scripts/esp32-deploy.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ESP32="$ROOT/device/esp32"
PORT="${ESP32_PORT:-/dev/cu.usbserial-0001}"
MP="${MPREMOTE:-$ROOT/device/.venv/bin/mpremote}"
CFG="$ESP32/config.json"

fail() { echo "deploy: FAIL: $*" >&2; exit 1; }

[[ -x "$MP" ]] || fail "mpremote not found at $MP (create the device venv first)"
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

for f in flcore.py flapp.py bme280.py storage.py main.py selftest.py; do
  [[ -f "$ESP32/$f" ]] || fail "missing device/esp32/$f"
  "$MP" connect "$PORT" fs cp "$ESP32/$f" ":$f" >/dev/null
  echo "deploy: copied $f"
done

"$MP" connect "$PORT" fs cp "$CFG" ":config.json" >/dev/null
echo "deploy: copied config.json (contents not printed)"

CA="$(python3 -c 'import json,sys,os; print(os.path.basename(json.load(open(sys.argv[1])).get("ca_file","")))' "$CFG")"
if [[ -n "$CA" && -f "$ESP32/$CA" ]]; then
  "$MP" connect "$PORT" fs cp "$ESP32/$CA" ":$CA" >/dev/null
  echo "deploy: copied $CA"
else
  echo "deploy: WARNING: no local CA file at device/esp32/$CA - if ingest_url is https and the board does" >&2
  echo "deploy: WARNING: not already have it, TLS verification will fail at boot (see README)" >&2
fi

echo "deploy: done. Run: $MP connect $PORT run device/esp32/selftest.py   # or reset the board to start main.py"
