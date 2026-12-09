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
- [ ] The actor alarm fires close to its deadline with no traffic (`./fieldlink sim watchdog`). Note how late it was.
- [ ] `env.TELNYX.simCards.retrieve(id)` returns the fields `edge/shared/src/sim.ts` reads (`status.value`, `live_data_session`, `current_billing_period_consumed_data`, `data_limit`).
- [ ] `env.TELNYX.simCards.listWirelessConnectivityLogs(id)` answers and `./fieldlink sim-sessions` shows rows. Note which `radio_access_technology` and `state` values appear.
- [ ] SIM `standby` / `enable` through the binding work, and how long each takes to take effect. Note whether the phone re-attaches by itself after `enable` or needs Airplane Mode toggled.
- [ ] How quickly `current_billing_period_consumed_data` reflects traffic, and at what resolution.
- [ ] All of `./fieldlink sim all --slow` passes against the live URLs. — the non-slow set (12 scenarios, 82 checks) passed on 2026-12-09; the ~90 s scenarios are still unchecked.
- [x] NEW — the platform's actor codec is stricter than JSON: a method argument or return value whose object graph contains a *repeated* reference is refused with `method_failed / CodecError: "failed to encode response: cannot encode circular reference at .window[N]"`, naming the path. JSON and structuredClone tolerate shared subgraphs, so the local fakes did too, and this only showed on deploy: `Device.snapshot` returned `summary.latest` and `window[last]` as one object and every `GET /v1/devices/<id>` answered 500 while ingest kept working. Fixed by copying at the boundary (`edge/shared/src/device-state.ts`), and `FakeActorRuntime` now rejects the same shape (`assertCodecEncodable` in `edge/local/fakes.ts`), arguments included, so the suite catches the class.
