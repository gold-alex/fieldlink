# Demo script

Ten minutes, live, on the real device and the real SIM. Each step says what to do, what should appear, and what it demonstrates. Steps 1 to 7 are the required demo; 8 and 9 are there if time allows.

> **TODO(author):** rehearse this end to end on the deployed backend and adjust the timings. Anything marked "expect" below is what the code is built to do and what the local backend does; confirm each on the platform before relying on it in front of people.

## Before the call

- [ ] Backend deployed; `curl -s $INGEST_URL/health` answers `ok`.
- [ ] iPhone: Telnyx eSIM is the data line, Allow Cellular Data Switching off, Wi-Fi off, Personal Hotspot on, charged. (With switching on, step 6 fails silently: the phone moves to your other line and readings keep arriving.)
- [ ] Laptop: tethered to the phone by cable with its own Wi-Fi off (or joined to the hotspot), Ethernet unplugged, charger **plugged in**.
- [ ] `./fieldlink doctor --require-cellular` is all `ok`.
- [ ] Three terminals and one browser tab:
  - T1: `./fieldlink run --require-cellular --interval 5`
  - T2: `telnyx-edge logs telemetry-ingest --tail`
  - T3: free, for commands
  - Browser: the dashboard (`$FLEET_API_URL/`, admin token pasted)
- [ ] `./fieldlink config expected_interval_s=5` so the watchdog deadline is 20 s (3 missed reports + 5 s grace) and nobody waits on stage.
- [ ] Fallback if the venue has no signal: `cd edge && npm run dev` and `./fieldlink sim stream`. Say that it is the local backend.

## 1. A real reading, over cellular (1 min)

**Do:** point at T1.

**Expect:** a `sent` line every 5 s with `status=200`, the temperature, `wire_up` / `wire_down` byte counts, and `route=gateway 172.20.10.1` in the start line. In T2, one JSON line per request with `device_id`, `seq`, `outcome":"accepted"` and `latency_ms`.

**Do (T3):** `./fieldlink sim-sessions mbp-field-01`

**Expect:** the newest row is a `data` session on APN `data00.telnyx`, with the radio technology and the network (MCC-MNC) the phone is attached to.

**Say:** the sensor is this laptop's battery controller. The agent refuses to send unless its default route is the phone, and the phone's Wi-Fi is off. That table is not mine: it is what the Telnyx core recorded for this SIM, and it is the only way to read the radio side when the modem is a phone.

## 2. State change: pull the charger (1 min)

**Do:** unplug the laptop's charger.

**Expect:** within one interval, T1 shows `on_mains=False alerts=["power_lost"]`; the dashboard badge turns to `alert: power lost`; Recent events shows `alert raised: power lost`. Plug it back in: `alert cleared`.

**Say:** the alert state lives in the device's actor, is evaluated per reading in sequence order, and is returned to the device in the ingest response.

## 3. KV and the actor, before and after (1 min)

**Do (T3):** `./fieldlink state mbp-field-01`, then `./fieldlink config temp_high_c=20 temp_clear_c=18` (any threshold below what the pack is reading), then `./fieldlink state mbp-field-01` again after three more readings.

**Expect:** the first `state` shows the actor's latest reading, its sequence tracking and `alerts active none`. Within 15 s of the config change plus three readings, T1 shows `over_temp` in `alerts`, the dashboard badge changes, and the second `state` shows `alerts active over_temp` with `max_seq` three higher. Put it back: `./fieldlink config temp_high_c=35 temp_clear_c=33`.

**Say:** the threshold lives in KV and reaches the actor as an argument of each ingest call, so that was a KV write and no deploy. The alert needed three consecutive readings above the threshold, counted in sequence order inside the actor, which is the one place that sees a device's readings one at a time.

## 4. Duplicates and out-of-order, on purpose (1 min)

**Do (T3):** `./fieldlink sim duplicates && ./fieldlink sim reorder`

**Expect:** both pass against the live backend. In T2, lines with `"outcome":"duplicate"`, and for the reorder scenario `"late":1`.

**Say:** the sample actor in the brief drops anything with `seq <= lastSeq`, which throws away every late reading. This one tracks the gaps, so a late reading fills its gap and a replay is still a duplicate.

## 5. Dead zone: Airplane Mode on the phone (2 min)

**Do:** turn Airplane Mode on, on the phone. Wait about 30 s. Turn it off again.

(Airplane Mode, not just the hotspot switch: with only the hotspot off the phone keeps its own data session, so the SIM still looks connected and the honest diagnosis is "device silent".)

**Expect:**
- T1: `path_blocked` (the default route is no longer the phone) or, if the link stays up without data, `send_failed` with a growing `retry_in_s`. Either way `pending` counts up and sampling continues.
- Dashboard, after about 20 s: `Device silent`. Recent events: `device offline after 20 s of silence`. Nothing called in to cause that; the actor's alarm fired.
- T3, while it is down: `./fieldlink diagnose mbp-field-01` → `NO_DATA_SESSION (layer: network)` once the Wireless API shows the SIM detached. Until it does, the verdict is `DEVICE_SILENT`; say which one you got and why.
- Back on the network: T1 shows one `sent` line with `n` greater than 1; the dashboard chart fills in the missing readings at their original times; `device online` in events; ingest lag p95 jumps for that batch.

**Say:** sampling and sending are decoupled: the sampler runs on its own thread, so a send that hangs in the dead zone does not cost a single reading (`agent_stop` reports `samples_missed`, which should be 0). The outbox is on disk, the backlog goes out as one batch, and the readings keep the time they were taken.

## 6. "It went quiet." Which layer? (2 min)

Same symptom as step 5, different cause.

**Do (T3):** `./fieldlink sim-action mbp-field-01 standby`

**Expect:** readings stop arriving (the SIM is no longer allowed to pass data). After the watchdog deadline:

```
./fieldlink diagnose mbp-field-01
mbp-field-01: SIM_NOT_ENABLED  (layer: sim, confidence: high)
  The SIM is 'standby', so it is not allowed to pass data. The device is probably fine.
```

**Do:** `./fieldlink sim-action mbp-field-01 enable`. The backlog flushes as in step 5. If the phone does not pick the data session back up by itself, toggle Airplane Mode once.

**Say:** the device log looks identical in both cases. The difference is one live read of the Wireless API, and the canary rules the backend out first.

> SIM state changes are asynchronous. If `standby` takes longer than a minute to take effect, narrate it rather than wait: show `diagnose` reporting the SIM status moving.

## 7. The thing that broke (1 min)

> **TODO(author):** tell the real story from [FIELD-NOTES.md](FIELD-NOTES.md): what you saw, what you thought it was, what it actually was, and what in the repo changed because of it. One minute. Show the log line or the screenshot that gave it away.

## 8. If time allows: change the device from the cloud

**Do (T3):** `./fieldlink command mbp-field-01 set_interval seconds=2`

**Expect:** T1 logs `command ... result=interval is now 2s` on its next report and starts reporting every 2 s. The dashboard's readings-per-minute rises.

The new interval is stored in the device's state file, so it survives a restart, as a setting pushed from the cloud should. `--interval` on the command line replaces it, which is why T1 in the checklist always passes `--interval 5`: a rehearsal of this step cannot change the pace of the next run.

## 9. If time allows: rotate a key, no deploy

**Do (T3):** `./fieldlink rotate mbp-field-01`

**Expect:** within 30 s T1 shows `auth_rejected` and `pending` growing; nothing is dropped. Put the new `DEVICE_SECRET` in `.env`, restart the agent, and the backlog flushes.

## Questions to be ready for

- **Why an actor and not KV for dedupe?** KV is last-write-wins with no transactions; two copies of a reading arriving together would both read "not seen". An actor runs one call at a time.
- **What happens to the watchdog if the actor's alarm handler throws?** It is retried three times and then deleted, so the handler never throws: it catches, logs, and re-arms.
- **What does a report cost?** [BENCHMARK.md](../BENCHMARK.md).
- **What breaks at 10,000 devices?** The fleet view first: it fans out to every actor. README, "What changes at 10,000 devices".
- **What is not verified?** README, "Limits and known gaps".
