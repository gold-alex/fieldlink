# What does one telemetry report cost over a Telnyx SIM?

> **Status: methodology and harness are final; the cellular results are not in yet.**
> Every number that belongs to a result is marked `TODO(author)` below. Nothing in this file is estimated, borrowed from a vendor page or measured on Wi-Fi and presented as cellular. The harness has been exercised on loopback and, on 2026-12-09, against the deployed backend over an ordinary internet connection (all three subcommands, labelled `NOT-CELLULAR`), to check that it records and summarises correctly; those numbers are not results and are not kept.

## The question

A device sends one small JSON reading every N seconds over HTTPS. On a metered SIM, what does that cost per month, and which decisions move the number?

The reading itself is about 200 bytes of JSON. The request around it is not: a TLS handshake carries certificates and key exchange, and every request carries HTTP headers and record framing. So the hypothesis under test is:

> For small periodic reports, bytes on the wire are dominated by connection setup, not payload. How a device uses connections therefore matters more than how it encodes readings, and batching readings is the second-biggest lever.

That is a claim about the transport, so it is tested by varying the transport and holding the payload constant.

## What is varied

| Factor | Levels | Why |
|---|---|---|
| Connection strategy | `fresh`: new TCP + full TLS handshake per request. `resume`: new TCP per request, TLS session resumption. `keepalive`: one connection reused | The three things a device can realistically do |
| Readings per request | 1, 10, 50 | Batching amortises everything that is per-request |

Held constant: the endpoint, TLS 1.3, HTTP/1.1, the payload schema, the device, the SIM, the location.

A second, separate experiment (`bench probe`) asks how long an idle keep-alive connection survives on this network, because `keepalive` only helps if the connection is still there at the next report. A mobile network's NAT and the server both drop idle connections, and the survivable idle time bounds the reporting interval at which keep-alive is achievable at all.

## What is measured, and how

Two independent measurements, because either alone can mislead.

**Device side.** The agent's HTTPS client ([`transport.py`](device/fieldlink/transport.py)) drives TLS through in-memory buffers, so every byte handed to or read from the TCP socket passes through one counter. Per request it records bytes up, bytes down, and time spent in DNS, TCP connect, TLS handshake, waiting for the first response byte, and in total. A unit test checks the counter against a server that counts its own bytes over plain HTTP, where both ends can see the same thing, and they agree exactly; a second test checks over real TLS 1.3 that the three strategies differ in the direction this benchmark assumes.

What that counter includes: TLS records in both directions (handshake, request, response, close). What it cannot include, because user space never sees it: TCP/IP headers, ACKs, retransmissions and DNS lookups.

**SIM side.** The mobile network bills IP packets, so it sees everything the device-side counter misses. The harness reads the SIM's `current_billing_period_consumed_data` from the Telnyx Wireless API (through `fleet-api`, uncached) before and after each cell and at the end, and keeps reading it for ten minutes after traffic stops, because the counter is updated with a delay. Every reading is stored with the time it was taken.

The ratio between the two is itself a result: it is the factor by which "bytes my code thinks it sent" understates the bill.

**Latency** is the wall-clock time of each request including any connection setup it needed, measured with a monotonic clock on the device. Percentiles are nearest-rank, so every reported percentile is a value that was actually observed. A p99 is reported only for cells with at least 100 successful requests; below that it is the maximum under another name, and the report prints `n/a (n < 100)` instead.

## Reproducing it

Everything needed is in this repository. With the backend deployed and `.env` filled in (see the README):

```bash
# 0. Laptop tethered to the phone, every other network off. The harness refuses to start otherwise,
#    resolves IPv4 only, and checks every connection it opens: one that is not leaving through the
#    phone is closed unsent, recorded as a failure, and counted in meta.json (path_violations).
#    It registers its own device (bench-01) through fleet-api; it will not send as your real
#    device unless you pass --as-real-device.
#    Phone: Telnyx line selected for data, Allow Cellular Data Switching off, Low Data Mode on, Wi-Fi off.
./fieldlink doctor --require-cellular

# 1. Control: send nothing for ten minutes and see what the SIM bills anyway.
./fieldlink bench idle --sim <sim_card_id> --duration 600 \
    --note carrier=<...> --note rat=<...> --note rsrp_dbm=<...> --note location=<...>

# 2. The main run: 7 cells, 760 requests, about 15 minutes plus a 10 minute settle.
./fieldlink bench run --sim <sim_card_id> --plan bench/plan.json \
    --note carrier=<...> --note rat=<...> --note rsrp_dbm=<...> --note location=<...>

# 3. Idle keep-alive survival: gaps of 15 s to 10 min, three trials each, about 55 minutes.
./fieldlink bench probe --sim <sim_card_id>

# 4. Summarise. Dollar figures are produced only if you supply your own rate and say where it came from.
./fieldlink bench report bench/results/<run-id> \
    --usd-per-mb <rate> --rate-source "<where the rate came from, and the date>"
```

The plan is [`bench/plan.json`](bench/plan.json):

| Cell | Strategy | Readings per request | Requests |
|---|---|---:|---:|
| `fresh-b1` | fresh | 1 | 200 |
| `resume-b1` | resume | 1 | 200 |
| `keepalive-b1` | keepalive | 1 | 200 |
| `fresh-b10` | fresh | 10 | 50 |
| `keepalive-b10` | keepalive | 10 | 50 |
| `fresh-b50` | fresh | 50 | 30 |
| `keepalive-b50` | keepalive | 50 | 30 |

Requests start one second apart. Benchmark traffic is sent as its own device (`bench-01`) in a fresh sequence epoch, so it is accepted like normal telemetry and never collides with a real device's `seq` numbers. Payload values come from the machine's real sensor.

The environment is recorded twice. The harness asks Telnyx for the SIM's connectivity log at the start and end of each run and stores the radio access technology, serving network (MCC-MNC) and APN in `meta.json` as `network_seen_start` / `network_seen_end`; that is the network's own record and needs no typing. What only the phone can show is recorded by the operator with `--note`: signal strength and band, from Field Test Mode on an iPhone (dial `*3001#12345#*`). The report labels the two sources separately.

### Raw data

Each run writes a folder under [`bench/results/`](bench/results/), committed as produced:

| File | Contents |
|---|---|
| `meta.json` | Start and end time, host OS, Python and OpenSSL versions, the plan, the default route at start and end, the SIM's connectivity log at start and end, operator notes |
| `requests.jsonl` | One line per request: cell, timestamp, status, bytes up and down, body size, DNS / connect / TLS / first-byte / total times, whether a connection was opened or a TLS session resumed. Never filtered or aggregated |
| `sim.jsonl` | Every reading of the SIM's data counter, labelled and timestamped |
| `summary.json`, `summary.md` | Written by `bench report`. Derived; regenerate them from the files above at any time |

Failed requests stay in `requests.jsonl` with the stage they failed at, and are counted in the report rather than dropped.

## Results

> **TODO(author):** run steps 1 to 4 above on the cellular link, commit the run folders, and paste each `summary.md` here. Then fill in the conditions table. Do not edit numbers by hand: they come from `bench report`.

### Conditions

| | |
|---|---|
| Date and local time | TODO(author) |
| Location (indoor / outdoor, city) | TODO(author) |
| Carrier the SIM attached to (PLMN) | TODO(author): from `network_seen_*` in `meta.json` |
| Radio access technology | TODO(author): from `network_seen_*` in `meta.json`; band from Field Test Mode |
| Signal (RSRP / RSRQ / SINR from Field Test Mode) | TODO(author) |
| Router and its firmware | TODO(author): iPhone model, iOS version, modem firmware version, hotspot over USB or Wi-Fi |
| Device | TODO(author): Mac model, macOS version, Python and OpenSSL versions (in `meta.json`) |
| Ingest endpoint | TODO(author) |

### Idle control

TODO(author): `summary.md` of the `idle` run. How much did the SIM bill in ten minutes with no telemetry?

### Bytes and latency per strategy

TODO(author): `summary.md` of the `run` run.

### Idle keep-alive survival

TODO(author): `summary.md` of the `probe` run.

### Device side against SIM side

TODO(author): the SIM delta, the device-side total, the ratio, and how much of the SIM delta the idle control says was not telemetry.

### The ESP32 against the SIM counter

TODO(author): with the board as the only client of the hotspot, reporting one reading every 10 s for 30 minutes (180 reports): the SIM counter before and after (`./fieldlink state esp32-01 --json`, field `sim.consumed_mb`, read again 10 minutes after stopping), the number of readings the backend accepted in that window, and the quotient in bytes per report. Subtract nothing; put the idle-control rate next to it. This is the only number here measured on the demo device, and it has the SIM counter's resolution, not the harness's.

### Cost per device per month

TODO(author): the projection table from `bench report`, with the rate you used and where it came from.

## What the results mean

> **TODO(author):** write this after the run. Answer, with the measured numbers: Was the hypothesis right? What interval and connection strategy would you ship for this use case? What did the SIM bill that the device-side counter never saw? What surprised you?

## Threats to validity, and limits

These hold whatever the numbers turn out to be.

1. **The phone shares the SIM.** An iPhone used as a router sends its own traffic over the same SIM: push notifications, iCloud, system services. The SIM-side counter cannot tell that apart from telemetry. Mitigations: the idle control run measures the background rate. The harness does not subtract it: the ratio it prints is labelled an upper bound, and the adjusted figure in Results is worked by hand from the idle rate, with its uncertainty stated; before running, the phone has Low Data Mode on for the Telnyx line, Background App Refresh off, and Allow Cellular Data Switching off (with it on, the phone can move data to its other line and the SIM counter would under-report). A dedicated modem would remove this problem; a phone cannot.
2. **The laptop is chatty too.** macOS talks to the network on its own. The hotspot is joined with Low Data Mode on, other apps are closed, and the idle control captures what remains. Device-side per-request numbers are unaffected, because they are counted on the benchmark's own sockets.
3. **The SIM counter is coarse and delayed.** Its resolution and update latency are properties of the platform that this benchmark discovers rather than assumes; `sim.jsonl` shows both. If a single cell does not move the counter measurably, only the whole-run ratio is reported and per-cell SIM deltas are omitted. The authoritative per-session record is a Wireless Detail Record report, which the harness does not automate.
4. **One place, one time, one carrier, one device.** Latency percentiles describe this radio link during this run. They are not a statement about Telnyx's network in general, and repeating the run elsewhere would give different tails. The byte counts should transfer; the latencies will not.
5. **Bytes transfer better than latency.** TLS byte counts depend on the server's certificate chain and the cipher suite, both fixed for a given endpoint. They change if the endpoint's certificate changes.
6. **DNS is not counted on the device side.** Lookups happen in the system resolver. They appear in the SIM-side number.
7. **`resume` depends on the server.** Session resumption only happens if the endpoint issues tickets and honours them. `requests.jsonl` records for every request whether the session was actually resumed, and the report counts them, so a `resume` cell that silently fell back to full handshakes is visible.
8. **The cost projection is linear.** It multiplies mean bytes per report by reports per month. It ignores retries, backlog flushes after outages, and any minimum-billing increment per data session, which would add to the bill of a device that reconnects for every report.
9. **HTTPS only.** MQTT and CoAP are not compared. For the keep-alive case MQTT would look similar; for the reconnect-per-report case CoAP over DTLS would look very different. That is the experiment I would run next.
10. **The harness uses the link it is measuring.** Reading the SIM counter means calling fleet-api, over the same hotspot, on connections the device-side byte counter does not see. `meta.json` records how many such calls a run made (`harness_api_calls`), the report says so next to the ratio, and the ratio is therefore an upper bound on protocol overhead rather than a measurement of it.
11. **Megabytes.** Device-side totals are in 10^6-byte megabytes. The SIM counter is taken at face value; if the platform's megabyte is 2^20 bytes, the SIM/device ratio shown is 4.9 % low. TODO(author): confirm which from a Wireless Detail Record and say so here.
12. **Failed requests are left out of the byte means.** Each table gives `n ok / sent`. A cell with many failures understates what that strategy costs, because a failed handshake still went over the air.
13. **The instrument is not the demo device.** The harness runs in the laptop agent (CPython, OpenSSL, TLS 1.3), because that is where every byte can be counted and the connection strategy varied. The ESP32 firmware speaks the same HTTP and JSON through mbedTLS, negotiates TLS 1.2 with this endpoint, and opens a new connection for every report (an open TLS session holds about 33 kB of the board's system heap and leaves about 23 kB free, so the firmware does not hold one between reports). Its handshake is not byte-for-byte the laptop's, and the board cannot count TLS records. So the per-strategy numbers describe the protocol on this endpoint as measured from the laptop; what the board itself costs is measured separately, from the SIM counter alone (see "The ESP32 against the SIM counter").
14. **Loopback proves the harness, nothing more.** CI runs the harness against a local server on every push so that the tool stays honest. Those runs are labelled `NOT-CELLULAR` in their own metadata and are discarded.
