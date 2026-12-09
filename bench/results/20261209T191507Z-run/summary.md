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

SIM-side ground truth (Telnyx Wireless API, `current_billing_period_consumed_data`):

- first reading 0.0113 MB at 2026-12-09T19:15:12.302Z
- last reading 0.0113 MB at 2026-12-09T19:40:15.198Z
- delta **0.0 MB** over 35 readings (1 distinct values)
- device side counted **5.0885 MB** over the same period
- the counter did not move while it was being watched, so no SIM / device ratio can be computed from this run (the counter lags; watch longer with --settle, or send more data)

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

