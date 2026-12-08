# FieldLink: notes for coding agents

FieldLink is a take-home for a Telnyx Developer Advocate (Edge & IoT) role: a real device sends
sensor telemetry over a Telnyx SIM to an ingest function on Telnyx Edge Compute. Read `README.md`
first, then `docs/ARCHITECTURE.md`.

## Layout

| Path | What |
|---|---|
| `edge/ingest`, `edge/api` | The two Edge Compute functions (entry points and `telnyx.toml`) |
| `edge/shared/src` | All backend logic: protocol, auth, device state, registry, diagnosis, dashboard |
| `edge/local`, `edge/test` | In-memory fakes, local dev server, tests (vitest) |
| `device/fieldlink` | CPython device agent, simulator, benchmark harness, admin CLI (`./fieldlink`) |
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
`device/fieldlink` (SQLite, threads, `ssl.MemoryBIO`) does not run there; port its behaviour, not
its code. Nothing for the ESP32 exists in the repo yet.

What the firmware has to do, as the CPython agent does: sign each request (see README "Auth
scheme"; test against `schema/vectors/auth.json`), keep `seq` monotonic across reboots, queue
readings while offline and send them in order, back off on failure, keep readings on 401/403,
handle a `stale_epoch` reply by moving past the epoch the backend names, apply and acknowledge
downlink commands.

Known constraints. Confirm each against the docs for the firmware version that gets flashed:

- **Schema.** `on_mains` is required today and there are no humidity or pressure fields. The
  schema needs optional `humidity_pct` and `pressure_hpa`, and `on_mains` made optional; the
  `power_lost` alert and the dashboard tiles read `on_mains` and must cope with its absence.
- **Clock.** No battery-backed RTC: the clock is unset until NTP succeeds. The ESP32 port's
  `time.time()` counts from 2000-01-01, not 1970 (`time.gmtime(0)[0]` tells you which).
- **Floats** are single precision on the stock ESP32 build. Format numbers explicitly.
- **No `hmac` module** in the stock build. Build HMAC-SHA256 from `hashlib.sha256`.
- **TLS.** Stock `ssl` does not verify the server certificate unless told to and given a CA.
  Verification must be on; unverified TLS is not acceptable for the real run.
- **Persistence.** `seq` and `epoch` live in flash (`esp32.NVS` or a file). Mind write wear.
- **BME280.** I2C address `0x76` or `0x77`; chip id register `0xD0` reads `0x60`. `0x58` means
  the part is a BMP280 (sold under the same name) and has no humidity. 3.3 V only. Default I2C
  pins on a classic ESP32 are GPIO 21 (SDA) and 22 (SCL).
- **Hotspot.** The ESP32 radio is 2.4 GHz only: on the iPhone, Personal Hotspot needs "Maximize
  Compatibility" on. A phone name with a curly apostrophe makes an SSID many ESP32 stacks cannot
  join; rename the phone to plain ASCII. The hotspot gateway is `172.20.10.1`.
- Keep pure logic (signing, envelope, outbox, backoff, reply handling) in a module that also
  runs under CPython, so it is covered by `pytest` in CI without hardware.
