# Field notes

What actually happened getting a device onto the Telnyx network and reporting through it. This file is the record the challenge asks for: modem, radio technology, APN, provisioning steps, what failed.

## Setup as run

| | |
|---|---|
| Date | 2026-12-09 |
| Router / modem | iPhone 15, iOS 27.2.1, sharing the eSIM through Personal Hotspot (modem firmware version not recorded) |
| SIM | Telnyx eSIM, ICCID ending 9877, `sim_card_id` `a69df3ec-bf17-4330-884d-57e5c3a03cde`, in SIM card group `4433d47b-0689-46b0-be32-43a80056a0a1` with a 512 MB data limit (the limit comes from the group) |
| Device | Inland ESP32 dev board (ESP32-D0WD-V3, 4 MB flash), MicroPython v1.29.0, `ESP32_GENERIC` build, firmware from `device/esp32/` |
| Sensor | Adafruit BME280 breakout on I2C at `0x77` (chip id `0x60`): temperature, humidity, pressure |
| Link between device and router | The hotspot's Wi-Fi, for the board and for the benchmark laptop. USB tethering was tried for the laptop: with the Telnyx line carrying data the phone never handed the Mac an address over the cable |
| Phone settings | Cellular Data on the Telnyx eSIM from about 18:43 UTC (before that it was on the phone's primary line: see "What failed", item 8), Personal Hotspot with Maximize Compatibility, the phone not joined to any Wi-Fi network |
| APN | `data00.telnyx` |
| Carrier attached to | PLMN 310-260 for the benchmark; 311-480 for about two minutes earlier the same morning (`./fieldlink sim-sessions esp32-01`). 310-260 is T-Mobile US and 311-480 is Verizon; the eSIM roams on both |
| Radio access technology | EUTRA (LTE), as the network recorded it. Band not recorded |
| Signal | RSRP -119 dBm, RSRQ -12 dB, SNR 5.4 dB on the Telnyx line (LTE serving cell, iPhone Field Test Mode), read once at about 21:39 UTC in the same indoor spot, after the benchmark runs and during the board's run. That is a weak signal. Not recorded during the runs themselves |

## Provisioning, step by step

About ten minutes, in the Telnyx portal and on the phone:

1. Bought an eSIM in the Telnyx portal and put it in a SIM card group with a 512 MB data limit. The limit is a property of the group; the SIM object itself shows none, which is why `diagnose` reports "limit from group".
2. Installed the eSIM on the iPhone as a second line.
3. Entered the APN `data00.telnyx` for the line, for Cellular Data and for Personal Hotspot.
4. Turned Personal Hotspot on with Maximize Compatibility, for the ESP32's 2.4 GHz radio.
5. Registered the device against the SIM: `./fieldlink provision esp32-01 --sim <sim_card_id>`.

The step that is missing from this list, and was missing on the day, is selecting the Telnyx line under Settings → Cellular → Cellular Data. See "What failed", item 8.

## Proof the telemetry went over cellular

One run: the board on the phone's hotspot from 19:43 UTC on 2026-12-09, with the Telnyx eSIM as the phone's data line. The pieces, in the order they establish the path:

**1. The board joined the phone and nothing else.** From its serial log (the clock reads 2000-01-01 until NTP answers):

```json
{"rssi": -40, "evt": "wifi_joined", "level": "info", "ip": "172.20.10.12", "gateway": "172.20.10.1", "component": "device", "ts": "2000-01-01T00:00:02Z"}
{"dropped": 0, "pending": 1, "expected_gateway": "172.20.10.1", "ts": "2000-01-01T00:00:02Z", "evt": "agent_start", "epoch": 1796780412, "tls": true, "next_seq": 3526, "component": "device", "interval_s": 10.0, "level": "info", "sensor": "BME280 on I2C 0x77", "device_id": "esp32-01"}
{"duplicate": 0, "status": 200, "evt": "sent", "seq_min": 3530, "accepted": 1, "seq_max": 3530, "ts": "2026-12-09T19:44:14Z", "rtt_ms": 4055, "n": 1, "wire_up": 440, "component": "device", "pending": 0, "wire_down": 38, "level": "info"}
```

**2. That reading arrived.** The ingest function's line for the same `seq`, from `telnyx-edge logs telemetry-ingest` (it proves arrival, not the path: the platform does not expose the caller's address):

```json
{"ts":"2026-12-09T19:44:15.373Z","level":"info","component":"telemetry-ingest","evt":"ingest","req_id":"2290e723a025","device_id":"esp32-01","transport":"https","status":200,"outcome":"accepted","latency_ms":1652,"bytes_in":174,"n":1,"seq":3530,"epoch":1796780412,"kid":"k1","accepted":1,"late":0,"duplicate":0,"stale_epoch":0,"rejected":0,"lag_ms":3411,"lag_oldest_ms":3411,"skew_ms":3322}
```

**3. The SIM had a data session, and the network recorded it.** `./fieldlink sim-sessions esp32-01` during the run:

```
  seen by network       type  state   radio  network  apn                                        ip
  2026-12-09T17:57:15Z  data  create  EUTRA  310-260  dc2-telnyx-internet-01.mnc210.mcc311.gprs  100.123.192.102
  2026-12-09T17:57:11Z  data  create  EUTRA  310-260  dc2-telnyx-internet-01.mnc210.mcc311.gprs  100.123.240.113
```

and `./fieldlink diagnose esp32-01`: `sim.live_data_session  connected on PLMN 310-260`.

**4. Traffic through that hotspot carried that session's address.** At 19:49 UTC, while the board was reporting, the Mac joined the same hotspot for a minute and asked three public DNS services where its queries were arriving from ([`bench/results/20261209T194915Z-egress-check.txt`](../bench/results/20261209T194915Z-egress-check.txt)):

```
opendns: 100.123.240.113
google:  "64.16.243.224"
akamai:  100.123.240.113
```

`100.123.240.113` is the address of one of the SIM's open data sessions in the connectivity log above. It is a carrier-private address, so those two answers came from before any address translation: inside the carrier's network. `64.16.243.224` is in `64.16.224.0/19`, registered to TELNYX LLC. This is the step that ties the bytes to the SIM; steps 1 to 3 were all true during the morning run that went over the phone's other line.

**5. What the data counter said.** 0.0113 MB before the run and 0.011873 MB at its end: a rise of 573 bytes while the board alone sent more than 53 kB. It is not evidence either way while the session is open: on this SIM usage is posted when the data session ends (see "What failed", item 13).

Other networks were ruled out by the board's gateway guard (it refuses to send unless its gateway is `172.20.10.1`), by the phone not being joined to any Wi-Fi network, and by step 4.

## What failed

Items 1 to 7 happened before the SIM carried any traffic: on the bench, over lab Wi-Fi, against the deployed backend. Items 8 to 13 are the cellular session. Times are UTC on 2026-12-09 unless a date is given.

1. **The first ESP32 firmware could not complete a TLS handshake at all** (2026-12-08). Symptom: `ENOMEM` during the handshake, with about 137 kB of system heap free at boot. Cause: importing the firmware as `.py` compiled it on the board (compiling `flcore.py` alone took 59 kB of system heap), and even precompiled, the agent outgrew the initial Python heap, which then doubled and left about 15 kB for TLS. Fix: precompile the modules with `mpy-cross`, and let the Python heap grow once, by a bounded amount, right after Wi-Fi joins. Commits `63dd775` (not working over TLS) to `44ee039` (reaches the live ingest).
2. **Every `GET /v1/devices/<id>` answered 500 on the first deploy while ingest kept working** (2026-12-08). Cause: the platform's actor codec refuses an object graph with a repeated reference, and `Device.snapshot` returned the latest reading twice as one object. The local stand-ins accepted it. Fix and the test that now catches the class are in the note under "Platform behaviour to confirm". Commit `4ed1fa5`.
3. **About 1 TLS handshake in 100 failed on the board** with "The certificate is not correctly signed by the trusted CA" (first seen 04:08, cause proven 05:32, fix confirmed by a soak ending 07:36). This is the story told under "The thing that broke".
4. **My fix for item 3 stopped backlogs from draining** (05:54 to 06:35). Giving the Python heap only 12 kB was fine for single readings; a 20-reading batch then stalled for 201 s on every attempt. Found by forcing a backlog on purpose (the device disabled in the registry for four minutes) rather than only watching single readings go through. Also under "The thing that broke".
5. **A CI run failed on a test that passed locally** (2026-12-08). Cause: the test's own TLS server counted bytes after sending them, so the client could read the reply and compare totals before the server had counted. Fix: count before sending. Commit `7ae7845`.
6. **Running the simulator's watchdog scenario against the live backend marked the real device offline three times.** The scenario lowers the fleet-wide heartbeat setting for about a minute, and `esp32-01` was reporting every 15 s. The scenario now prints a warning, and the demo script says not to run it during a demo.
7. **The first draft of the demo script named an alert that does not exist** (`temp_high`, raised "within one interval"). The alert is `over_temp` and it needs three consecutive readings. Caught by reading the script against the code before rehearsing it.

8. **The first "cellular" run was not on the Telnyx SIM.** The phone's hotspot was up, the board joined gateway `172.20.10.1`, `diagnose` said `live_data_session: connected` on PLMN 310-260, and 180 readings arrived in 30 minutes. All of that was true and none of it showed which line carried the data: the phone's data line was still the primary carrier. The one number that disagreed was the SIM's data counter, flat at 0.0113 MB through the whole run, and it was explained away as lag. An attached SIM with a data session is not a SIM carrying this traffic. That run is not counted anywhere.
9. **What did show the line:** the address the traffic arrives from. A what-is-my-address page opened on the phone named Telnyx as the provider after the data line was switched. Then, from the Mac on the hotspot, two what-is-my-address lookups over DNS reported our source as `100.123.240.113`, which is the address of one of the SIM's open data sessions in its own connectivity log, and a third reported `64.16.243.224`, in a range registered to TELNYX LLC. That is the check to run first, not last.
10. **A laptop on a hotspot is not a quiet client.** The moment the Mac's only route was the phone, its own background traffic sent 2.6 MB up the link in 10 s, enough to make every DNS lookup time out (three lost pings in four, 1.5 s round trips) and, on the Telnyx SIM, enough to use the group's 512 MB limit in about half an hour. The benchmark ran behind a packet filter that let out only DNS, DHCP, ICMP and the backend.
11. **That filter then blocked the benchmark.** The first rule allowed the backend's address as resolved at home. `*.telnyxcompute.com` resolves by location with a 60 s TTL, so through the SIM it was another address and every connection was refused locally. The runner now resolves the name after joining the hotspot and allows what it gets.
12. **USB tethering did not work on the Telnyx line.** The Mac saw the phone and a link, and got a self-assigned `169.254` address: no DHCP answer. Over the hotspot's Wi-Fi the same phone served the Mac at once. Not investigated further.
13. **The SIM's data counter did not move in about an hour of real use** (the phone browsing from about 18:45 UTC, then 5.09 MB of benchmark traffic ending 19:40). `current_billing_period_consumed_data` read 0.0113 MB at every one of 47 readings during the benchmark, and the connectivity log showed no record newer than the session created at 17:57 UTC. Telnyx's wireless detail records, pulled at 20:22 UTC, account for it: nine small records, mostly OTA, that sum to the counter's value within their rounding, and none for the data session carrying the traffic, which had not closed. The counter follows closed sessions: 15 seconds of Airplane Mode at 20:35 UTC ended the session, and within a minute the counter read 75.38 MB and a record for 54.07 MB down and 17.8 MB up appeared, billed at 5.61 USD. Most of that was the phone's own traffic, not telemetry. A device that holds one session all day shows nothing until it drops, and a data limit on the group presumably cannot act on usage it has not been told about; that last point was not tested. Once this was known, the benchmark was repeated with Airplane Mode before and after each run, and each run got its own record: 2.36 MB for eight idle minutes, 12.39 MB for the run.

## The thing that broke

**What was observed.** In a two-hour run over lab Wi-Fi against the deployed ingest, the board delivered 435 readings in sequence, none lost and none repeated, but 4 of 439 TLS handshakes failed with:

```
"evt": "send_failed", "stage": "tls", "error": "handshake with telemetry-ingest-...: The certificate is not correctly signed by the trusted CA"
```

All four fell inside one 11-minute window, and each succeeded on the retry one to three seconds later.

**What it looked like at first.** A certificate problem on the server side: a different chain served for a few minutes, or a rotation in progress. That was checked first and ruled out. A laptop made a verified handshake to the same host about every 5 s for 105 minutes; all 1,200 succeeded and the chain never changed, while the board failed four more times in the same window.

**Second theory: the trust anchor is too expensive.** By then the firmware had been changed to log the system heap's low-water mark whenever a handshake fails (`849549c`), so the next failure would say more. The host's chain ends in a 4096-bit RSA root. Measured on the board, verifying up to that root took 50-56 kB of system heap at the peak of a handshake; trusting the 2048-bit intermediate that issued the server's certificate took 40-49 kB. The firmware was changed to trust the intermediate first and fall back to the root (`e665430`). The failures did not stop: 2 in the next 226 handshakes.

**What it actually was.** Memory. Those two failures read:

```
{"evt": "tls_failed_heap", "idf": [..., [113840, 38920, 22528, 20]], "ts": "2026-12-09T05:32:46Z"}
{"evt": "send_failed", "stage": "tls", "error": "... (-17040, 'MBEDTLS_ERR_RSA_PUBLIC_FAILED+MBEDTLS_ERR_MPI_ALLOC_FAILED')", ...}
```

The last number is the least free memory that heap has ever had: 20 bytes. mbedTLS ran out of memory inside an RSA signature check, and most of the time reports that the same way it reports a bad signature. The certificate was never wrong. The firmware itself had caused it: to stop MicroPython's Python heap from growing at a bad moment, it let that heap grow once at start, by 30 kB, and that 30 kB came out of what TLS needs. With a session open only 12.6 kB was left, and the Wi-Fi driver's receive buffers come from the same heap.

**The fix that made it worse.** Cutting the 30 kB to 12 kB gave TLS room, and single readings went through. A forced backlog showed the cost: the first 20-reading batch never left. Each attempt stalled for 201 s and ended in `ETIMEDOUT`. Reproducing it with the heap figures printed around the request showed why. The Python heap, now too small for a 2 kB request, grew anyway, in the middle of the request, by taking the largest free block of system heap (26.9 kB). That left the network stack 4.3 kB, with no block larger than 1.9 kB. The usual check had not shown the Python heap was nearly full, because `gc.mem_free()` on this port includes the memory the heap could still grow into.

**What changed in the repo.**

- `device/esp32/flmain.py`: the one-time growth is 20 kB, chosen from measurements at both ends (18 kB of Python heap spare while a 20-reading batch is sent, 23 kB of system heap free with a session open). Requests are written without making a joined copy. The board restarts itself if requests keep failing while it is too short of memory for a handshake.
- `device/esp32/flapp.py`, `flcore.py`: each batch is cut to what the Python heap can hold without growing; a batch that fails after the connection is up is retried at half the size.
- `scripts/esp32-ca.py` and the `ca_fallback` setting: the board trusts the issuing intermediate first and the root second.
- New log events (`tls_failed_heap`, `py_heap_regrew`, `heap_short_restart`) so the next person sees the cause in the log, not a certificate error.
- Tests for each piece of logic, run under CPython in CI; the README's "Memory budget" has the measurements.

**Did it work.** With the 20 kB setting the board made 702 handshakes in 58 minutes at a 5 s interval (06:38 to 07:36 UTC, lab Wi-Fi, deployed ingest): none failed and the board did not restart. The 30 kB setting had failed 8 in 862. Backlogs of 63 and 88 readings, forced by disabling the device in the registry, drained in order in 20-reading batches at about 1 s a request, and the backend showed no gap and nothing lost through all of it. The build in this repository (the same sizing, with the review fixes on top) then made a further 328 requests in 43 minutes (07:37 to 08:20 UTC): no handshake failed and the board did not restart. The only failed requests in that time were eight HTTP 502 and 404 answers during two deploys of the function, and no reading was lost to them.

**Over the SIM.** The same build then ran for 20 minutes on the phone's hotspot with the Telnyx eSIM carrying the data (19:43:34 to 20:03:34 UTC, 2026-12-09): 121 requests, none failed, 122 readings accepted in sequence (`seq` 3525 to 3646), no handshake failure and no restart. Round trips were slower than on Wi-Fi, as expected for a roaming session routed through Telnyx's core: 2.9 s at the median, 4.5 s at the 95th percentile, 14.4 s at worst. The log is in [`bench/results/20261209T194334Z-esp32-on-sim/`](../bench/results/20261209T194334Z-esp32-on-sim/). The dropout behaviour was not exercised in this window: there was no network failure to recover from.

**What I would tell someone building on this board.** An error message from a constrained device names where it ran out, not why. Log the memory low-water mark next to every TLS failure from day one, and test the largest request the device can send, not only the usual one.

## Friction log

In the order they came up. Each is something seen on this account between 2026-12-07 and 2026-12-09.

1. **`telnyx-edge ship` was pleasantly easy.** Both functions shipped from their manifests in 20 to 40 s, with the module graph bundled from `main`, imports from a shared directory included.
2. **The actor codec is stricter than JSON, and the docs do not say so.** A return value containing the same object twice is refused with `CodecError: "failed to encode response: cannot encode circular reference at .window[N]"`, although nothing is circular. The error names the path, which made it quick to fix, but nothing local could have caught it: `JSON.stringify` and `structuredClone` both accept the shape.
3. **Whether an actor can read KV is not stated.** The actor docs say `this.env` holds "your bindings" and show secrets being read, never KV. The WebSocket path in this repo had to be written to work either way and to log which it found (`config_src`).
4. **`ws.send()` is not held for the storage commit.** The docs do say it ("`ws.send()` is immediate — and not held for durability"), but it means an acknowledgement over a WebSocket is weaker than an HTTP response from the same actor, and a device protocol has to be designed around that. A sentence saying so in the WebSocket guide would save the next person the discovery.
5. **TLS session resumption is mostly not honoured on `*.telnyxcompute.com`.** Tickets are issued with a 600 s hint, but 1 of 8 attempts resumed on TLS 1.3 and 0 of 6 on TLS 1.2. For a metered device that reconnects for every report, the full handshake is most of the bytes. An idle keep-alive connection survived 60 s and was gone at 120 s from an ordinary connection; over the SIM it survived 60 s and was gone at 90 s (one trial per gap).
6. **The certificate chain is heavy for a microcontroller.** The leaf and its intermediate are RSA-2048 and the chain ends in RSA-4096. On an ESP32 a verified handshake peaked at 40-56 kB of heap depending on the trust anchor. An ECDSA chain would likely cost a small device much less; that was not measured.
7. **`@telnyx/opencode` 0.1.5 does not enable the model the brief's examples use.** Kimi-K2.6 is the default and one of five enabled; `telnyx/moonshotai/Kimi-K3` had to be added in `~/.config/opencode/telnyx-models.json`.
8. **`opencode run` sometimes stalled with no output.** Redirecting its stdin from `/dev/null` avoided it.
9. **Inference spend is easy to underestimate.** Long Kimi-K3 sessions that iterated on the board cost about $6 each. The portal balance (`GET /v2/balance`) is close to real time and was the only reliable figure; an estimate from list prices and token counts ran about $5 high.
10. **A SIM's data limit can come from its group, and the SIM object does not show it.** `data_limit` on the SIM was empty; the 512 MB limit was the SIM card group's. `ipv4` and the network fields are null until there is a session.
11. **A deploy answers 404 for a few seconds.** While `telnyx-edge ship` replaced the ingest function, a device reporting every 5 s got a 502 and then three 404s over 18 s. A 404 from a URL that worked a moment ago reads like "wrong path", not "try again"; a 503 with `Retry-After` would tell a device what to do.
12. **An actor's `console.log` output is not in the function's log.** `telnyx-edge logs <function>` shows only the function's lines; what the actor does on its own (an alarm marking a device offline, a WebSocket publish) is in a second stream, `telnyx-edge actors logs <Type>`. I read the first for an hour, concluded the actor's lines were lost, and wrote that down before finding the second command in the CLI's help. Following one request now means two terminals and the `req_id`.
13. **`telnyx-edge logs` redacts anything shaped like 32 hex characters, including the platform's own `x-request-id`.** A function that logs the request id it was handed gets `[redacted]` on every line, with nothing saying why. I only noticed because I went looking for one specific request.

14. **"Live data session: connected" does not mean this traffic is on the SIM.** On a dual-SIM phone the session stays up while another line carries the data, and the data counter, which would settle it, did not move in the hour it was watched. What does settle it is in the connectivity log, but nothing points you there: the `ip` of the SIM's data session is the source address that servers inside Telnyx's network see, so asking a public DNS service "what address am I coming from" and comparing gives a yes or no in seconds. A line in the docs saying so would have saved a morning.
15. **The data counter's refresh time is not documented where I looked**, and it decides how a benchmark has to be designed: a harness that waits ten minutes for the counter to settle measures nothing if the counter updates only when the data session ends, which is what it turned out to do here. One sentence in the SIM usage docs ("usage is posted when a data session closes") would have changed the benchmark's design: close the session around every run.
16. **Edge Compute hostnames resolve by location.** Good for latency, and a trap for an allow-list: the address a function has from an office network is not the address it has from the SIM.

## Platform behaviour to confirm

The backend was developed against in-memory stand-ins, then checked against the published docs, the `@telnyx/edge-runtime` source and the real CLI bundler. These are the places where the deployed platform could still differ from what the code assumes. Each is ticked once it has been checked on the deployed backend, with what was found.

- [x] `telnyx-edge ship` accepts both bundles. (The CLI's bundler already handles the imports from `edge/shared/`: `telnyx-edge dev --generate-only` in `edge/ingest` builds it.) — 2026-12-09: both functions shipped from their umbrella manifests; the platform bundles the module graph from `main` itself and deployed in 20–40 s.
- [x] Bindings resolve: `DEVICES` and `FLEET_KV` in `telemetry-ingest`; `FLEET_DEVICES`, `FLEET_KV` and `TELNYX` in `fleet-api`. If one is missing the function answers 503 `bindings_missing` and logs which. — 2026-12-09: DEVICES/FLEET_KV in ingest and FLEET_DEVICES/FLEET_KV in fleet-api all resolve (authenticated reads and writes worked; no `bindings_missing`). `TELNYX` in fleet-api checked: `./fieldlink diagnose esp32-01` on the deployed backend returned the real SIM's status, live data session and data usage against the group limit.
- [x] Secrets are visible to the functions as `process.env.DEVICE_MASTER_KEY_K1` and `process.env.FLEET_ADMIN_TOKEN`. — signatures verified with the K1 master key (accepted readings) and the admin token authorized fleet-api calls; a missing token gets the uniform 401.
- [x] `fleet-api`, which ships no actor class, reaches the same `Device` instances as `telemetry-ingest` (provision through one, read through the other: `./fieldlink sim normal`). — simulator provisions through fleet-api, sends readings to telemetry-ingest, and reads matching state back through fleet-api.
- [x] The actor alarm fires close to its deadline with no traffic (`./fieldlink sim watchdog`). Note how late it was. — 2026-12-09: `sim watchdog` passed on the deployed backend (offline with nothing calling in, event recorded, back online on the next reading). Timing from six `device_offline` events on `esp32-01` the same day: the alarm ran 34.96 s after the last reading for a 35 s deadline (three times) and 6.90 to 6.91 s after it for a 7 s deadline (three times), so within 0.1 s of the deadline in all six. The small negative offset compares the ingest function's receive time with the actor's clock at the alarm; which of the two accounts for it was not looked into.
- [x] `env.TELNYX.simCards.retrieve(id)` returns the fields `edge/shared/src/sim.ts` reads (`status.value`, `live_data_session`, `current_billing_period_consumed_data`, `data_limit`). — 2026-12-09, for the eSIM with no traffic yet: status `enabled` with its reason text, `live_data_session` `disconnected`, consumed 0 MB, type `esim`, and the SIM card group id. The 512 MB limit came from the group (`limit_source: group`), not from a per-SIM `data_limit`. `ipv4` and the network (PLMN) were null with no session. With the SIM attached later the same day, `live_data_session` read `connected` and the PLMN read 310-260.
- [x] `env.TELNYX.simCards.listWirelessConnectivityLogs(id)` answers and `./fieldlink sim-sessions` shows rows. — 2026-12-09: the call answers through the binding. With the SIM attached, rows appear with type `data`, state `create`, `radio_access_technology` `EUTRA`, the PLMN, the APN as the network names it (`dc2-telnyx-internet-01.mnc210.mcc311.gprs`, not the `data00.telnyx` typed into the phone), a cell id and the session's address. No closing record appeared all day: every row still had a null `stop_time`.
- [x] SIM `standby` / `enable` through the binding work, and how long each takes to take effect. Note whether the phone re-attaches by itself after `enable` or needs Airplane Mode toggled. — 2026-12-09, in the demo rehearsal after submission: all three actions are accepted through the binding. `standby` changed the status at once but cut nothing: the open session carried on for more than four minutes, and on the phone's next attach Telnyx set the SIM back to `enabled` unasked. `disable` stopped traffic within seconds (the phone's hotspot dropped with it). `enable` took 45 s to show, and the phone did not re-attach by itself in two minutes: it needed Airplane Mode toggled. The code and the first demo script assumed `standby` blocks data; it does not, and `diagnose` still reports a silent device on a `standby` SIM as `SIM_NOT_ENABLED`.
- [x] How quickly `current_billing_period_consumed_data` reflects traffic, and at what resolution. — 2026-12-09: when the data session ends, not before. It stayed at 0.0113 MB through 5.09 MB of benchmark traffic on an open session, and read 75.378113 MB within a minute of the session being closed. Resolution is finer than a kilobyte. It counts 10^6-byte megabytes; the wireless detail records count 2^20-byte megabytes.
- [x] All of `./fieldlink sim all --slow` passes against the live URLs. — 2026-12-09 04:50 UTC: 15 scenarios, 94 checks, all passed (key rotation and device disable took effect within the 45 s allowed; watchdog as above). Run from a laptop on an ordinary internet connection, not over the SIM. Side effect seen: the watchdog scenario lowers the fleet-wide heartbeat setting for about a minute, and the real `esp32-01` (reporting every 15 s) was marked offline and back online three times during it. The scenario now prints a warning; do not run it during a demo.
- [x] NEW — the MQTT-over-WebSocket path on the deployed platform (2026-12-09, after shipping both functions at 07:41 to 07:42 UTC; from a laptop, not over the SIM). `./fieldlink sim mqtt`: 35 of 35 checks, three runs out of three. `./fieldlink sim all --slow` at 07:43 to 07:47 UTC: 16 scenarios, 129 checks, all passed. The front door receives the upgrade on an ordinary route with the client's headers intact, the actor accepts the socket, `mqtt` is echoed as the subprotocol, and close codes with their reasons reach the client.
- [x] NEW — an actor can read KV. The docs do not say so, so the code was written to work either way. Probe: a device disabled through the fleet API while holding an open MQTT connection was acknowledged at 5, 10, 16, 21 and 26 s and closed with 4005 "device disabled" at 32 s (the registry cache is 30 s); the backend stored nothing after that.
- [x] NEW — the CONNECT deadline, which borrows the actor's one alarm from the silent-device watchdog, works on the platform: a socket that authenticated and sent nothing was closed with 4000 after 10.0 s, and the device was still marked offline by the watchdog afterwards.
- [x] NEW — lines an actor writes with `console.log` do not appear in `telnyx-edge logs telemetry-ingest` (229 lines over 15 minutes held only the function's own `ingest` and `mqtt_upgrade` lines). They are in the actor type's own stream, `telnyx-edge actors logs Device`: one hour of it on 2026-12-09 held 179 runtime lines, among them `mqtt_open` with `"kv_binding":true` (17 of 17), per-publish ingest lines with `"config_src":"kv"` (42 of 42) and the watchdog's `device_event` lines. Without `--type runtime` the same command also lists each call to an instance (`esp32-01 ingest ok 52ms`).
- [x] NEW — `telnyx-edge logs` prints a 32-hex value as `[redacted]`, and Edge Compute sets a 32-hex `x-request-id` on every request. The ingest handler used that header as its `req_id`, so on the platform all 205 ingest lines read `"req_id":"[redacted]"` and could not be matched to the `req_id` a device was given, which is the first step of the triage the README describes. Nothing local showed it. Fixed: the handler always makes its own 12-hex id, which the log prints as it is (checked on the deployed function after a redeploy at 08:13 UTC).
- [x] NEW — `telnyx-edge ship` is not seamless for a device that reports every 5 s. During the ingest deploy the board got one 502 and then three 404s over 18 s (07:41:55 to 07:42:13 UTC) before the next 200. It kept the readings and sent all four in one request; nothing was lost and nothing repeated. A second deploy at 08:13 UTC did the same: four 404s over 7 s (08:13:35 to 08:13:42), then a 200 at 08:13:50.
- [x] NEW — the platform's actor codec is stricter than JSON: a method argument or return value whose object graph contains a *repeated* reference is refused with `method_failed / CodecError: "failed to encode response: cannot encode circular reference at .window[N]"`, naming the path. JSON and structuredClone tolerate shared subgraphs, so the local fakes did too, and this only showed on deploy: `Device.snapshot` returned `summary.latest` and `window[last]` as one object and every `GET /v1/devices/<id>` answered 500 while ingest kept working. Fixed by copying at the boundary (`edge/shared/src/device-state.ts`), and `FakeActorRuntime` now rejects the same shape (`assertCodecEncodable` in `edge/local/fakes.ts`), arguments included, so the suite catches the class.
- [x] NEW — TLS session resumption is mostly not honoured by the ingest endpoint. Checked on 2026-12-09 from a laptop on an ordinary internet connection (a property of the server side, not of the access network; repeated over the SIM the same day, where 0 of 200 `resume` requests resumed). The endpoint issues TLS 1.3 session tickets with a 600 s lifetime hint, yet with OpenSSL 3.6 (`s_client -sess_out`, then `-sess_in` on new connections) 1 of 8 attempts resumed over TLS 1.3 and 0 of 6 over TLS 1.2. The benchmark harness saw the same in a dry run: 1 of 15 `resume` requests resumed, and the bytes received per request were the same as a full handshake (about 6.9 kB, the certificate chain). A plausible reading is several TLS terminators that do not share ticket keys; that is a guess. Consequence: `resume` is not a way to save data on this platform today, and the choice is between a full handshake per report and a kept-alive connection. The benchmark keeps the `resume` cell so the cellular run records it.
- [x] NEW — the benchmark harness runs end to end against the deployed backend: a dry run of the full plan at 15 requests per cell (105 requests, all 200) on 2026-12-09, over an ordinary internet connection with `--allow-non-cellular`. The run is labelled NOT-CELLULAR, is not a result and is not in `bench/results/`.
- [x] NEW — ESP32, two hours over lab Wi-Fi against the deployed ingest (2026-12-09): 435 readings accepted in sequence with no duplicate and none lost. 4 of 439 TLS handshakes failed on the board with "The certificate is not correctly signed by the trusted CA" and succeeded on the retry one to three seconds later; all four fell inside one 11-minute window. The chain served was the same on every one of 30 checks made from a laptop afterwards. Cause not established: about 10 kB of system heap is free during a handshake on this board, and mbedTLS reports a failed signature check the same way whatever made it fail, so memory is one candidate and a different chain served briefly is another.
- [x] NEW — the cause of those handshake failures is memory, established on the board on 2026-12-09 (lab Wi-Fi, deployed ingest). The firmware now logs the system heap's low-water mark at a failed handshake: it read 20 bytes, and one failure surfaced as `MBEDTLS_ERR_RSA_PUBLIC_FAILED+MBEDTLS_ERR_MPI_ALLOC_FAILED` instead of the usual certificate message. A laptop made a verified handshake to the same host about every 5 s from 04:49 to 06:34 UTC and all 1,200 succeeded, while the board failed four times inside that window (05:02, 05:05, 05:31, 05:32), so the served chain was not the cause. Trusting the issuing intermediate instead of the root lowered a handshake's peak from 50-56 kB to 40-49 kB of system heap but did not stop the failures (2 of 226), because the firmware had given 30 kB of that heap to Python.
- [x] NEW — MicroPython on the ESP32 grows the Python heap by taking the largest free block of system heap, and it will do that in the middle of a TLS request. Giving Python only 12 kB at start was fine for single readings; the first 20-reading batch (2,113 bytes) then made it grow by 26.9 kB with a session open, leaving 4.3 kB of system heap (largest block 1.9 kB). The socket write stalled for 201 s and failed with `ETIMEDOUT`, and every retry did the same. Reproduced on purpose with the heap figures printed around the request. The extra area was handed back once the request ended, so the board looked healthy between attempts. `gc.mem_free()` on this port includes the block it could still grow into, which is why the usual check did not show the Python heap was nearly full. The setting is now 20 kB with batches sized to the Python heap actually free; the README's "Memory budget" has the measurements.
