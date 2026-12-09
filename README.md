# FieldLink

A starter kit for cellular telemetry on Telnyx: a device behind a Telnyx SIM reports sensor readings to a backend that runs entirely on Telnyx Edge Compute, and an operator can tell within a minute whether a quiet device is a device problem, a backend problem or a SIM problem.

It is my submission for the Telnyx "Connected Devices: IoT & Wireless" challenge. The use case is an unattended room or enclosure that has to stay in range (a cold room, a pump house, a cabinet of electronics): an ESP32 with a BME280 reports temperature, humidity and pressure, and the backend raises an alert when the temperature stays above a threshold.

```
 BME280 ─▶ ESP32 ───────▶ iPhone hotspot ─▶ Telnyx mobile core ─▶ telemetry-ingest ─▶ Device actor
           (MicroPython,   (Telnyx eSIM,                           (Edge Function,     (one per device:
            outbox in       APN data00.telnyx)                      HMAC auth,          dedupe, window,
            flash)                                                  validation)         alerts, watchdog)
                                                                          │                    ▲
                                                                          ▼                    │ shared actor
                                                                    Telnyx KV            fleet-api ─▶ Telnyx Wireless API
                                                                    (registry, config,   (dashboard, metrics, diagnose,
                                                                     SIM status cache)    SIM enable / disable / standby)
```

There are two device implementations that speak the same protocol. The **ESP32 firmware** (`device/esp32`, MicroPython) is the demo device. The **laptop agent** (`device/fieldlink`, CPython, no dependencies) runs on a Mac or a Linux board, counts every byte it puts on the wire, and is the instrument the benchmark uses; it also carries the simulator and the admin CLI.

## Status

> The backend is deployed and the URLs below are live. The benchmark ran over the Telnyx eSIM on 2026-12-09 ([BENCHMARK.md](BENCHMARK.md)); the traffic carried the SIM's own session address and left through Telnyx's network, and the SIM's data counter posted the usage only when the data session was closed (75.4 MB for the afternoon, most of it the phone's own traffic). A second run with the session closed around it puts the SIM's bill between about 1.4 and 2.45 times the bytes the device counts.

| | |
|---|---|
| Live ingest URL | `https://telemetry-ingest-38c48e0d-a.telnyxcompute.com/v1/telemetry` (`GET /health` answers `ok`) |
| Dashboard | `https://fleet-api-22240356-8.telnyxcompute.com/` (needs the admin token) |
| Reviewer access | A device credential and the admin token are shared privately on request; neither is in this repository. |

What has been verified, and where:

| Claim | How it is checked | State |
|---|---|---|
| Ingest handles duplicates, out-of-order, bursts and malformed input | 369 backend tests; 13 simulator scenarios (117 assertions) against the two function entry points | passing locally and in CI |
| Device agent survives dead zones, retries and restarts without losing or repeating a `seq` | 465 device tests (laptop agent and ESP32 firmware logic), including TLS on loopback | passing locally and in CI |
| The same code works on Telnyx Edge Compute (actor alarms, shared actor, KV, Wireless API binding) | deploy, then `./fieldlink sim all --slow` against the live URLs | passed on the deployed functions on 2026-12-09: 16 scenarios, 129 checks, the MQTT scenario included, from an ordinary internet connection (not over the SIM). Details in [docs/FIELD-NOTES.md](docs/FIELD-NOTES.md) |
| Telemetry travels over the Telnyx SIM | the device's gateway guard, the SIM's live data session, and the source address of traffic through the hotspot matched against the SIM's connectivity log (see "How you know it really went over cellular") | shown on 2026-12-09 for the benchmark and for a 20-minute run of the board (122 readings, none lost): traffic through the phone's hotspot arrived from the address in this SIM's own connectivity log and left through Telnyx's network. Evidence in [docs/FIELD-NOTES.md](docs/FIELD-NOTES.md), "Proof the telemetry went over cellular" |
| Benchmark numbers | [BENCHMARK.md](BENCHMARK.md) | two runs over the SIM on 2026-12-09, 760 requests in 7 cells each, all succeeded, the second reproducing the first's bytes per reading to within 3%, raw data in `bench/results/`. The keep-alive probe was shortened to one trial at five gaps (a connection idle for 60 s survived, 90 s did not). SIM side: usage posts only when a data session closes. A rerun with the session closed around each run gives the comparison: the SIM billed 12.39 MB where the harness counted 5.07 MB, 2.45 times at most and about 1.4 times after the idle control's rate is subtracted |

## Try it in five minutes, with no hardware and no account

Needs Node 22.12+ (CI uses 24) and Python 3.11+.

```bash
git clone https://github.com/gold-alex/fieldlink.git && cd fieldlink
cd edge && npm ci && npm run dev          # terminal 1: local backend
```

`npm run dev` runs the two real function entry points against in-memory stand-ins for the actor runtime, KV and the Wireless API. It prints a dashboard link and the environment to use:

```
FieldLink local backend (in-memory fakes; not the Telnyx platform)
  ingest     http://127.0.0.1:8787/v1/telemetry
  mqtt       ws://127.0.0.1:8787/v1/mqtt
  dashboard  http://127.0.0.1:8788/#token=local-dev-admin-token
```

```bash
# terminal 2
export INGEST_URL=http://127.0.0.1:8787 FLEET_API_URL=http://127.0.0.1:8788 FLEET_ADMIN_TOKEN=local-dev-admin-token

./fieldlink sim stream --overtemp-at 20 --powerloss-at 50   # a pretend device; watch the dashboard
./fieldlink sim all                                          # 13 end-to-end scenarios, about 2 s
```

`sim stream` sends synthetic readings as a device named `sim-demo` and injects an over-temperature excursion and a power cut on a timer. `sim all` is the test suite for the claims in this README:

```
simulator run e3e7e8 against http://127.0.0.1:8787
  normal: In-order readings, one per request: each accepted once, state matches.
    -> passed (10/10 checks)
  duplicates: A device that never saw the response sends the same reading again.
    -> passed (6/6 checks)
  reorder: Readings arrive out of order: late ones are kept, not dropped as 'old'.
    -> passed (8/8 checks)
  burst: A backlog flushed after a dead zone, with the retries racing each other.
      note  750 readings in 9 concurrent requests took 12 ms
    -> passed (7/7 checks)
  ...
13 scenarios passed (117 checks)
```

Both commands work unchanged against a deployed backend: point the three variables at it.

## Zero to a first real reading over cellular, in about 15 minutes

### Hardware and what you need

| | | As run |
|---|---|---|
| Telnyx account | with a payment method, and an API key for the `telnyx-edge` CLI | |
| SIM | A Telnyx eSIM: Mission Control → Wireless → SIM Cards → buy an eSIM. Put it in a SIM card group with a small data limit so a mistake cannot run up a bill | eSIM in a SIM card group limited to 512 MB |
| Cellular router | An unlocked, eSIM-capable iPhone sharing its Telnyx line through Personal Hotspot. Any LTE router or modem that takes a Telnyx SIM takes its place without code changes (set `expected_gateway` on the board, or `--cellular-gateway` on the laptop agent, to its LAN address) | iPhone 15, iOS 27.2.1 |
| Device and sensor | An ESP32 dev board with a BME280 (temperature, humidity, pressure) on I2C, running MicroPython. Four jumper wires | Inland ESP32 dev board (ESP32-D0WD-V3), MicroPython v1.29.0 `ESP32_GENERIC`, BME280 at I2C address `0x77` |
| Link between them | The hotspot's Wi-Fi. The ESP32 radio is 2.4 GHz only, so the phone needs "Maximize Compatibility" on | as described |
| Laptop | Flashes the board, runs the admin CLI and the dashboard, and runs the benchmark (joined to the phone's hotspot for that, behind a packet filter that keeps its own background traffic off the SIM). It is not in the telemetry path of the demo | MacBook Pro (Mac14,9), macOS 26.6.2 |
| Tools | Node 22.12+, Python 3.11+, [`telnyx-edge`](https://developers.telnyx.com/docs/edge-compute) 0.8.0+ | |

**About using a phone as the router.** The brief asks for a dev board with a modem or a cellular router with a sensor behind it, and lists a phone as a fallback. I asked, and was approved to use an iPhone as the router. The shape is the one the brief wants (a sensor device behind a cellular gateway, with device code that knows nothing about the modem), but a phone hides things a real modem would show: there are no AT commands, the radio technology cannot be chosen (an iPhone does not do LTE-M or NB-IoT, so there is no PSM or eDRX to measure), signal strength can only be read off Field Test Mode by eye, and the router sends traffic of its own over the same SIM. Where the modem cannot be asked, this kit asks the network: `./fieldlink sim-sessions <device>` prints the radio technology, serving network and APN that Telnyx recorded for the SIM.

### 1. Put the eSIM on the phone (about 5 minutes)

1. iPhone: Settings → Cellular → Add eSIM → Use QR Code, and scan the activation code from the Telnyx portal. The code is single-use, so install it on the phone you will demo with.
2. Settings → Cellular → select the Telnyx line → turn **Data Roaming on**. A Telnyx SIM attaches to partner networks, so with roaming off it registers and then passes no data.
3. Same screen → Cellular Data Network → set the APN to `data00.telnyx` under **Cellular Data** and leave the other fields empty. Set the same APN under **Personal Hotspot** on that screen: iOS does not offer Personal Hotspot on a line that has no hotspot APN. If there is still no data, restart the phone; Telnyx's own APN guide says some devices need it.
4. Settings → Cellular → Cellular Data → choose the Telnyx line, and turn **Allow Cellular Data Switching off**. With it on, the phone quietly uses your everyday line whenever the Telnyx line has no data, and the telemetry leaves over the wrong SIM without anything on the laptop changing.
5. On the Telnyx line, set Data Mode to **Low Data Mode**. The phone sends its own traffic over the same SIM, and this keeps it small.
6. Make sure the phone itself is **not joined to a Wi-Fi network** (forget the network or turn Auto-Join off for it). Personal Hotspot only ever shares the cellular connection, never the phone's Wi-Fi, so this is for the record and for the brief, which asks for Wi-Fi off; the Wi-Fi radio has to stay on to host the hotspot for the ESP32.
7. Settings → Personal Hotspot → Allow Others to Join, and turn **Maximize Compatibility on** (the ESP32 is 2.4 GHz only). Settings → General → About → Name: plain ASCII, no apostrophe. iOS writes a name like "Sam's iPhone" with a curly apostrophe, and that network name is one many ESP32 Wi-Fi stacks cannot join.
8. Only for the laptop agent and the benchmark: make the phone the laptop's only network, by joining the hotspot's Wi-Fi with Ethernet unplugged, or by cable with Wi-Fi off (an "iPhone USB" service appears in System Settings → Network). On the Telnyx line used here the cable never handed the Mac an address and the benchmark ran over the hotspot's Wi-Fi. Either way, stop the laptop's own background traffic first: with the phone as its only route this Mac sent 2.6 MB in ten seconds.

> **Check which line carries the data.** On a dual-SIM phone the hotspot comes up, the board joins it and the Telnyx SIM shows a live data session while the phone's other line carries every byte. That happened here for a whole morning. After step 5, open a what-is-my-address page on the phone with Wi-Fi off: the provider it names should be Telnyx. The full account is in [docs/FIELD-NOTES.md](docs/FIELD-NOTES.md).

Note the SIM's id (a UUID, shown in the portal and returned by `GET /v2/sim_cards`). It is what ties the device to its SIM in the registry. Check that the SIM is enabled and readable before going further:

```bash
curl -s https://api.telnyx.com/v2/sim_cards/$SIM_CARD_ID -H "Authorization: Bearer $TELNYX_API_KEY" \
  | jq '.data | {status, live_data_session, current_billing_period_consumed_data, data_limit}'
```

### 2. Deploy the backend (about 5 minutes)

```bash
telnyx-edge auth login
scripts/bootstrap-telnyx.sh
```

The script is idempotent and prints each step: it creates the KV namespace, two secrets (`DEVICE_MASTER_KEY_K1`, `FLEET_ADMIN_TOKEN`), registers both functions, creates the Telnyx API binding, writes the resulting ids into the two `telnyx.toml` files, runs `telnyx-edge ship` for each function and writes the URLs and the admin token to `.env`. Both manifests are committed holding the ids of the deployment in "Status" above: the script keeps an id only if the account you are logged in to owns it and otherwise creates yours and writes it in (`scripts/test-bootstrap-account.sh` runs exactly that case against a stand-in CLI).

The steps the script automates are listed at the top of the file, in case one of them needs doing by hand.

```bash
curl -s "$INGEST_URL/health"      # -> ok
```

### 3. Register the device and send (about 5 minutes)

Wire the BME280 to the board (VIN to 3V3, GND to GND, SCK to GPIO 22, SDI to GPIO 21). The board tools go in the device environment (they are for the laptop that flashes the board; the agent itself still needs nothing):

```bash
cd device && python3 -m venv .venv && .venv/bin/pip install mpremote==1.29.0 mpy-cross==1.29.0.post2 esptool==5.7.0 && cd ..
```

If the board does not run MicroPython v1.29.0 yet, download the `ESP32_GENERIC` v1.29.0 `.bin` from <https://micropython.org/download/ESP32_GENERIC/> and flash it as that page describes (this erases the board):

```bash
device/.venv/bin/esptool --port /dev/cu.usbserial-0001 erase-flash
device/.venv/bin/esptool --port /dev/cu.usbserial-0001 --baud 460800 write-flash 0x1000 ESP32_GENERIC-<date>-v1.29.0.bin
```

Then:

```bash
./fieldlink provision esp32-01 --sim <sim_card_id>     # registers the device, maps it to its SIM, prints its secret once
cp device/esp32/config.example.json device/esp32/config.json
```

Fill in `config.json` (it is git-ignored): the hotspot's name and password, `https://<ingest host>/v1/telemetry`, the device id and the secret just printed. Run `scripts/esp32-ca.py <ingest host>` to save the two CA certificates the board will trust (details under "ESP32 + BME280 device" below; TLS verification is mandatory). Then copy everything to the board and check it:

```bash
scripts/esp32-deploy.sh
device/.venv/bin/mpremote connect /dev/cu.usbserial-0001 exec "import selftest"    # 7 PASS lines, no network needed
device/.venv/bin/mpremote connect /dev/cu.usbserial-0001 repl                       # the board restarts and starts reporting
```

The board logs one JSON object per line. These lines are from this board against the deployed ingest function, **over lab Wi-Fi with its gateway guard set to that network** (the same lines from the run over the SIM are in [docs/FIELD-NOTES.md](docs/FIELD-NOTES.md)); the clock reads 2000-01-01 until NTP answers:

```
{"evt": "wifi_joined", "ip": "10.0.0.176", "gateway": "10.0.0.1", "rssi": -64, "ts": "2000-01-01T00:00:07Z", ...}
{"evt": "heap_pinned", "py_heap_grew": 20484, "py_total": 75904, "idf_free": 63464, "idf_largest": 61440, ...}
{"evt": "agent_start", "device_id": "esp32-01", "sensor": "BME280 on I2C 0x77", "tls": true, "expected_gateway": "10.0.0.1", "next_seq": 494, "epoch": 1796780412, "interval_s": 15.0, ...}
{"evt": "ntp_synced", "attempt": 1, "unix_s": 1796784509, "ts": "2026-12-09T02:48:29Z", ...}
{"evt": "sent", "status": 200, "n": 1, "seq_min": 494, "seq_max": 494, "accepted": 1, "duplicate": 0, "pending": 0, "rtt_ms": 2423, "wire_up": 439, "wire_down": 38, "ts": "2026-12-09T02:48:31Z", ...}
```

Open the dashboard URL from `.env`, paste the admin token, and the device is there with its temperature, humidity and pressure. To see a state change, set the alert threshold just above the room (`./fieldlink state esp32-01` shows the current `temp_c`; `./fieldlink config temp_high_c=<that + 2> temp_clear_c=<that + 1>`) and hold the sensor between two fingers: `over_temp` is raised after three consecutive readings above the threshold and cleared after three at or below `temp_clear_c`. [docs/DEMO.md](docs/DEMO.md) is the full script.

`scripts/esp32-wifi.sh` moves the board between networks (bench Wi-Fi and the hotspot) without a redeploy.

**A laptop as the device instead.** The CPython agent needs no board: on a Mac its sensor is the battery controller (pack temperature, charger contact, charge, current), on Linux the `linux_sysfs` driver. Put the laptop on the phone's hotspot as in step 8, then:

```bash
./fieldlink provision mbp-field-01 --sim <sim_card_id> >> .env
./fieldlink doctor --require-cellular
./fieldlink run --require-cellular
```

`doctor` checks the sensor, the route, the credentials and the backend in that order, and with `--require-cellular` does not contact the backend at all when the route check fails. If `backend` fails with `CERTIFICATE_VERIFY_FAILED` on a Python installed from python.org, run the `Install Certificates.command` that ships in its Applications folder; Homebrew and system Pythons do not need it. This agent is what [BENCHMARK.md](BENCHMARK.md) measures with.

### How you know it really went over cellular

Two independent checks and one manual condition, because "it works" does not prove which path it took:

1. **On the device:** the ESP32 has one network interface and joins one network. Before every send its gateway guard compares that network's gateway with `expected_gateway` (`172.20.10.1` on every iPhone hotspot) and refuses to transmit on a mismatch: readings queue in flash and the log says `path_blocked`. The laptop agent has more ways to go wrong, so its `--require-cellular` does more: it reads the default route before every send and refuses to transmit unless the gateway is the hotspot's (`--cellular-gateway` for another router). If the laptop wanders back to Wi-Fi, readings queue instead of leaking out the wrong way. The default route only speaks for IPv4 and for the instant it was read, so with the guard on the agent also resolves IPv4 addresses only (macOS keeps a separate IPv6 default route, which can still point at home Wi-Fi) and checks every connection after opening it: its source address must be the one this machine holds on the link to the phone, or it is closed before any telemetry is written. A VPN or a reconnect in the middle of a request cannot carry a reading out another way.
2. **On the phone:** it is joined to no Wi-Fi network, so the hotspot has nowhere to send traffic except the Telnyx line. This one is a condition you set, not something the software can observe.
3. **On the SIM:** `live_data_session` is `connected` and the SIM's data counter moves once a data session has closed. `./fieldlink diagnose <device>` shows both, and warns if readings are arriving while the mapped SIM is carrying no data. Neither is proof by itself: on a dual-SIM phone the session stays up while the other line carries the data, and on this SIM the counter posts usage when a data session ends, not while it is open: here it stayed flat through an hour of real traffic and jumped within a minute of the session being closed. `./fieldlink sim-sessions <device>` prints the network's own log for the SIM: each registration and data session with its radio technology, serving network (MCC-MNC), APN and assigned address. The device cannot write to that log.

The gateway check proves only the first hop, which is why the SIM-side check exists. The backend cannot help here: Edge Compute does not pass the caller's address to a function (`x-forwarded-for` carries platform-internal addresses), so the ingest log deliberately records no source IP. What settled it in practice was the source address: traffic through the hotspot arrives from the address in the SIM's own connectivity log. [docs/FIELD-NOTES.md](docs/FIELD-NOTES.md), "Proof the telemetry went over cellular", has the run.

## Telemetry schema

`POST /v1/telemetry`, `Content-Type: application/json`. The source of truth is [schema/telemetry.v1.schema.json](schema/telemetry.v1.schema.json); both implementations are tested against the vectors in [schema/vectors/](schema/vectors/).

```json
{
  "v": 1,
  "device_id": "esp32-01",
  "epoch": 1796780412,
  "sent_ts": 1796791020950,
  "acks": ["3f9c1a2b7d10"],
  "readings": [
    { "seq": 928, "ts": 1796791020000, "temp_c": 20.71, "humidity_pct": 36.6, "pressure_hpa": 836.7 }
  ]
}
```

| Field | Required | Meaning |
|---|---|---|
| `v` | yes | Schema version. `1`. |
| `device_id` | yes | 1 to 64 of `A-Z a-z 0-9 . _ -`. Must equal the id in the signature. |
| `readings` | yes | 1 to 100 readings. A backlog goes out as batches, not as 100 requests. |
| `readings[].seq` | yes | Device-side counter, strictly increasing within an `epoch`, persisted across restarts. |
| `readings[].ts` | yes | Device clock at sampling time, Unix milliseconds. |
| `readings[].temp_c` | yes | Temperature in °C, −90 to 200. |
| `readings[].on_mains` | no | `true` while external power is present; omitted by devices with no mains/battery sensor. |
| `readings[].humidity_pct` | no | Relative humidity in percent, 0 to 100 (BME280 or similar). |
| `readings[].pressure_hpa` | no | Barometric pressure in hPa, 300 to 1100 (BME280 or similar). |
| `readings[].battery_pct`, `current_ma`, `voltage_mv` | no | Battery charge, pack current (negative while discharging), pack voltage (sent by the laptop agent). |
| `epoch` | no (0) | Identifies one run of the `seq` counter. A device that loses its counter starts a new, larger epoch. |
| `sent_ts` | no | Device clock at send time. Lets the backend measure the device's clock error and tell an old reading from a wrong clock. |
| `acks` | no | Ids of downlink commands the device has applied. |

Unknown fields are rejected rather than ignored, so a typo in firmware fails loudly on the first request instead of silently dropping a metric. A single reading may also be sent flat (`{"v":1,"device_id":"d1","seq":7,"ts":...,"temp_c":21.5,"on_mains":true}`).

Responses:

| Status | Body | The device should |
|---|---|---|
| 200 | `{"ok":true,"accepted":2,"duplicate":1,"rejected":[{"seq":9,"reason":"temp_c out of range [-90, 200]"}],"alerts":["power_lost"],"cmds":[...]}` | Drop everything it sent from its outbox. `rejected`, `alerts` and `cmds` appear only when non-empty. |
| 200 | `{"ok":true,"accepted":0,"duplicate":0,"stale_epoch":3,"epoch":1765152000}` | Keep what it sent. Nothing was stored: the backend holds a newer sequence `epoch` than the one in the request (the device re-created its counter while its clock was behind). Move to an epoch above the one named and send again; the stock agent does this on its own. |
| 400 | `{"ok":false,"error":"schema","details":[...],"req_id":"..."}` | Not retry. The request can never succeed. |
| 401 | `{"ok":false,"error":"unauthorized",...}` | Keep its readings and fix its credentials. Every authentication failure returns this same body. |
| 403 | `{"ok":false,"error":"device_disabled",...}` | Keep its readings. An operator disabled the device. |
| 413 | `{"ok":false,"error":"payload_too_large",...}` | Send smaller batches. The limit is 64 KiB. |
| 503 | `{"ok":false,"error":"actor_unavailable",...}` + `Retry-After` (also `registry_unavailable`) | Retry with backoff. The fault is on the backend's side and nothing was recorded. |

## Auth scheme

Per-device HMAC-SHA256 over the exact bytes of the request body. The header is checked before any of the body is read, the body is read with a hard 64 KiB cap whether or not it declares a length, and the signature is verified before the bytes are decoded or parsed.

```
Authorization: TLM1 <device_id>:<kid>:<base64url(signature)>

signature     = HMAC_SHA256(device_secret, "TLM1\n" + device_id + "\n" + kid + "\n" + body)
device_secret = HMAC_SHA256(master_key[kid], "tlm1:device:" + device_id + ":" + key_gen)
```

Device secrets are derived, not stored. The backend holds one master key per `kid` as a Telnyx secret and nothing per device; the KV registry entry for a device holds its `kid` and `key_gen` (both non-secret) and its `sim_card_id`. A leaked registry reveals no keys, and a leaked device secret compromises one device.

**One POST by hand**, with nothing but `curl` and `openssl` (set `INGEST_URL`, `DEVICE_ID` and `DEVICE_SECRET` from `./fieldlink provision`):

```bash
BODY='{"v":1,"device_id":"'$DEVICE_ID'","readings":[{"seq":0,"ts":'$(date +%s)'000,"temp_c":21.5,"on_mains":true}]}'
SIG=$(printf 'TLM1\n%s\n%s\n%s' "$DEVICE_ID" k1 "$BODY" \
  | openssl dgst -sha256 -mac HMAC -macopt "hexkey:$DEVICE_SECRET" -binary | openssl base64 -A | tr '+/' '-_' | tr -d '=')
curl -s -X POST "$INGEST_URL/v1/telemetry" -H "Authorization: TLM1 $DEVICE_ID:k1:$SIG" --data-binary "$BODY"
# {"ok":true,"accepted":1,"duplicate":0}      run it again: {"ok":true,"accepted":0,"duplicate":1}
```

**Rotation**, at two levels and with no redeploy for the common one:

- *One device* (lost, cloned, decommissioned): `./fieldlink rotate <device>` increments `key_gen` in KV and prints the new secret. The old secret stops verifying when ingest's 30-second registry cache expires. `sim rotate` tests exactly this. Deleting a device and registering the same id again continues from its last `key_gen` (a small `retired/<id>` KV entry remembers it), so a revoked secret is never issued a second time.
- *The master key*: add `DEVICE_MASTER_KEY_K2`, ship, re-provision devices with `kid=k2` at their own pace while both keys are loaded, then delete `K1`. A device's registry entry names the one `kid` it may use, so a device that has moved to `k2` cannot be reached with `k1` any more.

**Deliberate choices:**

- *No timestamp freshness window.* A device that sat in a dead zone legitimately delivers hours-old signed requests. A freshness check would reject precisely the traffic store-and-forward exists for. Replay is neutralised one layer down: a replayed request carries `seq` values the actor has already processed, and counts as a duplicate.
- *Uniform 401.* Unknown device, wrong key, wrong `kid`, a `kid` this deployment has no master key for, and a malformed header are indistinguishable from outside, so the endpoint cannot be used to enumerate device ids. The real reason is in the ingest log.
- *Validation before the actor.* An unauthenticated request never creates actor state; `sim badauth` asserts it.

HMAC with a shared secret was chosen over mTLS or signed JWTs because it runs on anything (a microcontroller can compute HMAC-SHA256), costs 43 bytes per request, and needs no certificate lifecycle on the device. The trade-off is that the backend can forge device messages; for a single-tenant fleet that is acceptable.

## The four hard inputs

| Input | What happens | Proof |
|---|---|---|
| **Duplicate** (lost response, device retries) | Counted as `duplicate`, answered 200 so the device stops retrying. State is unchanged. | `sim duplicates`; 50 racing copies in `edge/test/actor.test.ts` |
| **Out of order** (late reading after a newer one) | Accepted as `late` if its `seq` is a known gap; stored in `seq` order; "latest" stays the highest `seq`. | `sim reorder`; `edge/test/device-state.test.ts` |
| **Burst** (backlog after a dead zone) | Up to 100 readings per request, applied in one actor turn. Alerts are evaluated per reading in `seq` order and stamped with device time, so an excursion that began and ended inside the dead zone is still recorded. | `sim burst` (750 readings, 9 concurrent requests, exact counts) |
| **Malformed** | Envelope errors are 400 with a reason. A bad reading inside a good batch is rejected individually and the rest are accepted, so one corrupt reading cannot wedge a backlog. | `sim malformed`; `schema/vectors/` |

The challenge's sample actor drops anything with `seq <= lastSeq`. That one comparison loses every late reading (they look "old") and, after a device reset, every reading until the counter climbs past its previous value. Here the actor keeps `max_seq` plus a bounded sorted list of the `seq` values it has not seen yet, and an `epoch`:

- `seq > max_seq`: accept; any skipped values become open gaps.
- `seq` is an open gap: accept as late and close the gap.
- otherwise: duplicate.
- a larger `epoch`: the device restarted its counter; reset tracking instead of discarding its readings.
- the first `seq` ever seen sets the baseline, so a device that joins at `seq` 5000 does not report 5000 missing readings.

Memory is bounded: at most 256 open gaps, and a gap more than 4096 behind is given up on and counted as `lost`.

**Clock skew.** If `sent_ts` disagrees with server time by more than `max_clock_skew_s`, the device clock is wrong rather than the reading old, and each reading's time is rebuilt as server receive time minus the reading's age (`sent_ts − ts`). The original `ts` is kept alongside. A reading that is hours old with an accurate `sent_ts` is a backlog, and is left alone. `sim skew` sends readings from a device that believes it is the year 2000.

## Where state lives, and why

| | Holds | Why there |
|---|---|---|
| **Edge Function** `telemetry-ingest` | Nothing between requests. Size cap, signature check, schema validation, config lookup, one actor call. | Everything here can be decided from the request plus cached read-mostly data, so it scales out freely and a bad request costs almost nothing. |
| **Stateful Actor** `Device`, one per `device_id` | Latest reading, rolling window of 60, last seen, highest `seq` and open gaps, alert state, counters, command queue, the watchdog alarm. One storage key, so every update commits or does not. | Everything that is read, modified and written back per reading. An actor runs one call at a time, which is the entire dedupe correctness argument: two copies of a reading cannot both observe "not seen yet". |
| **Telnyx KV** | `device/<id>` registry (`sim_card_id`, `kid`, `key_gen`, `enabled`), `config/fleet` (thresholds, reporting interval, feature flags), `sim/<id>` SIM status cache with a 60 s TTL. | Read on every request, written by an operator a few times a day, fine if a change takes seconds to spread. Last-write-wins is acceptable for all three. KV is not used for anything that needs read-modify-write. |

The actor is **shared**: `telemetry-ingest` owns the type and ships the class; `fleet-api` declares the same type with a reference binding and ships no class at all, so both functions reach the same instances. `npm run bundle` fails CI if the class ever ends up in the `fleet-api` bundle.

Config reaches the actor as an argument of each ingest call, not as actor state, so changing a threshold in KV (`PUT /v1/config`) takes effect within the 15-second config cache and needs no deploy and no migration.

## Observability

**One structured log line per ingest call**, whatever the outcome:

```json
{"ts":"2026-12-09T08:14:15.550Z","level":"info","component":"telemetry-ingest","evt":"ingest","req_id":"f161c1c58504","device_id":"esp32-01","transport":"https","status":200,"outcome":"accepted","latency_ms":44,"bytes_in":174,"n":1,"seq":2980,"epoch":1796780412,"kid":"k1","accepted":1,"late":0,"duplicate":0,"stale_epoch":0,"rejected":0,"lag_ms":1691,"lag_oldest_ms":1691,"skew_ms":1596}
```

`outcome` is `accepted`, `duplicate`, `rejected`, `mixed` or `error`. Rejections carry a `reason`; the same `req_id` is returned to the device, so a device-side log line can be matched to its server-side one. (This example is from the local backend.)

**Signals beyond logs:**

| Signal | Where | What it tells you |
|---|---|---|
| Last seen / staleness per device | actor → dashboard, `fieldlink_device_staleness_seconds` | Is it reporting? |
| Readings per minute | `fieldlink_device_readings_last_minute` | Is it reporting at the rate it should? |
| Ingest lag p50 / p95 | `fieldlink_device_ingest_lag_ms` | Server receive time minus device timestamp. Rises when the link is slow or the device is draining a backlog. |
| Duplicate rate | `fieldlink_device_duplicate_rate` | Responses are being lost on the way back (a flaky downlink looks like this). |
| Delivery rate, open gaps | `fieldlink_device_delivery_rate`, `fieldlink_device_gaps_open` | Readings that were sampled and never arrived. |
| SIM data used vs limit | `fieldlink_sim_consumed_megabytes`, `fieldlink_sim_data_limit_megabytes` | How close the SIM is to cutting itself off. |
| Ingest canary | `fieldlink_ingest_canary_ok` | A signed probe through the public ingest URL, all the way into an actor and back. |

`GET /metrics` on `fleet-api` serves these in Prometheus text format. The dashboard at `/` shows the same per device, and the platform's own view is one command away: `telnyx-edge logs telemetry-ingest --tail`, `telnyx-edge metrics telemetry-ingest`, `telnyx-edge actors logs Device --tail`.

### "The device went quiet." Which of three things is it?

`./fieldlink diagnose <device>` (or the dashboard, or `GET /v1/devices/<id>/diagnose`) answers in one call by checking one signal per layer, in the order that rules the most out:

| Question | Signal | If it fails, the verdict is |
|---|---|---|
| Is the backend working at all? | The canary: a signed reading sent through the public ingest URL right now | `ingest_down`. Silence says nothing about any device. |
| Is the SIM allowed to pass data? | Wireless API, read live: `status`, data used against the limit | `sim_not_enabled` or `sim_data_exhausted`. The device is probably fine. |
| Is the SIM on the network? | Wireless API: `live_data_session` | `no_data_session`. No coverage, or the router is off. |
| Is the backend turning the device away? | The registry entry and the actor's last refusal | `device_refused`. Disabled in the registry (403), payloads failing validation (400), or checking in without anything new being stored. |
| None of the above | | `device_silent`. Connectivity is healthy and the device still is not reporting. |

So the three cases the challenge asks about are separated like this:

- **(a) the device went silent:** canary passes, SIM is `enabled` with data left and a live session, last reading is older than the threshold → `device_silent`.
- **(b) ingest broke:** canary fails → `ingest_down`, for every device at once. The dashboard header shows it without opening any device.
- **(c) the SIM is disabled or out of data:** canary passes, SIM is `disabled` / `data_limit_exceeded` → `sim_not_enabled` or `sim_data_exhausted`. Seen on the real SIM for `disabled`. `standby` is deliberately not in this list: on Telnyx a SIM in `standby` can still connect (its own status text is "Will move to the enabled status once connected"), so a silent device on a `standby` SIM is diagnosed as the device.

The "within a minute" part comes from the actor's own alarm. Every reading re-arms it for `expected_interval_s × offline_after_missed + 5 s` (35 s by default). If it fires, the actor marks the device offline and records the event with nothing calling in, so staleness is detected by the backend rather than by someone noticing a flat chart.

When the device *is* reporting but its mapped SIM carries no data, the diagnosis says so too: that is telemetry arriving over the wrong network.

```
esp32-01: HEALTHY  (layer: none, confidence: high)
  Device is reporting on schedule.

  [ok ] device.last_seen         last reading 5s ago; offline threshold is 35s
  [ok ] ingest.canary            signed probe accepted end to end in 1219 ms
  [ok ] registry.device          enabled, key k1 generation 1
  [ok ] sim.status               enabled (Ready to connect to networks and consume data.)
  [BAD] sim.live_data_session    disconnected
  [ok ] sim.data_usage           0.00 MB of 512.00 MB (0%, limit from group)
  warning: readings are arriving while the mapped SIM is enabled with no data session: they are travelling over another network, the registry maps the wrong sim_card_id, or the SIM state has not caught up yet
```

(Output from the deployed backend on 2026-12-09, reading the real SIM through the Wireless API binding, while the board was on lab Wi-Fi and the eSIM had not attached yet. The warning is correct: those readings were not travelling over the SIM. [docs/DEMO.md](docs/DEMO.md) runs the same command with the board on the SIM.)

## Beyond the requirements

- **Heartbeat watchdog** on actor alarms, described above.
- **Downlink commands.** `./fieldlink command <device> set_interval seconds=60` queues a command in the actor; it rides back on the device's next ingest response, is re-sent until the device acknowledges it (up to 10 deliveries, then it is given up on), and is applied once however many times it is delivered.
- **Runtime config.** `./fieldlink config temp_high_c=8 flags.watchdog=false` changes thresholds and feature flags in KV; ingest picks them up within 15 seconds.
- **SIM actions.** `./fieldlink sim-action <device> standby|enable|disable` through the Wireless API binding, for cutting off a misbehaving device from the same place you diagnose it. Run on the real SIM on 2026-12-09: `disable` cut a live session within seconds and `enable` restored the SIM in 45 s; `standby` does not cut a device off (the SIM kept its session and went back to `enabled` by itself on its next attach). `diagnose` first treated a `standby` SIM as unable to pass data; that was corrected after the rehearsal and checked on the real SIM.
- **Data-usage awareness.** A warning when the SIM passes `data_warn_pct` (80%) of its limit, and another when a SIM has no limit at all.
- **The network's view of the SIM.** `./fieldlink sim-sessions <device>` reads the SIM's connectivity log through the same binding: registrations and data sessions with radio technology, serving network, APN and assigned address. The benchmark stores it with every run.
- **Actor state on demand.** `./fieldlink state <device>` prints what the device's actor holds: latest reading, rolling window, sequence tracking, alerts, pending commands.
- **MQTT over WebSocket, with no broker.** `GET /v1/mqtt` ends in the device's own actor and feeds the same ingest code. Deployed, and exercised on the platform from the simulator; see "MQTT over WebSocket" below.

## MQTT over WebSocket

The same envelopes can be published over MQTT 3.1.1 carried in a WebSocket, on `GET /v1/mqtt` of the ingest function. There is no broker: the connection ends in the device's own `Device` actor and every PUBLISH goes through the same validation, reducer, counters and log line as a POST (the log line says `"transport":"mqtt"`).

**Deployed, and exercised on Telnyx Edge Compute from the simulator only.** On 2026-12-09 `./fieldlink sim mqtt` passed 35 of 35 checks against the live functions, three runs out of three, from a laptop on an ordinary internet connection (not over the SIM). The ESP32 and the laptop agent's send loop use HTTPS. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#the-mqtt-path) lists what has now been observed on the platform and what still rests on its documentation.

The WebSocket handshake is authenticated in the TLM1 form, signing one line instead of a body, with a key derived from the device secret for the handshake alone:

```
GET /v1/mqtt HTTP/1.1
Upgrade: websocket
Sec-WebSocket-Protocol: mqtt
Authorization: TLM1 <device_id>:<kid>:<base64url(signature)>
X-FieldLink-Connect: mqtt-connect <unix seconds>

connect_key = HMAC_SHA256(device_secret, "fieldlink-mqtt-connect-v1")
signature   = HMAC_SHA256(connect_key, "TLM1\n" + device_id + "\n" + kid + "\n" + "mqtt-connect <unix seconds>")
```

The separate key is what keeps the two credentials apart: a handshake signature does not verify as the signature of a POST body, and a body signature does not open a connection. `schema/vectors/mqtt-connect.json` is the vector both implementations are tested against.

The server refuses a connect line more than 120 seconds from its own clock, with the same uniform 401 as any other authentication failure (403 for a disabled device, 426 without `Upgrade: websocket`). Unlike the POST path this is a freshness check, so a device needs a set clock to connect. After the handshake nothing is signed: TLS protects each publish, and a captured handshake can be replayed only inside that window, and only as a handshake.

| | |
|---|---|
| Publish | `fl/<device_id>/t`, QoS 0 or 1, payload is the envelope JSON exactly as a POST body |
| Reply | `fl/<device_id>/r`, QoS 0: the JSON a POST would have been answered with (`accepted`, `duplicate`, `cmds`, `alerts`, `stale_epoch`), sent just before the PUBACK |
| PUBACK | sent after the actor has stored the reading. One documented gap: the platform does not hold a socket frame for the storage commit the way it holds an HTTP response, so after a connection that ended uncleanly a device publishes its last acknowledged batch again, first, on the next connection (the backend counts a duplicate). `mqttws.MqttUplink` does this |
| Client id | must be the device id; clean session; no will, username or password. CONNECT must arrive within 10 s of the handshake |
| One connection per device | a newly accepted connection closes the older one (4004). At most 16 MQTT packets per WebSocket frame |
| Not offered | QoS 2, retained messages, wildcard or cross-device subscriptions, fan-out. It is a telemetry endpoint, not a general MQTT broker; anything outside the subset closes the connection with a 4000-range code and a reason |
| Connection lifetime | at most one hour on the platform, and any deploy severs it; clients reconnect as a matter of course |
| Fleet config on an open connection | within 15 s of a KV change, because the actor reads KV itself (observed on the deployed functions). The code also works where it cannot, with the config as of the handshake (at most one hour old). No deploy either way |

`device/fieldlink/mqttws.py` is a client for it on the Python standard library alone: WebSocket handshake and framing, MQTT packets, `ws://` and certificate-verified `wss://`, and `MqttUplink`, which keeps one device's connection across reconnects, applies the re-publish rule above, and stops (`UplinkStopped`) instead of reconnecting after a close code that says reconnecting will not help (4000 to 4005). The simulator drives it:

```bash
./fieldlink sim mqtt     # signed handshake, QoS 1 publishes, duplicate, command on the reply topic, refusals, a dropped connection, a takeover
```

The scenario registers a throwaway device, checks that a badly signed and a stale handshake both get 401, that a handshake signed with the body key is refused and a handshake credential posted as a body is too, publishes readings and checks each reply and the actor's state through the fleet API, sends a duplicate over MQTT and again over HTTPS, receives a queued command on the reply topic and acknowledges it, and checks that publishing to another device's topic closes the connection. It then drops a connection without closing it and checks that the reconnect publishes the last acknowledged batch again, that the backend counts it as duplicates and that the stored readings are unchanged. Last, a second connection for the same device takes over, and the first uplink is checked to stop on the 4004 rather than reconnect. The ESP32 firmware does not use this path.

## ESP32 + BME280 device

The demo device is an Inland ESP32 dev board (ESP32-D0WD-V3, MicroPython v1.29.0, `ESP32_GENERIC` build) with a BME280 on I2C, running the firmware in `device/esp32/`. It sends the same telemetry.v1 envelopes with the same TLM1 signatures as the CPython agent: same outbox discipline (seq monotonic across reboots in NVS, readings queued in `outbox.txt` while offline, oldest first, removed only when the reply accounts for them), same backoff, readings kept on 401/403, `stale_epoch` handled by moving past the epoch the backend names, and downlink commands applied once and acked. Everything that is pure logic — signing, envelope, reply handling, config, the HTTP/1.1 parser, the sampling/sending schedule — lives in `flcore.py` and `flapp.py`, which run under CPython too, so `pytest` covers them in CI without hardware (`device/tests/test_flcore.py`, `test_flapp.py`, and the power-cut fault-injection suite `test_storage_faults.py` against the real `storage.py`). `flmain.py` is board wiring only and `main.py` a stub that starts it; `bme280.py` ports the Bosch datasheet integer compensation and is tested against the datasheet's worked example.

**Wiring (BME280 module, I2C at 3.3 V only):** VIN to 3V3, GND to GND, SCK to GPIO 22, SDI to GPIO 21. The module answers at address `0x77`, which is the constant `BME280_ADDRESS` at the top of `device/esp32/flmain.py`; many BME280 breakouts are strapped to `0x76` and need that one line changed (chip id at register `0xD0` must read `0x60`; `0x58` means the part is actually a BMP280 and has no humidity — the firmware refuses it either way). The ESP32 radio is 2.4 GHz only; for an iPhone hotspot turn on "Maximize Compatibility" and rename the phone to plain ASCII.

**Configuration.** `cp device/esp32/config.example.json device/esp32/config.json` (git-ignored, never committed) and fill in:

| field | meaning |
|---|---|
| `wifi_ssid` / `wifi_password` | the hotspot the board joins |
| `ingest_url` | `https://<ingest host>/v1/telemetry` (plain `http://` only with `allow_insecure_http`, for the local dev backend) |
| `device_id` / `device_kid` / `device_secret` | as registered and printed by `./fieldlink provision` |
| `ca_file` | name of the CA file on the board that TLS verification trusts first (verification is mandatory: `ssl.CERT_REQUIRED`). Use the intermediate that issued the ingest host's certificate: it is the cheapest to verify against |
| `ca_fallback` | optional second CA file, the root. After two certificate failures in a row the board switches to the other file and logs `ca_switch`, so a replaced intermediate costs a few retries, not the uplink |
| `expected_gateway` | nothing is sent unless the Wi-Fi gateway is this address (default `172.20.10.1`, the iPhone hotspot's: the board's `gateway guard`, its version of `--require-cellular`) |
| `interval_s` | sampling/reporting seconds, 1–3600, changeable later by `set_interval` downlink command |
| `allow_insecure_http` | allow plain HTTP (local development only) |
| `watchdog` | also enable the ESP32 watchdog timer (off by default) |

**The CA files.** `scripts/esp32-ca.py <ingest host>` makes a verified TLS connection from this computer (its own trust store decides; nothing is written if verification fails) and saves two certificates from the verified chain: the intermediate that issued the server's certificate as `device/esp32/ca-issuer.pem` (`ca_file`) and the root that chain ends in as `device/esp32/ca.pem` (`ca_fallback`). Both are git-ignored. Why two: on this board the memory a handshake needs depends on the trust anchor. Verifying up to a 4096-bit root took 50-56 kB of system heap in measurement, stopping at the 2048-bit intermediate 40-49 kB. The intermediate is cheap but the CA replaces it when it likes; the root is dear but stable. Verification is never skipped, whichever file is in use.

**Deploy and check.** `scripts/esp32-deploy.sh` validates the config (refusing `REPLACE_WITH_` placeholders, never printing a value) and copies the firmware, `config.json`, and the CA files the config names to the board over USB (`ESP32_PORT` overrides `/dev/cu.usbserial-0001`). `main.py` starts the agent at boot. The self-test runs on the board and needs no network:

```bash
device/.venv/bin/mpremote connect /dev/cu.usbserial-0001 exec "import selftest"
```

**Changing network.** `scripts/esp32-wifi.sh` moves the board to another Wi-Fi network without a redeploy: it asks for the network name and password on the terminal (the password is not echoed, printed or put on a command line), rewrites `config.json`, copies only that file to the board and restarts it. With no arguments it sets the gateway guard to the iPhone hotspot's `172.20.10.1`; `--gateway 10.0.0.1` is for a bench network. The guard cannot be switched off.

The self-test checks the auth vectors from `schema/vectors/auth.json`, 64-bit clock conversion, envelope formatting of awkward floats (single precision must never leak `22.610001`), NVS round-trips, outbox persistence and settling, the reply/epoch/command paths, and takes one live BME280 reading; it prints one `PASS` line per check, uses its own NVS namespace and outbox file, and cleans both up.

**Log events** are one JSON object per line, sharing names with the CPython agent where they overlap: `agent_start`, `wifi_reconnect`, `wifi_joined`, `wifi_join_failed`, `heap_pinned` (or `heap_not_pinned`), `ntp_synced`, `ntp_failed`, `held_released`, `sent`, `send_failed`, `auth_rejected`, `epoch_advanced`, `epoch_stuck`, `batch_rejected`, `dead_letter`, `rejected_systemic`, `command`, `path_blocked`, `path_ok`, `sample_failed`, `sample_invalid`, `samples_missed`, `outbox_overflow`, `agent_stop`, the memory and TLS diagnostics `tls_heap_baseline`, `tls_failed_heap`, `tls_enomem`, `ca_switch`, `py_heap_regrew` and `heap_short_restart` (see "Memory budget"), and `fatal` (one line, then a pause and `machine.reset()` — a field device has no operator; Ctrl-C still stops it cleanly for mpremote).

**Limits, stated plainly.** The clock is unset until NTP answers: readings sampled before the first sync are held in RAM (up to 48, then oldest dropped) and stamped from ticks once the clock is set — they are lost if power drops before that first sync. Floats are single precision on this build; values are quantised to integers at enqueue so the wire text is exact. The root filesystem is littlefs2 (`vfs.mount()` prints `[(<VfsLfs2>, '/')]`); temp-file/rename and NVS ordering keep a power cut from losing an unsent reading (at worst the backend sees a duplicate). The epoch is a uint32 on the wire, stored two's-complement in NVS. TLS verification is mandatory and has not been weakened for these runs.

**Memory budget.** The board has two heaps, and the firmware's job is to keep them out of each other's way. The system heap (TLS, the network stack, Wi-Fi buffers) has about 137 kB free at boot and about 80 kB after Wi-Fi joins. The Python heap starts at about 57 kB and, left alone, grows by taking the largest free block of system heap, whenever it runs short. So after Wi-Fi joins, the firmware lets it grow once, by a bounded 20 kB, to 75.9 kB (`heap_pinned` logs the figures); 63.5 kB of system heap is left. All figures in this section were measured on the board against the deployed ingest function, over lab Wi-Fi.

| | system heap | Python heap |
|---|---|---|
| One TLS handshake, peak | 40-49 kB (trusting the intermediate), 50-56 kB (up to the root) | |
| A TLS session open, one reading being sent | 23 kB free, largest block 17-18 kB | 54.7 of 75.9 kB live |
| A TLS session open, a 20-reading batch (2,113 bytes) being sent | 23 kB free | 57.9 of 75.9 kB live |

Two earlier settings of that one number are how this was found. With 30 kB given to Python, 12.6 kB of system heap was free with a session open and about 1 handshake in 100 failed (6 of 559 trusting the root, 2 of 226 trusting the intermediate, none in 77 across two short runs between them): mbedTLS ran out of memory inside an RSA signature check (`MBEDTLS_ERR_MPI_ALLOC_FAILED`; the heap's low-water mark read 20 bytes) and usually reported it as "The certificate is not correctly signed by the trusted CA". With 12 kB, single readings were fine but the first 20-reading batch made the Python heap grow a second time, by 26.9 kB, in the middle of a request: 4.3 kB of system heap was left (largest block 1.9 kB), the write could not proceed, and the request held the uplink for 201 s before failing with `ETIMEDOUT`. Sampling carried on throughout and no reading was lost, but nothing was delivered until the board was reflashed.

With 20 kB: 702 handshakes in 58 minutes at a 5 s interval, none failed and the board did not restart (2026-12-09, lab Wi-Fi), against 8 failures in 862 handshakes with 30 kB. Backlogs of 63 and 88 readings, forced by disabling the device in the registry for a few minutes, drained in order in 20-reading batches at about 1 s a request. The build in this repository (the same sizing, with the review fixes on top) then made a further 328 requests in 43 minutes (07:37 to 08:20 UTC): no handshake failed and the board did not restart. The only failed requests in that time were eight HTTP 502 and 404 answers during two deploys of the function, and no reading was lost to them.

What keeps it from happening again, in the order it acts:

1. **Sizing.** 20 kB leaves 18 kB of Python heap spare at the largest request and 10 kB more for TLS than the first setting did.
2. **No copies.** The request head and body are written to the socket as they are; a joined, encoded copy of a 2 kB request is not made.
3. **Batches sized to memory.** Before each request the firmware measures the Python heap that is free without growing, and cuts the batch to what fits (about 400 B per reading on top of a 10 kB reserve for the session). With the usual 25 kB free that is a full batch; with less it is a smaller request, never a larger heap.
4. **Smaller after a failure.** A request with several readings that fails once the connection is up is retried at half the size (`send_failed` then carries `next_batch_max`), and the size doubles back only after 20 requests in a row have been answered with a 200.
5. **Restart as the last resort.** If three requests in a row fail and each began with less than 40 kB of system heap free (the least a handshake was measured to need), retrying cannot work: the board logs `heap_short_restart` and resets (never within two minutes of its last start, so it cannot loop). The outbox, `seq` and `epoch` are in flash, so nothing queued is lost; only readings still held in RAM for a first clock sync go, as at any restart. The older reset after three out-of-memory handshakes in a row keeps the same two-minute limit. `py_heap_regrew` is logged whenever the Python heap is found larger than planned at the end of a request, measured before the connection is closed, because a heap that grew during a request is handed back soon after.

The firmware modules are precompiled with `mpy-cross` because compiling `flcore.py` on the board alone takes 59 kB of system heap. Batches are at most 20 readings per request.

> The board has run against the local backend, against the deployed ingest function over lab Wi-Fi, and on 2026-12-09 for 20 minutes over the Telnyx eSIM, always with TLS verification on. The measurements in this section are from the Wi-Fi runs; the run over the SIM is in [docs/FIELD-NOTES.md](docs/FIELD-NOTES.md) and [BENCHMARK.md](BENCHMARK.md).

## Cost and reporting interval

On a metered SIM the JSON body is a minority of the bytes; the TLS handshake and HTTP framing around it dominate, so how connections are used matters more than how the payload is encoded. [BENCHMARK.md](BENCHMARK.md) measures that: bytes on the wire per report for three connection strategies and three batch sizes, set beside the SIM's own data counter (which barely moved in the session recorded), and projected onto reporting intervals.

Measured over the Telnyx eSIM on 2026-12-09 ([BENCHMARK.md](BENCHMARK.md)): one reading sent on its own HTTPS connection is 9,063 bytes on the wire, of which 203 are the reading. On a connection that is already open the same report is 889 bytes, and fifty readings batched on an open connection cost 139 bytes each. At one report a minute on a fresh connection a device uses about 392 MB a month, which only just fits this SIM group's 512 MB limit; at one every five minutes it is 78 MB. For a sensor like this one, where a reading matters within minutes and not seconds, the recommendation is to sample often, batch, and report every few minutes.

## What changes at 10,000 devices

What holds as it is: per-device state is one actor each, so there is no shared hot key and no cross-device lock; ingest is stateless; device secrets are derived, so there is no key database to scale.

What I would change first:

1. **The fleet view.** `GET /v1/fleet` and `/metrics` call every device's actor on each request. That is fine for tens of devices and wrong for thousands. Actors should push state changes (online/offline, alert raised) to a small set of aggregator actors, and the fleet view should read those.
2. **Listing devices.** The registry is listed by KV prefix. Past a few thousand keys that needs pagination and a cached index.
3. **SIM status.** One Wireless API read per SIM per minute becomes 10,000 a minute. Poll in batches with `GET /v2/sim_cards?filter[...]`, and react to events instead of polling where possible.
4. **Thundering herd.** After a regional outage every device flushes at once. The agent already jitters its backoff; at this size the ingest function should also shed load with 429 and `Retry-After`, which the agent honours.
5. **History.** The actor keeps the last 60 readings. Long-term storage belongs in a time-series store fed from ingest, not in actors.
6. **Provisioning.** One HTTP call per device is fine by hand; a fleet needs bulk provisioning and secrets injected at manufacture.

## Repository layout

```
schema/            telemetry.v1.schema.json and cross-language test vectors
edge/
  shared/src/      protocol, auth, per-device state machine, diagnosis, metrics, dashboard (pure, no platform imports);
                   ingest-core.ts (what HTTPS and MQTT share), mqtt.ts (MQTT 3.1.1 packet codec), mqtt-session.ts, mqtt-upgrade.ts
  ingest/          telemetry-ingest function + the Device actor class     (telnyx.toml)
  api/             fleet-api function                                      (telnyx.toml)
  local/           in-memory actor runtime (RPC, alarms, WebSockets), KV and SIM API; `npm run dev`
  test/            vitest suites
device/fieldlink/  agent, byte-counting HTTPS transport, SQLite outbox, sensor drivers, simulator, benchmark harness;
                   mqttws.py (MQTT-over-WebSocket client, standard library only)
device/esp32/      ESP32+BME280 MicroPython firmware: flcore/flapp (portable logic), storage, bme280, flmain (board wiring), selftest
device/tests/      pytest suites for the agent and the firmware (firmware covered under CPython, no hardware)
bench/             plan.json and results/ (raw per-request data, committed)
scripts/           bootstrap-telnyx.sh (+ its placeholder guard and tests: check-placeholders.sh, test-bootstrap-guard.sh, test-bootstrap-account.sh), esp32-deploy.sh, esp32-ca.py, esp32-wifi.sh, e2e-local.sh, check-repo.sh
docs/              DEMO.md, ARCHITECTURE.md, FIELD-NOTES.md
```

The device side has no third-party dependencies: it has to run on a fresh Raspberry Pi OS image, or a laptop behind a metered hotspot, without downloading packages. Backend dependencies are pinned to exact versions with a lockfile.

## Development

```bash
cd edge && npm ci
npm run check                  # typecheck + 369 tests + bundle check

cd ../device
python -m pip install pytest==9.2.0 ruff==0.17.6
ruff check . && python -m pytest          # 465 tests

cd .. && scripts/e2e-local.sh --slow    # backend + simulator + agent + harness, end to end (about 2 minutes)
```

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs all of the above on every push, on Python 3.11 and 3.13, plus a check that no credential or environment file is tracked.

## Limits and known gaps

- **The local backend is not the platform.** `edge/local/fakes.ts` reproduces the properties the code relies on (one call at a time per actor, all-or-nothing commits, one alarm per instance, KV TTLs, the actor codec's refusal of repeated references, and a WebSocket modelled from the platform documentation) and nothing else. Latency, cold starts, alarm timing and the behaviour of the shared actor are only real on Telnyx. What has been checked without an account: the manifests and both entry points build with the real `telnyx-edge` bundler (`telnyx-edge dev --generate-only`), the built ingest bundle resolves its bindings through `@telnyx/edge-runtime`, and the SIM fields the code reads match the types in the `telnyx` SDK the binding returns.
- **A phone is a noisy router.** The iPhone uses the same SIM for its own traffic, which makes SIM-side byte accounting harder than with a dedicated modem. BENCHMARK.md treats this as its main threat to validity.
- **The MQTT path has run on the platform from the simulator only.** Neither the ESP32 firmware nor the laptop agent's normal send loop uses it. Observed on the deployed functions: the signed handshake and its refusals, PUBACK and replies, duplicates across both transports, takeover (4004), topic refusal (4003), the 10 s CONNECT deadline (4000), and revocation on an open connection (a disabled device was cut with 4005 after 32 s, which also shows the actor reads the registry in KV itself, so a config change reaches an open connection as fast as it reaches HTTPS). Not exercised there: the 3,600 s connection limit, a deploy cutting sockets, the frame and queue limits. The actor's own log lines (one per publish, with `transport` and `config_src`) are not in the function's log; they are in `telnyx-edge actors logs Device`.
- **The Linux sensor driver** is tested against a fixture tree, not on a physical board.
- **The dashboard polls** every two seconds and keeps the admin token in `sessionStorage`. It is an operator tool, not a public page.
- **One region, one SIM, one device.** Nothing here has been run as a fleet.
- **A soft reboot starves the firmware of memory.** Restarted from the REPL with Ctrl-D instead of by power or reset, the agent logs `heap_not_pinned` (the Wi-Fi stack's memory is still allocated), and requests stall after the first. Seen once, in the full demo run of 2026-12-09 ([`bench/results/20261209T231322Z-demo-run/`](bench/results/20261209T231322Z-demo-run/)); a power cycle cleared it and nothing was lost. `scripts/esp32-deploy.sh` does not restart the board itself.
- **Found in the demo rehearsal over the SIM (2026-12-09, after submission) and not yet fixed.** (1) When the Wi-Fi link drops, the ESP32 firmware stops its agent and restarts to rejoin, and takes no readings until it is back: readings already taken are kept and delivered, but the outage is a hole in time. (2) Once, after a restart, the BME280 did not answer on I2C and the firmware looped on `SensorError` until the board lost power. (3) One reading of 11.3 °C appeared among readings of 20 to 23 °C. Neither (2) nor (3) was reproduced on the bench afterwards (59 interrupted reads and restarts, about 1,200 readings; [`bench/results/20261209T224300Z-sensor-bench/`](bench/results/20261209T224300Z-sensor-bench/)), so neither is explained and the firmware was not changed for them; a marginal connection on the sensor's jumper wires would explain both. The firmware does not reject an implausible reading. [docs/DEMO.md](docs/DEMO.md) has what was seen.
- **The ESP32 has little memory to spare for TLS.** A handshake takes 40-49 kB of the roughly 63 kB of system heap the firmware keeps for it, and the Wi-Fi driver's receive buffers come out of the same heap, so a handshake can still fail when the two coincide. Such a failure is retried one to three seconds later and no reading is lost. The memory budget above says what was measured and what the firmware does about it. The optional hardware watchdog (`watchdog`, 120 s) is off by default, so a request that stalls is bounded by the network stack's own timeout, which was 201 s the one time it was observed.

## AI tooling

`opencode.json` and `tui.json` enable [`@telnyx/opencode`](https://www.npmjs.com/package/@telnyx/opencode), which adds Telnyx Inference as an OpenCode provider and sets a Telnyx-hosted model as the default. Log in once with `opencode auth login --provider telnyx --method "API Key"`, then `opencode` in this directory uses it.

The model in `opencode.json` is `telnyx/moonshotai/Kimi-K3`, the one the brief's examples use. The plugin at version 0.1.5 enables five models out of the box with `telnyx/moonshotai/Kimi-K2.6` as its default, and Kimi-K3 is not among them: it has to be added in `~/.config/opencode/telnyx-models.json`. Run `/telnyx` in the TUI to see what the account offers.

This project was built with two AI coding tools, and the history shows which did what.

| Commits | What | Built with |
|---|---|---|
| `bd956b9` to `3de7604` (2026-12-07) | The two Edge functions and the shared backend logic, the laptop agent, the simulator, the benchmark harness, the first docs, three audit rounds | Claude Code (Anthropic), before OpenCode was set up for this repo |
| `e0573d6`, `4ed1fa5`, `63dd775`, `44ee039`, `c17f8c2` (2026-12-08) | The schema change for humidity and pressure, the first deploy to Edge Compute and the two fixes it needed, the ESP32 firmware and getting it through TLS, the demo script | OpenCode on Telnyx Inference through `@telnyx/opencode`: Kimi-K3 and Kimi-K2.6. Each commit message names the model. Claude Code wrote the briefs for these sessions, reviewed the output, ran the tests and took the measurements on the board |
| `7ae7845` onward (from the evening of 2026-12-08) | The test race fix, the full simulator run on the deployed backend, the TLS memory diagnosis and fix on the ESP32, the MQTT-over-WebSocket path, the docs that go with them | Claude Code |

What using Telnyx Inference through OpenCode was like, as observed:

- Setup was two files and one login. The plugin at 0.1.5 defaults to Kimi-K2.6; Kimi-K3, which the brief's examples use, had to be enabled in `~/.config/opencode/telnyx-models.json`.
- Both models wrote working backend and schema changes from a written brief. On the firmware, Kimi-K3's first version did not get through a TLS handshake (`63dd775` says so); Kimi-K2.6 got it working once it was given heap measurements taken on the board (`44ee039`).
- Two practical problems: `opencode run` sometimes stalled silently (redirecting its stdin from `/dev/null` avoided it), and Kimi-K3 mistyped long absolute paths, which ended a run with a permission rejection. Briefs that use repo-relative paths avoided the second.
- Long sessions that iterated on hardware cost about $6 of inference credit each.

Why the tools changed when they did: the first backend was written before OpenCode was set up for this repository. The work then moved to OpenCode on Telnyx Inference, and moved back on the evening of 2026-12-08 because the long firmware sessions were spending the same Telnyx credit that the SIM and the cellular benchmark needed.

## License

[MIT](LICENSE).
