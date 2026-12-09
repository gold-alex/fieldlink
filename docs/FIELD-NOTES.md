# Field notes

What actually happened getting a device onto the Telnyx network and reporting through it. This file is the record the challenge asks for: modem, radio technology, APN, provisioning steps, what failed.

> **TODO(author):** everything below is yours to fill in from the real run. The headings and prompts are a template. Write what happened, including the parts that did not work; delete any prompt that does not apply.

## Setup as run

| | |
|---|---|
| Date | TODO(author) |
| Router / modem | TODO(author): iPhone model, iOS version, modem firmware version (Settings → General → About) |
| SIM | TODO(author): Telnyx eSIM, ICCID last 4, `sim_card_id`, SIM card group and its data limit |
| Device | TODO(author): Mac model, macOS version |
| Sensor | AppleSmartBattery via `ioreg` (pack temperature, current, voltage, charge, charger contact) |
| Link between device and router | TODO(author): hotspot over USB or Wi-Fi |
| Phone settings | TODO(author): confirm Data Roaming on, Allow Cellular Data Switching off, Low Data Mode on, Wi-Fi off |
| APN | `data00.telnyx` |
| Carrier attached to | TODO(author): PLMN / carrier name, from `./fieldlink sim-sessions <device>` |
| Radio access technology | TODO(author): as the network recorded it (`./fieldlink sim-sessions <device>`), and the band from Field Test Mode |
| Signal | TODO(author): RSRP / RSRQ / SINR |

## Provisioning, step by step

TODO(author): what you did in the portal and on the phone, in order, with how long each step took. Buying the eSIM, the SIM card group and data limit, scanning the activation code, APN, data roaming, selecting the line, enabling the hotspot.

## Proof the telemetry went over cellular

TODO(author): for one specific run, show these together:

1. the agent's start line with `route=gateway 172.20.10.1` and `require_cellular=True`
2. the ingest log line for one `seq` from that run (it proves arrival, not the path: the platform does not expose the caller's address)
3. the SIM's data counter before and after, and `live_data_session: connected`, from `./fieldlink diagnose <device>`
4. the output of `./fieldlink sim-sessions <device>` covering the same minutes: a data session on the Telnyx APN, with the radio technology and network it used

Also state how other networks were ruled out (phone Wi-Fi off, Allow Cellular Data Switching off, laptop Wi-Fi off or joined only to the hotspot, Ethernet unplugged).

## What failed

TODO(author): each thing that did not work the first time. For each: the symptom, what you tried, what the cause was, how long it cost. The SIM's connectivity log (`./fieldlink sim-sessions <device>`, or the portal: SIM → Connectivity Logs) is worth quoting here: registrations with no data session point at roaming or the APN.

## The thing that broke

TODO(author): the debugging story for the demo. One real problem, told in order:

- what you observed
- what you first believed
- what it actually was, and how you found out (the log line, the metric, the command)
- what changed in the code or the docs as a result

## Friction log

TODO(author): notes for the Telnyx team, in the order you hit them. Docs that were unclear or wrong, CLI output that was hard to act on, defaults that surprised you, things that were pleasantly easy. Be specific: quote the page or the command.

## Platform behaviour to confirm

The backend was developed against in-memory stand-ins, then checked against the published docs, the `@telnyx/edge-runtime` source and the real CLI bundler. These are the places where the deployed platform could still differ from what the code assumes. Tick each off after checking it on the deployed backend, and note what you found.

- [x] `telnyx-edge ship` accepts both bundles. (The CLI's bundler already handles the imports from `edge/shared/`: `telnyx-edge dev --generate-only` in `edge/ingest` builds it.) — 2026-12-09: both functions shipped from their umbrella manifests; the platform bundles the module graph from `main` itself and deployed in 20–40 s.
- [x] Bindings resolve: `DEVICES` and `FLEET_KV` in `telemetry-ingest`; `FLEET_DEVICES`, `FLEET_KV` and `TELNYX` in `fleet-api`. If one is missing the function answers 503 `bindings_missing` and logs which. — 2026-12-09: DEVICES/FLEET_KV in ingest and FLEET_DEVICES/FLEET_KV in fleet-api all resolve (authenticated reads and writes worked; no `bindings_missing`). `TELNYX` in fleet-api checked: `./fieldlink diagnose esp32-01` on the deployed backend returned the real SIM's status, live data session and data usage against the group limit.
- [x] Secrets are visible to the functions as `process.env.DEVICE_MASTER_KEY_K1` and `process.env.FLEET_ADMIN_TOKEN`. — signatures verified with the K1 master key (accepted readings) and the admin token authorized fleet-api calls; a missing token gets the uniform 401.
- [x] `fleet-api`, which ships no actor class, reaches the same `Device` instances as `telemetry-ingest` (provision through one, read through the other: `./fieldlink sim normal`). — simulator provisions through fleet-api, sends readings to telemetry-ingest, and reads matching state back through fleet-api.
- [x] The actor alarm fires close to its deadline with no traffic (`./fieldlink sim watchdog`). Note how late it was. — 2026-12-09: `sim watchdog` passed on the deployed backend (offline with nothing calling in, event recorded, back online on the next reading). Timing from six `device_offline` events on `esp32-01` the same day: the alarm ran 34.96 s after the last reading for a 35 s deadline (three times) and 6.90 to 6.91 s after it for a 7 s deadline (three times), so within 0.1 s of the deadline in all six. The small negative offset compares the ingest function's receive time with the actor's clock at the alarm; which of the two accounts for it was not looked into.
- [x] `env.TELNYX.simCards.retrieve(id)` returns the fields `edge/shared/src/sim.ts` reads (`status.value`, `live_data_session`, `current_billing_period_consumed_data`, `data_limit`). — 2026-12-09, for the eSIM with no traffic yet: status `enabled` with its reason text, `live_data_session` `disconnected`, consumed 0 MB, type `esim`, and the SIM card group id. The 512 MB limit came from the group (`limit_source: group`), not from a per-SIM `data_limit`. `ipv4` and the network (PLMN) were null with no session; what they hold during a session is still to be seen.
- [ ] `env.TELNYX.simCards.listWirelessConnectivityLogs(id)` answers and `./fieldlink sim-sessions` shows rows. Note which `radio_access_technology` and `state` values appear. — 2026-12-09: the call answers through the binding; the list is empty because the SIM has not attached yet. Rows and their values still to be seen.
- [ ] SIM `standby` / `enable` through the binding work, and how long each takes to take effect. Note whether the phone re-attaches by itself after `enable` or needs Airplane Mode toggled.
- [ ] How quickly `current_billing_period_consumed_data` reflects traffic, and at what resolution.
- [x] All of `./fieldlink sim all --slow` passes against the live URLs. — 2026-12-09 04:50 UTC: 15 scenarios, 94 checks, all passed (key rotation and device disable took effect within the 45 s allowed; watchdog as above). Run from a laptop on an ordinary internet connection, not over the SIM. Side effect seen: the watchdog scenario lowers the fleet-wide heartbeat setting for about a minute, and the real `esp32-01` (reporting every 15 s) was marked offline and back online three times during it. The scenario now prints a warning; do not run it during a demo.
- [x] NEW — the platform's actor codec is stricter than JSON: a method argument or return value whose object graph contains a *repeated* reference is refused with `method_failed / CodecError: "failed to encode response: cannot encode circular reference at .window[N]"`, naming the path. JSON and structuredClone tolerate shared subgraphs, so the local fakes did too, and this only showed on deploy: `Device.snapshot` returned `summary.latest` and `window[last]` as one object and every `GET /v1/devices/<id>` answered 500 while ingest kept working. Fixed by copying at the boundary (`edge/shared/src/device-state.ts`), and `FakeActorRuntime` now rejects the same shape (`assertCodecEncodable` in `edge/local/fakes.ts`), arguments included, so the suite catches the class.
- [x] NEW — TLS session resumption is mostly not honoured by the ingest endpoint. Checked on 2026-12-09 from a laptop on an ordinary internet connection (a property of the server side, not of the access network, but not yet repeated over the SIM). The endpoint issues TLS 1.3 session tickets with a 600 s lifetime hint, yet with OpenSSL 3.6 (`s_client -sess_out`, then `-sess_in` on new connections) 1 of 8 attempts resumed over TLS 1.3 and 0 of 6 over TLS 1.2. The benchmark harness saw the same in a dry run: 1 of 15 `resume` requests resumed, and the bytes received per request were the same as a full handshake (about 6.9 kB, the certificate chain). A plausible reading is several TLS terminators that do not share ticket keys; that is a guess. Consequence: `resume` is not a way to save data on this platform today, and the choice is between a full handshake per report and a kept-alive connection. The benchmark keeps the `resume` cell so the cellular run records it.
- [x] NEW — the benchmark harness runs end to end against the deployed backend: a dry run of the full plan at 15 requests per cell (105 requests, all 200) on 2026-12-09, over an ordinary internet connection with `--allow-non-cellular`. The run is labelled NOT-CELLULAR, is not a result and is not in `bench/results/`.
- [x] NEW — ESP32, two hours over lab Wi-Fi against the deployed ingest (2026-12-09): 435 readings accepted in sequence with no duplicate and none lost. 4 of 439 TLS handshakes failed on the board with "The certificate is not correctly signed by the trusted CA" and succeeded on the retry one to three seconds later; all four fell inside one 11-minute window. The chain served was the same on every one of 30 checks made from a laptop afterwards. Cause not established: about 10 kB of system heap is free during a handshake on this board, and mbedTLS reports a failed signature check the same way whatever made it fail, so memory is one candidate and a different chain served briefly is another.
