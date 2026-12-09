#!/usr/bin/env bash
# Point the ESP32 at a different Wi-Fi network (for example: from the bench network to the
# iPhone's Personal Hotspot) without re-deploying the firmware.
#
# Asks for the network name and password on the terminal (the password is not echoed and is
# never printed, logged or passed on a command line), updates device/esp32/config.json, copies
# only that file to the board and restarts it.
#
#   scripts/esp32-wifi.sh                      # hotspot: gateway guard set to 172.20.10.1
#   scripts/esp32-wifi.sh --gateway 10.0.0.1   # a bench network with that gateway
#   ESP32_PORT=/dev/cu.usbserial-XXXX scripts/esp32-wifi.sh
#
# The gateway guard is what keeps the board from reporting over the wrong network: it refuses
# to send unless the network's gateway is the one named here.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CFG="$ROOT/device/esp32/config.json"
PORT="${ESP32_PORT:-/dev/cu.usbserial-0001}"
MP="${MPREMOTE:-$ROOT/device/.venv/bin/mpremote}"
GATEWAY="172.20.10.1"

fail() { echo "wifi: FAIL: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --gateway) [[ $# -ge 2 ]] || fail "--gateway needs a value"; GATEWAY="$2"; shift 2 ;;
    -h|--help) sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) fail "unknown argument: $1" ;;
  esac
done

[[ "$GATEWAY" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || fail "--gateway must be an IPv4 address (the guard cannot be turned off; the firmware always checks it)"
[[ -t 0 ]] || fail "run this in a terminal: it asks for the Wi-Fi password and will not read it from a pipe"
[[ -x "$MP" ]] || fail "mpremote not found at $MP (create the device venv first)"
[[ -f "$CFG" ]] || fail "config.json missing: run the first-time setup in the README, then scripts/esp32-deploy.sh"
[[ -e "$PORT" ]] || fail "no board at $PORT (set ESP32_PORT)"

read -r -p "Wi-Fi network name (SSID): " SSID
[[ -n "$SSID" ]] || fail "empty network name"
read -r -s -p "Wi-Fi password (not shown): " PASSWORD
echo
[[ -n "$PASSWORD" ]] || fail "empty password"

# The values travel in the environment of this one child process, not on a command line.
FL_SSID="$SSID" FL_PASSWORD="$PASSWORD" FL_GATEWAY="$GATEWAY" python3 - "$CFG" <<'PY'
import json
import os
import sys

path = sys.argv[1]
ssid, password, gateway = os.environ["FL_SSID"], os.environ["FL_PASSWORD"], os.environ["FL_GATEWAY"]
notes = []
try:
    ssid.encode("ascii")
except UnicodeEncodeError:
    notes.append(
        "the network name has non-ASCII characters (a curly apostrophe in a name like \"Sam's iPhone\" is the usual one); "
        "many ESP32 Wi-Fi stacks cannot join such a name. Rename the phone to plain ASCII if the join fails."
    )
if not 8 <= len(password) <= 63:
    notes.append("a WPA2 password is 8 to 63 characters; this one is not")
with open(path) as f:
    cfg = json.load(f)
cfg["wifi_ssid"], cfg["wifi_password"] = ssid, password
cfg["expected_gateway"] = gateway
tmp = path + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
os.replace(tmp, path)
for note in notes:
    print("wifi: note: " + note)
print("wifi: config.json updated (gateway guard: %s)" % gateway)
PY
unset PASSWORD

if ! "$MP" connect "$PORT" fs cp "$CFG" ":config.json" >/dev/null 2>&1; then
  fail "could not copy config.json to the board at $PORT. Is another program holding the serial port (a serial monitor, mpremote repl)? Close it and run this again; config.json on this computer is already updated."
fi
echo "wifi: copied config.json to the board (contents not printed)"
"$MP" connect "$PORT" reset >/dev/null 2>&1 || true
echo "wifi: board restarted. Watch it join:  $MP connect $PORT repl   (Ctrl-] to leave)"
echo "wifi: expect wifi_joined, then path_ok. path_blocked means the network's gateway is not $GATEWAY."
