# Architecture notes

The README says what the system does. This file records why it is shaped this way, and what was considered and rejected.

## One request, start to finish

1. The agent samples the sensor, assigns the next `seq` and writes the reading to its SQLite outbox in one transaction.
2. It takes the oldest readings (up to 50), serialises one envelope, signs those exact bytes and POSTs them.
3. `telemetry-ingest` checks, cheapest first: method, body size, `Authorization` shape, registry entry from KV (cached 30 s), signature, device enabled, schema. Nothing has touched an actor yet.
4. It reads fleet config from KV (cached 15 s) and makes one call to the `Device` actor named after the device id, passing the readings, the config and the acks.
5. The actor loads its single storage key, runs the pure reducer in `edge/shared/src/device-state.ts`, re-arms its watchdog alarm, picks any commands due for delivery, and writes the key back. If anything throws, nothing is written.
6. The function logs one line and answers. The agent removes what was answered for from its outbox.

`fleet-api` never writes device state. It calls `snapshot()` on the same actors, reads the Wireless API through the Telnyx binding, and renders.

## Decisions

**The reducer is pure and lives outside the actor.** `applyEnvelope(state, input, config)` takes and returns plain data. The actor class is about 200 lines of load, call, save. That is why the ordering and alert logic can be unit-tested with no runtime at all, and why the in-memory actor runtime used for local development only has to reproduce four properties (serial calls, atomic commits, one alarm, private `_` methods).

**Handlers take their dependencies as arguments.** `handleIngest(req, deps)` and `handleApi(req, deps)` receive the actor namespace, registry, clock, logger and `fetch`. The entry points in `ingest/src/index.ts` and `api/src/index.ts` are thin adapters from the platform's `env`. The same handlers run under vitest, under the local dev server and on the platform.

**One storage key per actor.** State, events and the command queue are one document. A reading changes several of them together (window, counters, alert state, maybe an event), and one `put` makes that atomic without relying on multi-key transactions. The document is bounded: 60 window entries, 256 gaps, 50 events, 20 commands.

**Config is an argument, not actor state.** Thresholds and flags are read from KV by the function and passed in with each call. Changing a threshold needs no deploy and no migration of thousands of actors, and an actor never holds a stale copy.

**The device decides nothing about validity that the server will re-decide.** The agent validates a reading before queueing it only to avoid storing something that can never be accepted. The server's answer is authoritative, and the agent's handling of each status code is the contract.

**Auth failures are uniform; validation failures are specific.** An unauthenticated caller learns nothing. An authenticated device gets the exact field and reason, because that caller is a firmware developer trying to fix something.

## Rejected alternatives

| Alternative | Why not |
|---|---|
| Dedupe in KV (`seen/<device>/<seq>` keys) | KV is last-write-wins with no compare-and-set. Two copies of a reading arriving together both read "absent" and both get applied. It also costs a KV write per reading. |
| `seq <= lastSeq → drop`, as in the brief's sample | Drops every late reading and everything after a counter reset. See README, "The four hard inputs". |
| Timestamp freshness window in the signature | Rejects legitimate store-and-forward traffic. Replay is already harmless because of `seq` dedupe. |
| Per-device secrets stored in KV | A registry leak becomes a credential leak. Deriving from a master key keeps secrets out of storage entirely. |
| One actor for the whole fleet | A single-threaded hot spot and a single blast radius. Per-device actors make contention structurally impossible. |
| MQTT | A good fit for the device side, but Edge Compute's only trigger is HTTP, so it would need a broker outside the platform. The benchmark's keep-alive case approximates MQTT's steady-state cost. |
| Cron-style staleness sweep | There is no scheduled trigger; an alarm per actor is the native equivalent and needs no fleet-wide scan. |
| Rejecting a whole batch when one reading is invalid | One corrupt reading would block a backlog forever, because the device retries the same batch. |

## Failure modes

| Failure | Behaviour |
|---|---|
| Response lost on the way back | Device retries; actor answers `duplicate`; no double count. |
| Actor call fails or times out | Function answers 503 with `Retry-After`; nothing was committed; device keeps the readings. |
| KV unreachable | A device the function has already authenticated keeps working from its expired cache entry (for at most 10 minutes past expiry, so a revocation made during the outage is not ignored indefinitely) and the last known config. A device not in the cache gets 503 with `Retry-After`, never 401, so it keeps its readings. |
| Garbage in `config/fleet` | Falls back field by field to defaults; the problem is reported in every ingest log line until it is fixed. |
| Master key missing from the environment | 401, decided from the key id alone before the registry is read, so the answer cannot reveal which device ids exist. The log line is at error level with `reason: master_key_missing` and the `kid`, the canary fails with the same 401, and the agent keeps its readings on a 401. |
| Wireless API unreachable | Diagnosis still answers, with `confidence: "low"` and the error as evidence. |
| Alarm delivered early or twice | The handler re-checks staleness against stored state, so it re-arms or does nothing. |
| Device clock wrong | Detected from `sent_ts`; timestamps rebuilt from reading age; original kept. |
| Device storage lost | New epoch; the backend resets sequence tracking instead of discarding the device's readings as duplicates. |
| Device storage re-created while its clock was behind | Its new epoch is older than the one on record, so nothing it sends can be stored. The reply says so (`stale_epoch`, with the `epoch` on record) instead of "duplicate"; the agent keeps the readings, moves to a newer epoch and resends. |
| One reading with a corrupt, enormous `seq` | Refused on its own (more than 2^32 ahead of the last accepted). Accepting it would make every later reading look like a duplicate. |
| A reading the function rejects | Its `seq` is passed to the actor, so it is not also reported as a gap that will never be filled. |
| Device deleted, then the same id registered again | Key generations continue from the retired entry, so the old secret stays dead and old captured requests do not replay into the new actor. Delete can be repeated to clear anything a still-sending device wrote during ingest's 30-second cache window. |
| Device authenticates but nothing it sends is stored | Diagnosis says `device_refused` with the last refusal reason, rather than `healthy` because it was seen recently. |
| The ingest probe cannot be sent (fleet-api misconfigured) | Reported as "not probed", low confidence. It is not evidence that ingest is down. |
| Outbox full | Oldest readings dropped and counted; the backend reports the range as lost. |
| Laptop rejoins Wi-Fi | With `--require-cellular` the agent stops sending and queues; each new connection is also checked to be IPv4 and leaving from the hotspot-side address, so a reconnect mid-request or an IPv6 route cannot leak. Without the flag, `diagnose` warns that readings are arriving while the SIM carries no data. |
| A send hangs (resolver, connect into a dead zone, a trickling peer) | Sampling runs on its own thread and is unaffected. A whole request is bounded by a deadline (twice the socket timeout), not only each read. |
| Every request answered 400 (wrong `DEVICE_ID`, version mismatch, a proxy in front) | After three single readings refused in a row with nothing accepted in between, the agent stops dead-lettering, puts the condemned readings back, keeps everything and backs off (60 s to 15 min). One genuinely bad reading among good ones is still isolated and dead-lettered. |
| Response the agent cannot frame (bad `Content-Length`, bad chunk size) | A failed request with backoff. It used to be an uncaught error that ended the process. |
