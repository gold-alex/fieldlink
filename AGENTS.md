# FieldLink: notes for coding agents

FieldLink is a take-home for a Telnyx Developer Advocate (Edge & IoT) role: a real device sends
sensor telemetry over a Telnyx SIM to an ingest function on Telnyx Edge Compute. Read `README.md`
first, then `docs/ARCHITECTURE.md`.

## Layout

| Path | What |
|---|---|
| `edge/ingest`, `edge/api` | The two Edge Compute functions (entry points and `telnyx.toml`) |
| `edge/shared/src` | All backend logic: protocol, auth, device state, registry, diagnosis, dashboard, and the MQTT-over-WebSocket path (`mqtt` codec, `mqtt-session`, `mqtt-upgrade`; `ingest-core` is the ingest logic both transports share) |
| `edge/local`, `edge/test` | In-memory fakes, local dev server, tests (vitest) |
| `device/fieldlink` | CPython device agent, simulator, benchmark harness, admin CLI (`./fieldlink`) |
| `device/esp32` | MicroPython firmware for ESP32+BME280: `flcore`/`flapp` (portable logic, tested under CPython), `storage`, `bme280`, `flmain` (board wiring), `main` (boot stub), `selftest` |
| `schema/` | `telemetry.v1.schema.json` and the test vectors both languages are checked against |
| `docs/`, `BENCHMARK.md` | Architecture, demo script, field notes, benchmark method |

## Before you say a change is done

```bash
cd edge && npm run check                                   # types, tests, bundle
cd device && .venv/bin/ruff format . && .venv/bin/ruff check . && .venv/bin/python -m pytest
scripts/e2e-local.sh                                       # simulator against the local backend
scripts/check-repo.sh
```

## Rules

- Never invent results. Sections marked `TODO(author)` (benchmark numbers, field notes, the
  debugging story, the AI tooling note) are filled in only from the author's real runs.
- Never commit secrets: `.env`, device secrets, Wi-Fi passwords, API keys.
- The wire format is defined once. A change to it touches four places together:
  `schema/telemetry.v1.schema.json`, `schema/vectors/`, `edge/shared/src/protocol.ts`,
  `device/fieldlink/protocol.py`. Unknown fields are rejected, not ignored.
- Every bug fix gets a test that fails without it.
- Check Telnyx platform behaviour against the docs or the SDK types; do not guess it.

## Work in progress: ESP32 + BME280 as the device

The hardware is an Inland ESP32 dev board with a BME280 (temperature, humidity, pressure). It
joins an iPhone's Personal Hotspot over Wi-Fi; the iPhone carries the Telnyx eSIM. The brief
requires device code in Python, so the firmware is MicroPython. The CPython agent in
`device/fieldlink` (SQLite, threads, `ssl.MemoryBIO`) does not run there; `device/esp32` ports
its behaviour, not its code: `flcore` (protocol/outbox/replies) and `flapp` (config, HTTP/1.1
parsing, scheduling) are pure logic covered by `pytest` under CPython, `storage`/`bme280` keep
their own CPython tests, `flmain` is board wiring and `main.py` a stub that starts it. It has
run on the board against the local backend and against the deployed ingest with TLS verification
on, over lab Wi-Fi, and on 2026-12-09 over the Telnyx eSIM through the phone's hotspot (docs/FIELD-NOTES.md has the proof of path). Keep that split: no board-only imports
outside `flmain.py`/`main.py`, and no CPython-only syntax in anything the board imports (this MicroPython build
rejects dict/list unpacking in displays (`{**a}`, `[*a]`) as a SyntaxError, its `str` has no
`isalpha`/`isdigit`/`isalnum`, and `float` has no `is_integer`; `round(x)` returns an int).

Known constraints, confirmed against the flashed build (v1.29.0, ESP32_GENERIC):

- **Schema.** Done: `humidity_pct` and `pressure_hpa` are optional, `on_mains` made optional; the
  `power_lost` alert and the dashboard tiles read `on_mains` and must cope with its absence.
- **Clock.** No battery-backed RTC: the clock is unset until NTP succeeds. The ESP32 port's
  `time.time()` counts from 2000-01-01, not 1970 (`time.gmtime(0)[0]` tells you which).
- **Floats** are single precision on the stock ESP32 build. Format numbers explicitly.
- **No `hmac` module** in the stock build. Build HMAC-SHA256 from `hashlib.sha256`.
- **TLS.** Stock `ssl` does not verify the server certificate unless told to and given a CA.
  Verification must be on; unverified TLS is not acceptable for the real run.
- **Memory.** Two heaps. The Python heap grows by taking the largest free block of the system
  heap (TLS, lwIP, Wi-Fi), even mid-request; `gc.mem_free()` includes that block. A handshake
  peaks at 40-49 kB of system heap. `flmain._pin_heap` lets Python grow once by 20 kB; do not
  change that number without re-measuring both a single reading and a 20-reading batch on the
  board (30 kB starved TLS, 12 kB stalled batches for 201 s). README "Memory budget" has the data.
- **Persistence.** `seq` and `epoch` live in flash (`esp32.NVS` or a file). Mind write wear.
- **BME280.** I2C address `0x76` or `0x77`; chip id register `0xD0` reads `0x60`. `0x58` means
  the part is a BMP280 (sold under the same name) and has no humidity. 3.3 V only. Default I2C
  pins on a classic ESP32 are GPIO 21 (SDA) and 22 (SCL).
- **Hotspot.** The ESP32 radio is 2.4 GHz only: on the iPhone, Personal Hotspot needs "Maximize
  Compatibility" on. A phone name with a curly apostrophe makes an SSID many ESP32 stacks cannot
  join; rename the phone to plain ASCII. The hotspot gateway is `172.20.10.1`.
- Keep pure logic (signing, envelope, outbox, backoff, reply handling) in a module that also
  runs under CPython, so it is covered by `pytest` in CI without hardware.
