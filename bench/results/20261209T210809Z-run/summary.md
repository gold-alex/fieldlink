### Run `20261209T210809Z-run` (run)

- Path: **cellular-router**
- Started 2026-12-09T21:08:15.052Z, finished 2026-12-09T21:23:18.835Z
- Network, as recorded by Telnyx for this SIM: EUTRA, PLMN 310-260, APN fr5-telnyx-ota-01.mnc210.mcc311.gprs; EUTRA, PLMN 310-260, APN dc2-telnyx-internet-01.mnc210.mcc311.gprs
- carrier (operator note): 310-260
- rat (operator note): LTE
- location (operator note): indoor
- link (operator note): hotspot-wifi
- phone_low_data_mode (operator note): on
- session (operator note): closed by Airplane Mode before and after this run
- egress (operator note): 100.123.91.222 "64.16.243.224"

Bytes on the wire per request (device side; TLS records, both directions):

| cell | n ok / sent | up p50 | down p50 | total mean | per reading | JSON body | body share |
|---|---:|---:|---:|---:|---:|---:|---:|
| fresh-b1 | 200 / 200 | 2,152 | 6,884 | 9,039.1 | 9,039.1 | 203.4 | 2.2% |
| resume-b1 | 200 / 200 | 2,247 | 6,884 | 9,132.4 | 9,132.4 | 203.1 | 2.2% |
| keepalive-b1 | 200 / 200 | 488 | 333 | 864.1 | 864.1 | 203.3 | 23.5% |
| fresh-b10 | 50 / 50 | 3,206 | 6,885 | 10,093.8 | 1,009.4 | 1,258.0 | 12.5% |
| keepalive-b10 | 50 / 50 | 1,552 | 334 | 2,050.4 | 205.0 | 1,266.0 | 61.7% |
| fresh-b50 | 30 / 30 | 7,936 | 6,885 | 14,823.2 | 296.5 | 5,986.0 | 40.4% |
| keepalive-b50 | 30 / 30 | 6,272 | 334 | 6,879.3 | 137.6 | 5,986.0 | 87.0% |

Request latency, ms (connection setup included when one was opened):

| cell | n | min | p50 | p95 | p99 | max | TLS handshake p50 |
|---|---:|---:|---:|---:|---:|---:|---:|
| fresh-b1 | 200 | 450.9 | 703.9 | 1,701.9 | 2,147.1 | 2,564.1 | 177.2 |
| resume-b1 | 200 | 433.4 | 645.1 | 1,791.7 | 3,227.1 | 3,461.8 | 159.4 |
| keepalive-b1 | 200 | 215.7 | 293.5 | 1,139.2 | 1,314.7 | 1,610.2 | 128.5 |
| fresh-b10 | 50 | 473.8 | 681.2 | 1,704.8 | n/a (n < 100) | 1,891.5 | 160.2 |
| keepalive-b10 | 50 | 242.9 | 349.3 | 1,635.6 | n/a (n < 100) | 2,026.5 | 199.1 |
| fresh-b50 | 30 | 549.8 | 809.8 | 2,645.6 | n/a (n < 100) | 2,829.2 | 227.0 |
| keepalive-b50 | 30 | 227.6 | 393.6 | 2,952.2 | n/a (n < 100) | 3,364.0 | 308.2 |

SIM-side ground truth (Telnyx Wireless API, `current_billing_period_consumed_data`):

- first reading 78.190905 MB at 2026-12-09T21:08:15.052Z
- last reading 78.190905 MB at 2026-12-09T21:23:18.828Z
- delta **0.0 MB** over 17 readings (1 distinct values)
- device side counted **5.0655 MB** over the same period
- the counter did not move while it was being watched, so no SIM / device ratio can be computed from this run (the counter lags; watch longer with --settle, or send more data)

Projected monthly data per device, one reading per report. SIM/device ratio applied: 1 (none measured; device-side bytes only). Rate: no rate supplied, so no dollar figures.

A keep-alive row is only achievable at intervals shorter than the idle time a connection survives on this network (see the probe run); beyond that, every report pays for a new handshake and the fresh or resume row applies.

| cell | interval, s | reports / month | MB / month | USD / month |
|---|---:|---:|---:|---:|
| fresh-b1 | 10 | 259,200 | 2,342.9 | n/a |
| fresh-b1 | 60 | 43,200 | 390.5 | n/a |
| fresh-b1 | 300 | 8,640 | 78.1 | n/a |
| fresh-b1 | 900 | 2,880 | 26.03 | n/a |
| fresh-b1 | 3,600 | 720 | 6.51 | n/a |
| resume-b1 | 10 | 259,200 | 2,367.1 | n/a |
| resume-b1 | 60 | 43,200 | 394.5 | n/a |
| resume-b1 | 300 | 8,640 | 78.9 | n/a |
| resume-b1 | 900 | 2,880 | 26.3 | n/a |
| resume-b1 | 3,600 | 720 | 6.58 | n/a |
| keepalive-b1 | 10 | 259,200 | 224.0 | n/a |
| keepalive-b1 | 60 | 43,200 | 37.33 | n/a |
| keepalive-b1 | 300 | 8,640 | 7.47 | n/a |
| keepalive-b1 | 900 | 2,880 | 2.49 | n/a |
| keepalive-b1 | 3,600 | 720 | 0.62 | n/a |

