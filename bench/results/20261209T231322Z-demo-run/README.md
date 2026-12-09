# Demo script run end to end over the SIM, 2026-12-09 23:13 to 23:41 UTC

After the submission was sent. Every step of [docs/DEMO.md](../../../docs/DEMO.md) except step 7 (which is spoken), typed by the author, on the real board and SIM, with the board's log (T1), the function log (T2) and the dashboard open. The phone was put through Airplane Mode before and after so that the SIM's usage records bracket the run.

| UTC | Step | What was seen |
|---|---|---|
| 23:13:22 | | New data sessions on the SIM after the Airplane Mode toggle (`sim-sessions`) |
| 23:14:48 | prep | Board: `command`, `set_interval`, `interval is now 5s`; then `expected_interval_s=5` |
| 23:16 | 1 | `sent` every 5 s in T1; `sim-sessions` lists the 23:13 sessions, type `data`, on Telnyx APNs |
| 23:19:45 | 2 | `over_temp` raised. 21.3 C at rest, fingers took it to 23.06 C and no further, so the first threshold (23.3) was never reached; lowered to 22.8 and the alert came on the third reading. Badge and event seen on the dashboard |
| 23:21:29 | 3 | Thresholds set to 35/33 in KV; alert cleared on the following readings. Seen on the dashboard |
| 23:22 | 4 | `sim duplicates` 6/6, `sim reorder` 8/8; 4 `duplicate` lines and 1 `late` line in the function log |
| 23:23:29 | 5 | Airplane Mode. Board: `send_failed`, `fatal` (`Wifi Internal State Error`), restart. Backend: `device_offline` 23:23:38. `wifi_joined` 23:24:24, `sent` with `n` 3 at 23:24:34, `device_online`. `gaps open 0`, `lost 0`. The dashboard tile showed the device offline and then back |
| about 23:25:30 | 6 | `sim-action disable`. `device_offline` 23:26:03. `diagnose` 32 s after the last reading: `SIM_NOT_ENABLED (layer: sim, confidence: high)`, "The SIM is 'disabled', so it is not allowed to pass data. The device is probably fine." |
| 23:27 | 6 | `sim-action enable`; SIM `enabled` again by 23:27:45; Airplane Mode toggle; `device_online` 23:30:11 |
| 23:31 | 8 | `set_interval seconds=2`, acknowledged by the board |
| 23:32:21 | 9 | `rotate` (key generation 2). Board: `"status": 401, "evt": "auth_rejected"`, `pending` 3 and growing, `retry_in_s` 57 |
| 23:33 | 9 | `scripts/esp32-deploy.sh` with the new secret in the board's config (never displayed) |
| 23:34:54 | 9 | A soft reboot (Ctrl-D at the REPL) started the agent with `heap_not_pinned`: one reading went out under the new key (`status` 200) and then nothing for 80 s |
| 23:36:20 | 9 | After unplugging and replugging the board: `heap_pinned`, then `sent` with `n` 20, 20, 20, 8: the 61 readings pending at start and those taken while they went out, all accepted. `HEALTHY`, `gaps open 0`, `lost 0` |
| 23:37 | | Interval and `expected_interval_s` put back to 10 s |
| 23:40:47 | | Session closed by Airplane Mode; usage posted |

Proof the run was on the SIM: disabling the SIM silenced the board (step 6), and the SIM's own usage records below.

## What the SIM recorded

[`wireless-detail-records.csv`](wireless-detail-records.csv), with subscriber identifiers removed. The two records that fall inside the run:

| Record written (UTC) | Covers | Down + up (MB, 2^20 bytes) | Cost (USD) |
|---|---|---|---|
| 23:23:24 | the session from 23:13:22 to the Airplane Mode of step 5 | 1.0915 + 0.8532 | 0.151686 |
| 23:40:47 | the session from about 23:30 to the closing toggle | 1.1092 + 0.6353 | 0.068036 |

There is no record in the file for the short session between step 5's recovery (23:24) and the `disable` of step 6. The second record is billed at about half the rate per megabyte of the first; I have not looked into why. These figures include the phone's own traffic, as in BENCHMARK.md.

## Files

- [`ingest-log.jsonl`](ingest-log.jsonl): `telnyx-edge logs telemetry-ingest` for the run, from 23:17:40 (as far back as the command returned when it was fetched at 23:42). 146 lines for the board, one of them the 401 at 23:32:22; the simulator's duplicate and late lines at 23:22; the rest are the `diagnose` canary.
- The board's log (T1) and the command window were read on screen and are quoted above from it; they were not saved to files.

## What this run changed in the script

1. Step 2: set the threshold about 1 C above the room, not 2. Fingers added 1.75 C.
2. Step 9: `esp32-deploy.sh` leaves the board stopped at the REPL; it does not restart it. Restart it by removing power, not with Ctrl-D: after a soft reboot the Python heap is not pinned (`heap_not_pinned`) and requests stall.
3. `mpremote ... repl` does not restart the board when it connects (seen at 23:08 and 23:34). The script said it did.
