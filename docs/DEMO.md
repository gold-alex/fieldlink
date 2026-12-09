# Demo script

Ten minutes, live, on the real device and the real SIM. Each step says what to do, what should appear, and what it demonstrates. Steps 1 to 7 are the required demo; 8 and 9 are there if time allows.

> **Run end to end over the SIM on 2026-12-09, 23:13 to 23:41 UTC, after the submission was sent**: every step except 7 (which is spoken), typed by me, with T1, T2 and the dashboard open. The record, with the SIM's own usage records for the run, is in [`bench/results/20261209T231322Z-demo-run/`](../bench/results/20261209T231322Z-demo-run/). On the dashboard I watched the alert being raised and cleared and the tile going offline and coming back; the times of those transitions are from the actor's events, and the duplicate and late lines of step 4 are confirmed from the function log. An earlier rehearsal the same evening (22:05 to 22:30 UTC, steps 1 to 6 without the dashboard or T2, [`bench/results/20261209T220551Z-demo-rehearsal/`](../bench/results/20261209T220551Z-demo-rehearsal/)) is where the notes marked "From the rehearsal" come from; the notes marked "From the full run" come from this one.

## Before the call

- [ ] Backend deployed; `curl -s $INGEST_URL/health` answers `ok`.
- [ ] iPhone: Telnyx eSIM is the data line, Allow Cellular Data Switching off, not joined to any Wi-Fi network (leave the Wi-Fi radio itself on: the hotspot needs it to serve the ESP32), Personal Hotspot on, "Maximize Compatibility" on, renamed to plain ASCII, charged. (With switching on, step 5 fails silently: the phone moves to your other line and readings keep arriving.)
- [ ] ESP32: plugged into the laptop's USB port, which powers it and carries the serial log (this dev board has one USB port for both), BME280 wired VIN→3V3, GND→GND, SCK→GPIO 22, SDI→GPIO 21, firmware flashed with `expected_gateway` set to `172.20.10.1`.
- [ ] Laptop: stays on its normal internet connection (not the hotspot). Only the ESP32 joins the hotspot. The laptop is not in the telemetry path: the USB cable gives the board power and gives you its log, nothing else. (On a battery pack the board runs the same, but then there is no T1: show the dashboard and T2 instead.)
- [ ] The phone is on the Settings → Personal Hotspot screen before the board gets power, and stays there. From the rehearsal: with the phone elsewhere the board logged `wifi_join_failed` for minutes and joined within seconds of that screen being opened.
- [ ] From the full run: `mpremote ... repl` does not restart the board when it connects (a serial tool that pulses the reset line does). If the board is ever found looping on `SensorError('I2C read from BME280 failed: [Errno 19] ENODEV')`, unplug the USB cable for five seconds (seen once: 31 restarts with the same error, cleared by removing power). The cause is not known. I first put it down to the restart landing in the middle of a sensor read; bench tests the same evening did not bear that out (35 restarts timed to land mid-read, and a read abandoned with the sensor holding the data line: the sensor answered every time, [`bench/results/20261209T224300Z-sensor-bench/`](../bench/results/20261209T224300Z-sensor-bench/)). A marginal connection is what is left: press the four sensor wires home and tape them. Open T1 before the call.
- [ ] Three terminals and one browser tab:
  - T1: `device/.venv/bin/mpremote connect /dev/cu.usbserial-0001 repl`
  - T2: `telnyx-edge logs telemetry-ingest --tail` (the function's log: one `ingest` line per report). What the actor does by itself, such as the watchdog's `device_offline` event in step 5, is in a second stream: `telnyx-edge actors logs Device --tail --type runtime`. Open it in a fourth terminal if there is room.
  - T3: free, for commands
  - Browser: the dashboard (`$FLEET_API_URL/`, admin token pasted)
- [ ] Make the demo faster, in this order. First `./fieldlink command esp32-01 set_interval seconds=5` (a downlink command) and wait for the board's `command` line in T1 saying `interval is now 5s`.
- [ ] Only then `./fieldlink config expected_interval_s=5`, so the watchdog deadline is 20 s (3 missed reports + 5 s grace) and nobody waits on stage. Done the other way round, a board still reporting every 10 s is marked offline between reports.
- [ ] Do not run `./fieldlink sim watchdog` or `./fieldlink sim all --slow` against the live backend on the day: that scenario lowers the fleet-wide heartbeat setting for about a minute and marks the real board offline.
- [ ] Fallback if the venue has no signal: the board cannot be moved to a local backend on the spot (another key, plain HTTP, a redeploy). Fall back to a simulated device and say so: `./fieldlink sim stream --overtemp-at 20 --powerloss-at 50` from the laptop against the live backend, or against `cd edge && npm run dev` if there is no network at all.

## 1. A real reading, over cellular (1 min)

**Do:** point at T1.

**Expect:** a `sent` line every 5 s (and, if the board has just been powered, `wifi_joined`, `heap_pinned` and `ntp_synced` before them) with `status`, `n`, `seq_min`/`seq_max`, `accepted`, `duplicate`, `pending`, `rtt_ms`, and `wire_up`/`wire_down` byte counts, and `gateway 172.20.10.1` in the join line. The measured values (`temp_c`, `humidity_pct`, `pressure_hpa`) are read from the dashboard or `./fieldlink state esp32-01`, not from the board's log. In T2, one JSON line per request with `device_id`, `seq`, `outcome":"accepted"` and `latency_ms`. `seq` and `epoch` continue across the reboot.

**Do (T3):** `./fieldlink sim-sessions esp32-01`

**Expect:** recent rows of type `data` on a Telnyx APN, with the radio technology and the network (MCC-MNC) the phone is attached to. The network names the APN its own way (`dc2-telnyx-internet-01.mnc210.mcc311.gprs` on the day), not the `data00.telnyx` typed into the phone.

**Say:** the sensor is a BME280 on an ESP32 dev board. The agent refuses to send unless its Wi-Fi gateway is the configured hotspot address — that is the gateway guard, this board's version of `--require-cellular`. That table is not mine: it is what the Telnyx core recorded for this SIM, and it is the only way to read the radio side when the modem is a phone.

## 2. State change: warm the sensor (1 min)

**Do (T3):** `./fieldlink state esp32-01` to read the current `temp_c`, then `./fieldlink config temp_high_c=<current + 1> temp_clear_c=<current>` (thresholds just above the ambient reading). Warm the BME280 by holding the board between two fingers.

**Expect:** after three consecutive readings above the threshold (three intervals, so about 15 s at a 5 s interval, plus the time the sensor takes to warm), T1's `sent` line carries `"alerts": ["over_temp"]`; the dashboard badge turns to `alert: over temp`; Recent events shows `alert raised: over temp`. Let go: after three readings at or below `temp_clear_c`, `alert cleared: over temp`.

> From the rehearsal: the alert was raised as described (20.7 °C at rest, threshold 22.7, raised at 23.1 after about 40 s of holding the sensor). It did not clear after letting go: at a 5 s interval the board warms its own sensor, and the reading kept rising to 23.4 °C with no hand on it. Do not wait for it on stage; the threshold reset in step 3 cleared it on the next readings.
>
> From the full run: fingers took the sensor from 21.3 °C to 23.06 °C and no further, so a threshold 2 °C above the room (23.3) was never reached. Lowered to 22.8, the alert was raised on the third reading. Hence 1 °C above the room in the command above.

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
- T1: `wifi_reconnect`, then `wifi_join_failed` repeating while the hotspot is gone. A request already in flight when the hotspot drops shows one `send_failed` (stage `dns`); after that there are none: Airplane Mode takes the hotspot down with it, the board knows it has no network and does not try. Readings it had already taken stay in flash (`outbox.txt`); it takes no new ones until it has rejoined (see "Say" below). (`path_blocked` is a different case: the board joined a network whose gateway is not the phone's.)
- Dashboard, after about 20 s: `Device silent`. Recent events: `device offline after 20 s of silence`. Nothing called in to cause that; the actor's alarm fired.
- T3, while it is down: `./fieldlink diagnose esp32-01` → `NO_DATA_SESSION (layer: network)` once the Wireless API shows the SIM detached. Until it does, the verdict is `DEVICE_SILENT`; say which one you got and why.
- Back on the network: T1 shows `wifi_joined`, then one or more `sent` lines with `n` up to 20 (the firmware batches at most 20 readings per request); the dashboard chart fills in the readings the board was holding, at their original times, and shows a gap in time for the outage itself; `device online` in events; ingest lag p95 jumps for that batch. `./fieldlink state esp32-01` shows `gaps open 0`.

> Seen once over the SIM (2026-12-09, a 15 s toggle at 21:42 UTC, the phone left on the Personal Hotspot screen; log in [`bench/results/20261209T213456Z-esp32-session-closed/board.log`](../bench/results/20261209T213456Z-esp32-session-closed/board.log)): one `send_failed` at stage `dns`, `wifi_reconnect`, a `fatal` (`Wifi Internal State Error`) and an automatic restart, `wifi_joined` 16 s after the failed request, three `ntp_failed` before `ntp_synced`, then a `sent` with `n` 3. That is 37 s from the failed request to the backlog being accepted, and `gaps open 0` afterwards. The dashboard and `diagnose` lines above were not watched during it, and a 30 s outage has not been tried: on a longer one expect `wifi_join_failed` repeating, with the same `fatal` and restart about every half minute, as the board does at power-up with no hotspot. If it does not rejoin within a minute, open Settings → Personal Hotspot on the phone and leave that screen open.

> From the rehearsal (about 25 s of Airplane Mode at 22:12 UTC): last `sent` at 22:11:49, one `send_failed` (stage `io`) at 22:12:00 with 3 readings pending, `fatal` (`Wifi Internal State Error`) and an automatic restart, the backend's `OFFLINE` and `DEVICE_SILENT` at 22:12:14, `wifi_joined` at 22:12:29, `ntp_synced` on the fourth attempt at 22:12:49, then the pending readings accepted; `gaps open 0`, `lost 0`, one duplicate counted for the request that was cut off. `diagnose` said `DEVICE_SILENT`, not `NO_DATA_SESSION`: the SIM's record had not caught up in 25 s.

**Say:** readings already taken are safe: the outbox is in flash (`outbox.txt` and NVS for `seq`/`epoch`), the backlog goes out oldest first in batches of at most 20, and the readings keep the time they were taken. A send that hangs does not block sampling. What the rehearsal showed is the limit of that: when the Wi-Fi link itself drops, the firmware stops its agent and restarts to rejoin, and it does not sample until it is back. So an outage shows up as a hole in time with no hole in `seq` (four readings held across a four-and-a-half-minute outage in step 6). Say so; it is the next thing to fix in the firmware.

## 6. "It went quiet." Which layer? (2 min)

Same symptom as step 5, different cause.

**Do (T3):** `./fieldlink sim-action esp32-01 disable`

**Expect:** readings stop arriving within seconds (the SIM is no longer allowed to pass data, and the phone's hotspot drops with it). After the watchdog deadline:

```
./fieldlink diagnose esp32-01
esp32-01: SIM_NOT_ENABLED  (layer: sim, confidence: high)
  The SIM is 'disabled', so it is not allowed to pass data. The device is probably fine.
```

**Do:** `./fieldlink sim-action esp32-01 enable`, wait for `diagnose` to stop saying `SIM_NOT_ENABLED` (45 s in the rehearsal), then toggle Airplane Mode once: the phone did not pick the data session back up by itself in two minutes. The backlog flushes as in step 5.

**Say:** the device log looks identical in both cases. The difference is one live read of the Wireless API, and the canary rules the backend out first.

> From the rehearsal: `disable` sent at about 22:24:00 UTC, the board's last reading at 22:24:02, `SIM_NOT_ENABLED` from `diagnose` by 22:24:51; `enable` sent at 22:25:16, the SIM `enabled` again at 22:26:01, the board online at 22:28:58 after an Airplane Mode toggle, `gaps open 0`. A second `disable` while the first is in progress is refused by Telnyx with a 422 (error 10027), which the fleet API passes on as a 502.
>
> This step was first written with `standby`, and that does not work: a SIM in `standby` kept its data session and the board kept reporting for more than four minutes, and when the phone re-attached Telnyx set the SIM back to `enabled` by itself. `standby` is a parked state that ends when the SIM next connects, not a way to cut a device off.

## 7. The thing that broke (1 min)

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

**Expect:** within 30 s T1 shows `auth_rejected` and `pending` growing; nothing is dropped. To finish: put the new secret in `device/esp32/config.json` as `device_secret`, close the REPL in T1 with Ctrl-] (it holds the serial port), run `scripts/esp32-deploy.sh` (it copies the config to the board and leaves the board stopped at the REPL), unplug the board for five seconds, plug it back in and reopen T1. The backlog flushes with the new key.

> From the full run: `auth_rejected` (status 401) at 23:32:21, within the half minute the script allows, `pending` growing. After the deploy I restarted the agent with Ctrl-D at the REPL, and that was wrong: a soft reboot leaves the Wi-Fi stack's memory in place, the agent logged `heap_not_pinned`, sent one reading under the new key and then stalled. After removing power: `heap_pinned`, then `sent` with `n` 20, 20, 20 and 8: the 61 readings pending at start and those taken while they went out. Restart this board by its power or its reset line, not from the REPL.
>
> To keep the secret off the screen, pipe it straight into the config: `./fieldlink rotate esp32-01 | python3 -c 'import sys,json; s=sys.stdin.read().strip().split("=",1)[1]; p="device/esp32/config.json"; c=json.load(open(p)); c["device_secret"]=s; t=json.dumps(c,indent=2); open(p,"w").write(t)'`

## Questions to be ready for

- **Why an actor and not KV for dedupe?** KV is last-write-wins with no transactions; two copies of a reading arriving together would both read "not seen". An actor runs one call at a time.
- **What happens to the watchdog if the actor's alarm handler throws?** It is retried three times and then deleted, so the handler never throws: it catches, logs, and re-arms.
- **What does a report cost?** [BENCHMARK.md](../BENCHMARK.md).
- **What breaks at 10,000 devices?** The fleet view first: it fans out to every actor. README, "What changes at 10,000 devices".
- **What is not verified?** README, "Limits and known gaps".
