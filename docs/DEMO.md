# Demo script

Ten minutes, live, on the real device and the real SIM. Each step says what to do, what should appear, and what it demonstrates. Steps 1 to 7 are the required demo; 8 and 9 are there if time allows.

> **TODO(author):** rehearse this end to end on the deployed backend and adjust the timings. Anything marked "expect" below is what the code is built to do and what the local backend does; confirm each on the platform before relying on it in front of people.

## Before the call

- [ ] Backend deployed; `curl -s $INGEST_URL/health` answers `ok`.
- [ ] iPhone: Telnyx eSIM is the data line, Allow Cellular Data Switching off, Wi-Fi off, Personal Hotspot on, "Maximize Compatibility" on, renamed to plain ASCII, charged. (With switching on, step 5 fails silently: the phone moves to your other line and readings keep arriving.)
- [ ] ESP32: powered from a USB battery pack (not the laptop), BME280 wired VIN→3V3, GND→GND, SCK→GPIO 22, SDI→GPIO 21, firmware flashed with `expected_gateway` set to `172.20.10.1`.
- [ ] Laptop: stays on its normal internet connection (not the hotspot). Only the ESP32 joins the hotspot. The board's USB cable to the laptop is for the serial log only, and the board should be powered so that pulling that cable does not stop it.
- [ ] Three terminals and one browser tab:
  - T1: `device/.venv/bin/mpremote connect /dev/cu.usbserial-0001 repl`
  - T2: `telnyx-edge logs telemetry-ingest --tail`
  - T3: free, for commands
  - Browser: the dashboard (`$FLEET_API_URL/`, admin token pasted)
- [ ] `./fieldlink config expected_interval_s=5` so the watchdog deadline is 20 s (3 missed reports + 5 s grace) and nobody waits on stage.
- [ ] Make the demo faster first: `./fieldlink command esp32-01 set_interval seconds=5` (a downlink command; the board logs `command` and acknowledges it on its next report).
- [ ] Fallback if the venue has no signal: `cd edge && npm run dev`, point the board at the local ingest URL, and say that it is the local backend.

## 1. A real reading, over cellular (1 min)

**Do:** point at T1.

**Expect:** after boot (opening the serial port restarts the board), JSON lines for `wifi_joined`, `heap_pinned`, `ntp_synced`, then a `sent` line every 5 s with `status`, `n`, `seq_min`/`seq_max`, `accepted`, `duplicate`, `pending`, `rtt_ms`, and `wire_up`/`wire_down` byte counts, and `gateway 172.20.10.1` in the join line. The measured values (`temp_c`, `humidity_pct`, `pressure_hpa`) are read from the dashboard or `./fieldlink state esp32-01`, not from the board's log. In T2, one JSON line per request with `device_id`, `seq`, `outcome":"accepted"` and `latency_ms`. `seq` and `epoch` continue across the reboot.

**Do (T3):** `./fieldlink sim-sessions esp32-01`

**Expect:** the newest row is a `data` session on APN `data00.telnyx`, with the radio technology and the network (MCC-MNC) the phone is attached to.

**Say:** the sensor is a BME280 on an ESP32 dev board. The agent refuses to send unless its Wi-Fi gateway is the configured hotspot address — that is the gateway guard, this board's version of `--require-cellular`. That table is not mine: it is what the Telnyx core recorded for this SIM, and it is the only way to read the radio side when the modem is a phone.

## 2. State change: warm the sensor (1 min)

**Do (T3):** `./fieldlink state esp32-01` to read the current `temp_c`, then `./fieldlink config temp_high_c=<current + 2> temp_clear_c=<current + 1>` (thresholds just above the ambient reading). Warm the BME280 by holding the board between two fingers.

**Expect:** after three consecutive readings above the threshold (three intervals, so about 15 s at a 5 s interval, plus the time the sensor takes to warm), T1's `sent` line carries `"alerts": ["over_temp"]`; the dashboard badge turns to `alert: over temp`; Recent events shows `alert raised: over temp`. Let go: after three readings at or below `temp_clear_c`, `alert cleared: over temp`.

**Say:** the alert state lives in the device's actor, is evaluated per reading in sequence order, and is returned to the device in the ingest response. There is no `power_lost` alert for this device: it does not report `on_mains`.

## 3. KV and the actor, before and after (1 min)

**Do (T3):** Put thresholds back to a safe range: `./fieldlink config temp_high_c=35 temp_clear_c=33`. Then `./fieldlink state esp32-01`, breathe on the sensor, then `./fieldlink state esp32-01` again after the next `sent` line.

**Expect:** the first `state` shows the actor's latest reading, its sequence tracking and `alerts active none`. Within one report, `humidity_pct` in the second state is visibly higher than in the first, and the dashboard tile reflects it.

**Say:** the threshold lives in KV and reaches the actor as an argument of each ingest call, so a KV write needs no deploy. The alert in step 2 needed three consecutive readings above the threshold, counted in sequence order inside the actor, which is the one place that sees a device's readings one at a time.

## 4. Duplicates and out-of-order, on purpose (1 min)

**Do (T3):** `./fieldlink sim duplicates && ./fieldlink sim reorder`

**Expect:** both pass against the live backend. In T2, lines with `"outcome":"duplicate"`, and for the reorder scenario `"late":1`.

**Say:** the sample actor in the brief drops anything with `seq <= lastSeq`, which throws away every late reading. This one tracks the gaps, so a late reading fills its gap and a replay is still a duplicate.

## 5. Dead zone: Airplane Mode on the phone (2 min)

**Do:** turn Airplane Mode on, on the phone. Wait about 30 s. Turn it off again.

(Airplane Mode, not just the hotspot switch: with only the hotspot off the phone keeps its own data session, so the SIM still looks connected and the honest diagnosis is "device silent".)

**Expect:**
- T1: `send_failed` with a growing `retry_in_s`, or `path_blocked` if the gateway check fails first. Either way the board keeps sampling and queues readings to flash (`outbox.txt`); `pending` counts up.
- Dashboard, after about 20 s: `Device silent`. Recent events: `device offline after 20 s of silence`. Nothing called in to cause that; the actor's alarm fired.
- T3, while it is down: `./fieldlink diagnose esp32-01` → `NO_DATA_SESSION (layer: network)` once the Wireless API shows the SIM detached. Until it does, the verdict is `DEVICE_SILENT`; say which one you got and why.
- Back on the network: T1 shows one or more `sent` lines with `n` up to 20 (the firmware batches at most 20 readings per request); the dashboard chart fills in the missing readings at their original times; `device online` in events; ingest lag p95 jumps for that batch. `./fieldlink state esp32-01` shows `gaps open 0`.

**Say:** sampling and sending are decoupled: the sampler runs on its own timer, so a send that hangs in the dead zone does not cost a single reading. The outbox is in flash (`outbox.txt` and NVS for `seq`/`epoch`), the backlog goes out oldest first in batches of at most 20, and the readings keep the time they were taken.

## 6. "It went quiet." Which layer? (2 min)

Same symptom as step 5, different cause.

**Do (T3):** `./fieldlink sim-action esp32-01 standby`

**Expect:** readings stop arriving (the SIM is no longer allowed to pass data). After the watchdog deadline:

```
./fieldlink diagnose esp32-01
esp32-01: SIM_NOT_ENABLED  (layer: sim, confidence: high)
  The SIM is 'standby', so it is not allowed to pass data. The device is probably fine.
```

**Do:** `./fieldlink sim-action esp32-01 enable`. The backlog flushes as in step 5. If the phone does not pick the data session back up by itself, toggle Airplane Mode once.

**Say:** the device log looks identical in both cases. The difference is one live read of the Wireless API, and the canary rules the backend out first.

> SIM state changes are asynchronous. If `standby` takes longer than a minute to take effect, narrate it rather than wait: show `diagnose` reporting the SIM status moving.

## 7. The thing that broke (1 min)

> **TODO(author):** draft, written from this project's logs, measurements and commits. Check every line, put it in your own words, then delete this marker.

**Show:** the two log lines from [FIELD-NOTES.md](FIELD-NOTES.md), "The thing that broke": the certificate error, and the `tls_failed_heap` line whose last number is 20.

**Say (about one minute):**

- "In a two-hour run the board lost nothing, but one TLS handshake in a hundred failed, and the error said the server's certificate was not correctly signed."
- "So it looked like a server problem. It was not: a laptop checking the same host every five seconds never saw a bad chain."
- "I made the firmware log how low its memory had been whenever a handshake failed. The answer was 20 bytes. The TLS library had run out of memory in the middle of a signature check and reported it as a bad signature."
- "The memory had gone to my own firmware: I had given the Python heap 30 kB at start so it would not grow later, and TLS needed that room."
- "The first fix, giving it less, broke something else. Single readings were fine, but a backlog batch stalled for 200 seconds, because the Python heap grew in the middle of the request and took the network stack's memory. I only saw that because I forced a backlog instead of trusting the happy path."
- "What is in the repo now: a number chosen from measurements at both ends, batches sized to the memory that is free, and a log line that names the real cause."

## 8. If time allows: change the device from the cloud

**Do (T3):** `./fieldlink command esp32-01 set_interval seconds=2`

**Expect:** the board logs `command ... result=interval is now 2s` on its next report and starts reporting every 2 s. The dashboard's readings-per-minute rises.

The new interval is stored in the board's flash config, so it survives a restart, as a setting pushed from the cloud should.

## 9. If time allows: rotate a key, no deploy

**Do (T3):** `./fieldlink rotate esp32-01`

**Expect:** within 30 s T1 shows `auth_rejected` and `pending` growing; nothing is dropped. Put the new `DEVICE_SECRET` in `device/esp32/config.json`, restart the board (power-cycle or soft reset), and the backlog flushes.

## Questions to be ready for

- **Why an actor and not KV for dedupe?** KV is last-write-wins with no transactions; two copies of a reading arriving together would both read "not seen". An actor runs one call at a time.
- **What happens to the watchdog if the actor's alarm handler throws?** It is retried three times and then deleted, so the handler never throws: it catches, logs, and re-arms.
- **What does a report cost?** [BENCHMARK.md](../BENCHMARK.md).
- **What breaks at 10,000 devices?** The fleet view first: it fans out to every actor. README, "What changes at 10,000 devices".
- **What is not verified?** README, "Limits and known gaps".
