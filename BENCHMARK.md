# What does one telemetry report cost over a Telnyx SIM?

> **Status: the cellular work was done on 2026-12-09: an idle control and a 760-request main run, a short keep-alive probe, and a second idle control and main run with the data session closed around each.** The probe was one trial at five gaps instead of the planned 55 minutes, the idle control was 5 minutes, and the SIM's data counter stayed flat while the data session was open, then posted 75.4 MB for the whole session when it was closed, most of it the phone's own traffic. The idle control and the main run were then repeated with the session closed around each, which gives a SIM/device ratio: at most 2.45, about 1.4 after subtracting the idle control's rate, with the uncertainty stated where it is reported (that the traffic was on the SIM is shown by its session address; see Conditions). Nothing in this file is estimated, borrowed from a vendor page or measured on Wi-Fi and presented as cellular. The harness has been exercised on loopback and, on 2026-12-09, against the deployed backend over an ordinary internet connection (all three subcommands, labelled `NOT-CELLULAR`), to check that it records and summarises correctly; those numbers are not results and are not kept.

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

The first session on 2026-12-09, from `bench report` over its two run folders in [`bench/results/`](bench/results/); the rerun later the same day has its own section below. The tables and the lists under them are the report's output, unedited; the paragraphs between them, and the whole of "Rerun with the data session closed around each run", are written by hand from the files they name. Three things differ from the method above, all for lack of time before the deadline, and all are stated where they matter: the idle control ran for 5 minutes, not 10; the keep-alive probe was cut to one trial at five gaps (9 minutes, not 55); and the SIM's data counter did not move while it was being watched, so the per-run byte counts are the device's and are not checked against the SIM's own; the SIM-side total that appeared once the session was closed is under "Device side against SIM side". That the traffic was on the SIM is established another way, below.

### Conditions

| | |
|---|---|
| Date and local time | 2026-12-09, 12:09 to 12:40 MST (19:09 to 19:40 UTC) |
| Location (indoor / outdoor, city) | indoor, Denver, CO |
| Carrier the SIM attached to (PLMN) | 310-260, as Telnyx recorded it for this SIM (`network_seen_*` in `meta.json`). Earlier the same morning the SIM also registered on 311-480 |
| Radio access technology | EUTRA (LTE) in Telnyx's record of the data session, created 17:57 UTC and not replaced before the run ended. Band not recorded |
| Signal (RSRP / RSRQ / SINR from Field Test Mode) | RSRP -119 dBm, RSRQ -12 dB, SNR 5.4 dB on the Telnyx line (LTE serving cell, iPhone Field Test Mode), read once at about 21:39 UTC in the same indoor spot, after the benchmark runs and during the board's run. That is a weak signal. Not recorded during the runs themselves |
| Router and its firmware | iPhone sharing the Telnyx eSIM through Personal Hotspot **over Wi-Fi** (over USB the phone never handed the Mac an address). iPhone 15, iOS 27.2.1 (modem firmware not recorded) |
| Device | MacBook Pro (Mac14,9), macOS 26.6.2, Python 3.14.7, OpenSSL 3.6.3 |
| Ingest endpoint | `https://telemetry-ingest-38c48e0d-a.telnyxcompute.com`. Its name resolves by location: `153.116.17.2` through the hotspot, `66.93.176.101` from the home connection a minute earlier |
| Other traffic on the link | The Mac ran a packet filter for the session that let only DNS, DHCP, ICMP and the backend's addresses out; without it, earlier the same morning and with the phone as the only route, the Mac's own background traffic was 2.6 MB of upload in 10 s. With it: about 700 bytes in both directions in the 10 s before the first run started |

**How it is known that this went over the Telnyx SIM.** Every connection the harness opened left through the phone (`172.20.10.1`); `path_violations` is 0 in both runs and the route did not change. Nine minutes after the run, from the same Mac on the same hotspot, three what-is-my-address lookups over DNS (OpenDNS, Google, Akamai) were made ([`bench/results/20261209T194915Z-egress-check.txt`](bench/results/20261209T194915Z-egress-check.txt)). Two answered `100.123.240.113`, which is the address Telnyx's connectivity log shows for one of this SIM's data sessions on the `dc2-telnyx-internet-01` APN (created 17:57:11 UTC; none of the day's sessions has a closing record). It is a carrier-private address, so those answers came from before any address translation. The third answered `64.16.243.224`, in `64.16.224.0/19`, registered to TELNYX LLC, and an ICMP trace to the backend passes through the same range. So the traffic carried this SIM's own session address and left through Telnyx's network. What the SIM's data counter says is a separate matter: `current_billing_period_consumed_data` read 0.0113 MB before, during and after, through 5.09 MB of benchmark traffic. See "Device side against SIM side".

### Idle control

Five minutes, not the ten the method asks for.

SIM-side ground truth (Telnyx Wireless API, `current_billing_period_consumed_data`):

- first reading 0.0113 MB at 2026-12-09T19:09:57.030Z
- last reading 0.0113 MB at 2026-12-09T19:15:05.460Z
- delta **0.0 MB** over 12 readings (1 distinct values)
- the counter did not move while it was being watched, so no SIM / device ratio can be computed from this run (the counter lags; watch longer with --settle, or send more data)

So the question this control exists to answer (what does the SIM bill with no telemetry?) has no answer from this run: the counter did not move for anything.

### Bytes and latency per strategy

### Run `20261209T191507Z-run` (run)

- Path: **cellular-router**
- Started 2026-12-09T19:15:12.302Z, finished 2026-12-09T19:40:15.206Z
- Network, as recorded by Telnyx for this SIM: EUTRA, PLMN 310-260, APN fr5-telnyx-ota-01.mnc210.mcc311.gprs; EUTRA, PLMN 310-260, APN dc2-telnyx-internet-01.mnc210.mcc311.gprs; EUTRA, PLMN 311-480, APN fr5-telnyx-ota-01.mnc210.mcc311.gprs
- carrier (operator note): 310-260
- rat (operator note): LTE
- location (operator note): indoor
- link (operator note): hotspot-wifi
- mac_firewall (operator note): only DNS, DHCP, ICMP and the backend's addresses allowed out

Bytes on the wire per request (device side; TLS records, both directions):

| cell | n ok / sent | up p50 | down p50 | total mean | per reading | JSON body | body share |
|---|---:|---:|---:|---:|---:|---:|---:|
| fresh-b1 | 200 / 200 | 2,152 | 6,909 | 9,063.2 | 9,063.2 | 203.1 | 2.2% |
| resume-b1 | 200 / 200 | 2,248 | 6,909 | 9,158.3 | 9,158.3 | 204.0 | 2.2% |
| keepalive-b1 | 200 / 200 | 489 | 358 | 889.4 | 889.4 | 204.0 | 22.9% |
| fresh-b10 | 50 / 50 | 3,216 | 6,910 | 10,125.4 | 1,012.5 | 1,264.2 | 12.5% |
| keepalive-b10 | 50 / 50 | 1,562 | 359 | 2,086.2 | 208.6 | 1,276.0 | 61.2% |
| fresh-b50 | 30 / 30 | 7,986 | 6,910 | 14,898.9 | 298.0 | 6,036.0 | 40.5% |
| keepalive-b50 | 30 / 30 | 6,322 | 359 | 6,955.1 | 139.1 | 6,036.0 | 86.8% |

Request latency, ms (connection setup included when one was opened):

| cell | n | min | p50 | p95 | p99 | max | TLS handshake p50 |
|---|---:|---:|---:|---:|---:|---:|---:|
| fresh-b1 | 200 | 506.4 | 848.6 | 1,988.6 | 3,038.2 | 3,119.9 | 279.3 |
| resume-b1 | 200 | 472.9 | 818.6 | 2,008.2 | 2,912.3 | 5,037.7 | 246.9 |
| keepalive-b1 | 200 | 225.1 | 335.2 | 1,217.3 | 1,828.6 | 2,488.0 | 240.7 |
| fresh-b10 | 50 | 492.2 | 755.3 | 1,834.9 | n/a (n < 100) | 2,427.5 | 226.7 |
| keepalive-b10 | 50 | 234.3 | 352.6 | 1,371.3 | n/a (n < 100) | 1,449.7 | 180.4 |
| fresh-b50 | 30 | 489.8 | 799.4 | 1,602.6 | n/a (n < 100) | 1,949.5 | 166.8 |
| keepalive-b50 | 30 | 262.3 | 350.6 | 2,124.5 | n/a (n < 100) | 2,437.7 | 152.1 |

Session resumption was offered on all 200 `resume-b1` requests and accepted on none (`session_reused` is false on every line of `requests.jsonl`), which is why that row costs the same as `fresh-b1`.

### Idle keep-alive survival

A shortened probe, 20:25 to 20:33 UTC over the same hotspot ([`bench/results/20261209T202510Z-probe/`](bench/results/20261209T202510Z-probe/)): one trial per gap, not three, and five gaps, not the planned range up to ten minutes. Before it started, the same what-is-my-address lookups as under Conditions returned `100.123.240.113` and `64.16.243.224` again; `path_violations` 0.

| idle gap | request after the gap |
|---|---|
| 30 s | same connection |
| 60 s | same connection |
| 90 s | connection gone, a new one was opened |
| 120 s | connection gone, a new one was opened |
| 180 s | connection gone, a new one was opened |

So on this network and endpoint an idle keep-alive connection lasts somewhere between 60 and 90 seconds. It is one trial per gap, which is enough to place the boundary and not enough to say how reliable 60 s is. The same boundary (alive at 60 s, gone at 120 s) was seen earlier from an ordinary connection (recorded in the field notes; no raw file was kept), which points at the endpoint's idle timeout and not at the mobile network. The consequence for the cost table: the keep-alive rows apply to the 10 s and 60 s intervals, with 60 s close to the edge, and not to 300 s or longer, where every report pays for a new handshake unless the device sends something in between to hold the connection.

### Device side against SIM side

SIM-side ground truth (Telnyx Wireless API, `current_billing_period_consumed_data`):

- first reading 0.0113 MB at 2026-12-09T19:15:12.302Z
- last reading 0.0113 MB at 2026-12-09T19:40:15.198Z
- delta **0.0 MB** over 35 readings (1 distinct values)
- device side counted **5.0885 MB** over the same period
- the counter did not move while it was being watched, so no SIM / device ratio can be computed from this run (the counter lags; watch longer with --settle, or send more data)

The counter was read 35 times in the 25 minutes from the start of the run to the end of its 10-minute settle, and 12 times during the idle control, and returned the same value every time. The traffic was on this SIM (see Conditions). In the raw files the counter is flat from 19:09:57 to 19:57:53 UTC, through all 5.09 MB, and then rises by 573 bytes. The readings are in `sim.jsonl` in each run folder.

A second SIM-side source says why. Telnyx's wireless detail records for the SIM, requested at 20:22 UTC for 17:00 to 20:20 ([`bench/results/20261209T202208Z-wireless-detail-records.csv`](bench/results/20261209T202208Z-wireless-detail-records.csv), subscriber identifiers removed), hold nine records, each under 4 kB, seven of them flagged OTA, summing to 0.0113 in the records' unit. Converted (see below), that is 0.01185 MB against the counter's 0.011873: the same to within the records' four-decimal rounding. So the counter is not late against the records; it is their sum. What is missing is any record for the internet-APN data session that carried the benchmark. Every one of the nine records has the closure cause `NormalRelease`, and that data session had no closing entry in the connectivity log when the report was pulled. The reading that fits is that usage is written when a session closes, so a long-lived session shows nothing until then. That is an inference from one day's records, not something the documentation states where I looked.

**After the session was closed.** To test that reading, the phone was put in Airplane Mode for 15 seconds at about 20:35:35 UTC, which ended the data session. The counter, 0.011873 MB at 20:36:08, read **75.378113 MB** at 20:36:36 ([`bench/results/20261209T203541Z-counter-after-session-close.tsv`](bench/results/20261209T203541Z-counter-after-session-close.tsv)). The detail records pulled a minute later ([`bench/results/20261209T203646Z-wireless-detail-records.csv`](bench/results/20261209T203646Z-wireless-detail-records.csv)) have one new record for that session: 54.074 MB down, 17.8 MB up, cost 5.606199 USD. So on this SIM usage is posted when a data session ends, within about a minute, and not while it is open.

What that number is, and is not:

- It is one record for a whole data session and everything that used it. The record does not give the session's start; the connectivity log shows the internet-APN session open since 17:57 UTC. The traffic this harness counted in that time is 5.0885 MB for the main run and 0.075 MB for the probe. The board's 20-minute run, the harness's own calls to fleet-api and the two address checks add to that and were not counted byte for byte. The rest, by far the larger part of 75 MB, was sent by nothing measured here. With the Mac behind its packet filter, what is left is the phone's own traffic while the Telnyx line was its data line (from about 18:43 UTC); that attribution is by elimination, not by measurement. This is threat 1 below with a number on it.
- It therefore gives no SIM/device ratio for the first run. One session record cannot be split by time. To get a ratio, the session has to be closed immediately before and after each run so that each run gets its own record; that is the change to the method this session points to, and it is what the rerun in the next section does.
- It settles the unit question (threat 11). The counter (75.378113) divided by the records' total (71.8858) is 1.0486, which is 2^20 / 10^6: the detail records are in 2^20-byte megabytes and the counter is in 10^6-byte megabytes, the same unit as the device-side totals here.
- It gives a billed rate: 5.606199 USD for 71.874 MB in the records' unit, 0.078 USD per 2^20 bytes, roaming on 310-260.

### Rerun with the data session closed around each run

Having found that usage posts when a session ends, the idle control and the main run were repeated the same afternoon with the phone put through Airplane Mode before and after each, so that Telnyx wrote one usage record per run. Same plan, same harness, same hotspot; the packet filter from the first session was still loaded, though these runs' metadata do not record it; `path_violations` 0 in both; the source-address check returned a Telnyx session address and `64.16.243.224` before each. The phone's Telnyx line was set to Low Data Mode by hand, which the laptop cannot verify. Run folders: [`20261209T205715Z-idle`](bench/results/20261209T205715Z-idle/), [`20261209T210809Z-run`](bench/results/20261209T210809Z-run/); records: [`20261209T212545Z-wireless-detail-records.csv`](bench/results/20261209T212545Z-wireless-detail-records.csv).

**Device side, second sample.** 760 of 760 requests succeeded, none retried, 0 of 200 sessions resumed. Bytes per reading reproduce the first run to within 3% in every cell. Latency does not reproduce as closely: the median was 17% lower for `fresh-b1` and 21% lower for `resume-b1` than in the first run, which is the mobile network on a different half hour.

| cell | bytes per reading, first run | second run | latency p50 / p95, first run | second run |
|---|---:|---:|---:|---:|
| fresh-b1 | 9,063.2 | 9,039.1 | 848.6 / 1,988.6 ms | 703.9 / 1,701.9 ms |
| resume-b1 | 9,158.3 | 9,132.4 | | 645.1 / 1,791.7 ms |
| keepalive-b1 | 889.4 | 864.1 | 335.2 / 1,217.3 ms | 293.5 / 1,139.2 ms |
| fresh-b10 | 1,012.5 | 1,009.4 | | 681.2 / 1,704.8 ms |
| keepalive-b10 | 208.6 | 205.0 | | 349.3 / 1,635.6 ms |
| fresh-b50 | 298.0 | 296.5 | | 809.8 / 2,645.6 ms |
| keepalive-b50 | 139.1 | 137.6 | | 393.6 / 2,952.2 ms |

(First-run latencies for the cells left blank are in the latency table above.) The harness counted 5.0654 MB on its own sockets.

**SIM side.** One usage record per run (the connectivity log shows two internet-APN sessions per attach, two seconds apart; the records hold one non-OTA entry per closure), converted here to 10^6-byte megabytes. Records are in 2^20-byte megabytes; the counter's own deltas agree to within the 573-byte OTA records posted alongside. Open times are when the log shows the session, close times are the record's.

| session | open | SIM billed | harness counted | cost |
|---|---|---:|---:|---:|
| idle control (no telemetry) | 20:56:22 to 21:04:50 UTC, 508 s | 2.360 MB | 0 | 0.175548 USD |
| main run | 21:05:37 to 21:24:41 UTC, 1,144 s | 12.393 MB | 5.0654 MB | 0.921889 USD |

**The ratio, and how far it can be trusted.**

- Upper bound: 12.393 / 5.0654 = **2.45**. Everything the SIM carried in that session against what the harness counted.
- Adjusted at the idle session's rate (2.360 MB in 508 s, 0.279 MB a minute, 5.314 MB over 1,144 s): (12.393 − 5.314) / 5.0654 = **1.40**. The idle session is the same setup with no telemetry, so what it holds is everything that is not telemetry: the phone's own traffic, what the laptop's filter lets out, the harness's 15 calls to fleet-api and its checks. The files cannot split those.
- If the background is instead a fixed amount per session (the burst when a phone comes back from Airplane Mode) and not a rate: (12.393 − 2.360) / 5.0654 = 1.98.

- A lower background is also on record. The session before the idle control (20:35:56 to 20:55:46 UTC, 1,190 s, no harness and no laptop joined) was billed 0.452 MB, 0.023 MB a minute, a twelfth of the idle control's rate. It is not a like-for-like control (nothing was joined to the hotspot, Low Data Mode was not yet set, and the phone's data may have been on its other line for part of it; none of that is recorded), but at that rate the ratio would be 2.36.

So the SIM billed between about 1.4 and 2.45 times the bytes the harness counted. The like-for-like control gives the low end; the spread is that one idle sample of eight and a half minutes cannot say whether the background scales with time, and a second, different sample says it can be far lower. What belongs to the protocol and not the phone, and is missing from the device-side count by construction, is everything below TLS: TCP and IP headers, connection setup and teardown and acknowledgements for 483 new connections, DNS, plus the harness's own 20 calls to fleet-api and its checks before the run. A ratio near the low end is what those would explain; this measurement cannot place it more precisely than that.

What it means for the cost table: the megabytes per month below are device-side and should be multiplied by at least 1.4 to estimate what a SIM is billed for this traffic through a phone. A dedicated modem would remove the phone's share and is the way to pin the number down.

### The ESP32 against the SIM counter

The board ran as a client of the hotspot for 20 minutes with the Telnyx eSIM carrying the data (19:43:34 to 20:03:34 UTC): 121 requests, one new TLS connection each, none failed, 122 readings accepted. Its log and the counter readings taken once a minute are in [`bench/results/20261209T194334Z-esp32-on-sim/`](bench/results/20261209T194334Z-esp32-on-sim/).

The quotient this section was meant to report cannot be computed. The SIM's counter read 0.0113 MB at the start and 0.011873 MB at the end, a rise of about 570 bytes, while the firmware counted 53,328 bytes of HTTP requests sent and 4,598 bytes of response bodies received in that window, above TLS and before any handshake. The counter does not post usage while the data session is open (see "Device side against SIM side"), and the session stayed open through this run, so there is no bytes-per-report figure for the demo device. The board was not quite alone on the link either: the Mac joined for one minute at 19:49 for the address check described under Conditions, sending DNS queries and one ICMP trace.

What the run does give is latency on the device the demo uses: 2.9 s at the median for a report, 4.5 s at the 95th percentile, 14.4 s at worst, each including a full TLS 1.2 handshake on the microcontroller.

**A second attempt, with the session closed around it** ([`bench/results/20261209T213456Z-esp32-session-closed/`](bench/results/20261209T213456Z-esp32-session-closed/)). The board was the hotspot's only client for one data session, 21:34:56 to 21:42:05 UTC (429 s), with the phone in Low Data Mode: 40 requests, none failed, 41 readings accepted, median round trip 3.0 s. Telnyx billed that session 2.698 MB (0.200688 USD).

That is an upper bound of 67.4 kB per report, and it is not a useful one: the laptop's figure for the same kind of request is about 9 kB, so most of the session was not the board. Subtracting at the idle control's rate leaves 17.6 kB per report, but that control had the laptop joined and is not like-for-like; subtracting at the lowest background on record leaves 63.4 kB. The honest reading is that with a phone as the router, its own traffic is larger than the telemetry of a device reporting every 10 s, even in Low Data Mode, and the board's cost per report cannot be separated from it. A modem or router that carries nothing else is what this measurement needs.

### Cost per device per month

Projected monthly data per device, one reading per report. SIM/device ratio applied: 1 (none measured; device-side bytes only). Rate: no rate supplied, so no dollar figures.

A keep-alive row is only achievable at intervals shorter than the idle time a connection survives on this network (see the probe run); beyond that, every report pays for a new handshake and the fresh or resume row applies.

| cell | interval, s | reports / month | MB / month | USD / month |
|---|---:|---:|---:|---:|
| fresh-b1 | 10 | 259,200 | 2,349.2 | n/a |
| fresh-b1 | 60 | 43,200 | 391.5 | n/a |
| fresh-b1 | 300 | 8,640 | 78.31 | n/a |
| fresh-b1 | 900 | 2,880 | 26.1 | n/a |
| fresh-b1 | 3,600 | 720 | 6.53 | n/a |
| resume-b1 | 10 | 259,200 | 2,373.8 | n/a |
| resume-b1 | 60 | 43,200 | 395.6 | n/a |
| resume-b1 | 300 | 8,640 | 79.13 | n/a |
| resume-b1 | 900 | 2,880 | 26.38 | n/a |
| resume-b1 | 3,600 | 720 | 6.59 | n/a |
| keepalive-b1 | 10 | 259,200 | 230.5 | n/a |
| keepalive-b1 | 60 | 43,200 | 38.42 | n/a |
| keepalive-b1 | 300 | 8,640 | 7.68 | n/a |
| keepalive-b1 | 900 | 2,880 | 2.56 | n/a |
| keepalive-b1 | 3,600 | 720 | 0.64 | n/a |

No rate was supplied to the report, so the table has no dollar figures: megabytes per month are what was measured, and they are device-side bytes with no SIM-side correction applied (the rerun puts that correction between about 1.4 and 2.45 through a phone). At the rate this session was billed (0.078 USD per 2^20 bytes, see "Device side against SIM side"), one device on a fresh connection per report would cost about 174.75 USD a month at 10 s, 29.12 at 60 s and 5.83 at 300 s; on a kept-alive connection, 17.15 at 10 s and 2.86 at 60 s. Those are this SIM's roaming rate on one day applied to device-side bytes, not a quote.

## What the results mean

The hypothesis held. A report with one reading is 9,063 bytes on the wire when it opens its own connection, and 203 of those bytes are the reading: 2.2%. The same report on a connection that is already open is 889 bytes, a tenth. Nothing about the encoding of the reading can move the number that far.

Batching is the second lever and it compounds with the first. Ten readings in one request on a fresh connection cost 1,013 bytes each; fifty on a kept-alive connection cost 139 each, 65 times less than one reading per fresh connection.

Session resumption bought nothing on this path: the server accepted none of 200 resumed sessions, so a device that reconnects for every report pays for a full handshake every time whatever it offers.

Keeping a connection open has a limit that the short probe put between 60 and 90 seconds of idle time on this endpoint. So the keep-alive saving is real for a device reporting every 10 s, marginal at one report a minute, and not available at five minutes unless the device sends something in between.

Latency follows the same split: 849 ms at the median for a report that opens a connection, 335 ms on an open one, with 95th percentiles of 2.0 s and 1.2 s.

For this use case (a temperature reading that matters within a minute or two), a fresh connection every 60 s is 392 MB a month per device, which fits under the 512 MB limit on this SIM group with little room; every 10 s is 2,349 MB and does not fit. A report every 5 minutes is 78 MB. The ESP32 firmware opens a new connection per report because an open TLS session costs it memory it does not have (README, "Memory budget"), so for that device the fresh rows are the ones that apply, and batching several readings into one request every few minutes is the change that would cut its data most.

What the SIM billed that the device never saw is the question the first run could not answer and the rerun could, roughly. The SIM posts usage when a data session ends, and in the first session it stayed open through every run, so the one SIM-side figure covers the whole afternoon: 75.4 MB billed against about 5.2 MB that the harness counted, the difference being mostly the phone itself. Repeated with the session closed around each run, the SIM billed 12.39 MB for a run in which the harness counted 5.07 MB: 2.45 times at most, about 1.4 times once the idle control's rate is taken out. The practical points are two. A phone used as the router can cost an order of magnitude more than the telemetry it carries, so a dedicated modem or router is what a real deployment wants. And to reconcile device bytes with billed bytes, close the data session around each run (see "Device side against SIM side").

## Threats to validity, and limits

These were written before the session and hold for any repeat of it. Where the session above did something different, the item says so.

1. **The phone shares the SIM.** An iPhone used as a router sends its own traffic over the same SIM: push notifications, iCloud, system services. The SIM-side counter cannot tell that apart from telemetry. Mitigations: the idle control run measures the background rate. The harness does not subtract it: the ratio it prints is labelled an upper bound, and an adjusted figure is to be worked by hand from the idle rate, with its uncertainty stated (the first session produced neither a ratio nor an idle rate, because the counter did not move while the data session stayed open; the rerun produced both); before running, the phone has Low Data Mode on for the Telnyx line, Background App Refresh off, and Allow Cellular Data Switching off (with it on, the phone can move data to its other line and the SIM counter would under-report). A dedicated modem would remove this problem; a phone cannot.
2. **The laptop is chatty too.** macOS talks to the network on its own. In this session that was handled with a packet filter that let out only DNS, DHCP, ICMP and the backend (see Conditions): closing apps is not enough, the Mac's background traffic was megabytes in seconds. Device-side per-request numbers are unaffected, because they are counted on the benchmark's own sockets.
3. **The SIM counter is coarse and delayed.** Its resolution and update latency are properties of the platform that this benchmark discovers rather than assumes; `sim.jsonl` shows both. If a single cell does not move the counter measurably, only the whole-run ratio is reported and per-cell SIM deltas are omitted. The authoritative per-session record is a Wireless Detail Record report, which the harness does not automate.
4. **One place, one time, one carrier, one device.** Latency percentiles describe this radio link during this run. They are not a statement about Telnyx's network in general, and repeating the run elsewhere would give different tails. The byte counts should transfer; the latencies will not.
5. **Bytes transfer better than latency.** TLS byte counts depend on the server's certificate chain and the cipher suite, both fixed for a given endpoint. They change if the endpoint's certificate changes.
6. **DNS is not counted on the device side.** Lookups happen in the system resolver. They appear in the SIM-side number.
7. **`resume` depends on the server.** Session resumption only happens if the endpoint issues tickets and honours them. `requests.jsonl` records for every request whether the session was actually resumed, and the report counts them, so a `resume` cell that silently fell back to full handshakes is visible.
8. **The cost projection is linear.** It multiplies mean bytes per report by reports per month. It ignores retries, backlog flushes after outages, and any minimum-billing increment per data session, which would add to the bill of a device that reconnects for every report.
9. **HTTPS only.** MQTT and CoAP are not compared. For the keep-alive case MQTT would look similar; for the reconnect-per-report case CoAP over DTLS would look very different. That is the experiment I would run next.
10. **The harness uses the link it is measuring.** Reading the SIM counter means calling fleet-api, over the same hotspot, on connections the device-side byte counter does not see. `meta.json` records how many such calls a run made (`harness_api_calls`), and any SIM/device ratio is therefore an upper bound on protocol overhead rather than a measurement of it. The first session produced no ratio; the rerun's is reported with that caveat.
11. **Megabytes.** Device-side totals are in 10^6-byte megabytes. The SIM counter is taken at face value; if the platform's megabyte is 2^20 bytes, the SIM/device ratio shown is 4.9 % low. Established after the session closed: the counter is in 10^6-byte megabytes and the wireless detail records are in 2^20-byte megabytes (see "Device side against SIM side").
12. **Failed requests are left out of the byte means.** Each table gives `n ok / sent`. A cell with many failures understates what that strategy costs, because a failed handshake still went over the air.
13. **The instrument is not the demo device.** The harness runs in the laptop agent (CPython, OpenSSL, TLS 1.3), because that is where every byte can be counted and the connection strategy varied. The ESP32 firmware speaks the same HTTP and JSON through mbedTLS, negotiates TLS 1.2 with this endpoint, and opens a new connection for every report (an open TLS session holds about 33 kB of the board's system heap and leaves about 23 kB free, so the firmware does not hold one between reports). Its handshake is not byte-for-byte the laptop's, and the board cannot count TLS records. So the per-strategy numbers describe the protocol on this endpoint as measured from the laptop; what the board itself costs was to be measured separately, from the SIM counter alone, and was not in any useful way: the board's first run happened before it was known that the session has to be closed around a run, and the second gives only a loose upper bound (see "The ESP32 against the SIM counter").
14. **Loopback proves the harness, nothing more.** CI runs the harness against a local server on every push so that the tool stays honest. Those runs are labelled `NOT-CELLULAR` in their own metadata and are discarded.
