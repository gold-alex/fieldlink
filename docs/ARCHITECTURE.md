# Architecture notes

The README says what the system does. This file records why it is shaped this way, and what was considered and rejected.

## One request, start to finish

1. The device samples the sensor, assigns the next `seq` and writes the reading to its outbox before anything is sent (a file in flash on the ESP32, with `seq` in NVS; an SQLite transaction in the laptop agent).
2. It takes the oldest readings (up to 20 on the ESP32, 50 in the laptop agent), serialises one envelope, signs those exact bytes and POSTs them.
3. `telemetry-ingest` checks, cheapest first: method, body size, `Authorization` shape, registry entry from KV (cached 30 s), signature, device enabled, schema. Nothing has touched an actor yet.
4. It reads fleet config from KV (cached 15 s) and makes one call to the `Device` actor named after the device id, passing the readings, the config and the acks.
5. The actor loads its single storage key, runs the pure reducer in `edge/shared/src/device-state.ts`, re-arms its watchdog alarm, picks any commands due for delivery, and writes the key back. If anything throws, nothing is written.
6. The function logs one line and answers. The agent removes what was answered for from its outbox.

`fleet-api` never writes device state. It calls `snapshot()` on the same actors, reads the Wireless API through the Telnyx binding, and renders.

## The MQTT path

A device can also send telemetry as MQTT 3.1.1 carried in a WebSocket, to `GET /v1/mqtt` on `telemetry-ingest`. There is no broker anywhere: the connection ends in that device's own `Device` actor, and each PUBLISH goes through the same code as an HTTPS POST.

**Where this has run.** Against the local backend: the real entry point and the real actor class on the in-memory actor runtime in `edge/local`, with the `ws` package standing in for the platform's socket, driven by the vitest suites and by `./fieldlink sim mqtt`. And on Telnyx Edge Compute, from the simulator only: on 2026-12-09 `./fieldlink sim mqtt` passed 35 of 35 checks against the deployed functions in three runs out of three, and two one-off probes checked revocation on an open connection and the CONNECT deadline. All of it from a laptop on an ordinary internet connection, not over the SIM. "Confirmed and assumed" below says, row by row, what was observed there and what still rests on the documentation or the installed SDK.

One publish, start to finish:

1. The device opens `wss://<ingest>/v1/mqtt`, offering subprotocol `mqtt`. The upgrade request carries `Authorization: TLM1 <device_id>:<kid>:<signature>` and `X-FieldLink-Connect: mqtt-connect <unix seconds>`. The signature has the TLM1 form, over the exact bytes of the connect line instead of a body, and is made with a key derived from the device secret for this purpose alone: `HMAC-SHA256(device_secret, "fieldlink-mqtt-connect-v1")`. A handshake signature therefore never verifies as the signature of an HTTPS body, and a body signature never opens a connection (`schema/vectors/mqtt-connect.json` holds the vector both implementations are checked against).
2. `telemetry-ingest` (`edge/shared/src/mqtt-upgrade.ts`) answers 426 if the request is not an upgrade, then authenticates exactly as it does for a POST: registry entry from KV, signature, device enabled. A connect line more than 120 s from the function's clock is refused. Every authentication failure is the same 401 body as on HTTPS; a disabled device gets 403. Nothing has touched an actor yet.
3. The function removes the credential and anything the client put under `x-fieldlink-*`, adds what it established (device id, key id and generation, SIM id, the fleet config it just read, a request id), and forwards the upgrade to the actor named after the device id. It returns the platform's handoff untouched and never sees the connection again.
4. `Device.webSocket()` checks that the forwarded identity is its own name, closes any connection this device already had (4004), and attaches a session (`edge/shared/src/mqtt-session.ts`) to the socket. Frames are fed to a strict packet decoder (`edge/shared/src/mqtt.ts`); MQTT packets and WebSocket frames need not line up, in either direction.
5. CONNECT must come first and within 10 s, with the device id as client id and a clean session; it is answered with CONNACK. SUBSCRIBE is accepted for one topic, the device's own reply topic.
6. A PUBLISH to `fl/<device_id>/t` carries the same envelope JSON an HTTPS body would. It goes through `applyAuthenticated` in `edge/shared/src/ingest-core.ts`: parse, validate, the actor's `ingest()` (reducer, counters, watchdog, command queue, one storage write), one structured log line with `"transport":"mqtt"`.
7. The JSON the HTTPS response would have carried is published to `fl/<device_id>/r` (QoS 0, if the device subscribed), followed by the PUBACK for a QoS 1 publish. Commands, alerts and `stale_epoch` reach an MQTT device the way they reach an HTTPS one; acks ride in the next envelope.

**Why it lives in the actor.** On this platform a WebSocket ends in a Stateful Actor: the function runs once, at the handshake, and the actor that accepts the socket stays resident and receives its frames one at a time, serialised with its RPC calls and its alarm. The device's actor is already the one place allowed to read, modify and write that device's state, so ending the connection there adds a way in without adding a second writer. The dedupe argument is unchanged: a publish and an HTTPS POST of the same reading cannot both observe "not seen yet". A broker in between would be a second system to run, a second place for a message to be duplicated or reordered, and a second credential scheme.

**One set of rules.** `ingest-core.ts` holds what both transports share: `verifyDevice` (registry and signature checks, used by the POST handler and by the upgrade handler), `applyAuthenticated` (everything after authentication) and `logIngest` (the log line, with a `transport` field of `https` or `mqtt`). The actor calls its own `ingest()` with a copy of the arguments, as a call through a stub would deliver them. `edge/test/mqtt-path.test.ts` sends the same traffic both ways and compares replies and resulting state, rather than restating expected numbers.

**What a long connection changes.** An HTTPS request brings three things with it that a publish on an open socket does not:

| Per request on HTTPS | On the socket | Bound |
|---|---|---|
| A signature over the body | One signature, over the connect line, at the handshake, made with the handshake's own derived key. After that the TLS session is what protects each publish. | A captured handshake can be replayed for at most the 120 s window either side of its timestamp, only as a handshake (it is not a credential for `POST /v1/telemetry`), and only by someone who can read the upgrade request, which TLS prevents on `wss://`. A device needs a set clock to use this path; one that has not reached NTP yet uses HTTPS, which has no freshness check. |
| Fleet config read from KV by the function (15 s cache) | The actor reads `config/fleet` itself, through the same `FLEET_KV` binding and the same 15 s cache, if the binding resolves inside the actor runtime. Otherwise it uses the config the function read at the handshake and forwarded. | With KV in the actor: 15 s, the same as HTTPS. Without: the age of the connection, at most the platform's 3,600 s connection budget plus the function's 15 s cache. Either way a threshold changed in KV needs no deploy. |
| Registry entry read from KV by the function (30 s cache) | The actor re-reads the device's entry through the same binding on each publish (30 s cache of its own). A disabled device, a rotated key or a deleted entry closes the connection (4005) and the publish is neither stored nor acknowledged. | With KV in the actor: the next publish after the 30 s cache expires, as on HTTPS. Without: the handshake's decision stands until the connection ends, at most 3,600 s. Deleting a device closes its connection at once in both cases, because delete is a call to the actor; the actor keeps the key generation that was retired, so a reconnect with the old secret, which the function goes on accepting from its cache for up to 30 s, is closed (4005) as it reaches the actor and never publishes. |

Which case applies was not something the documentation settled, so the code handles both and says which one it is in (on the deployed functions the actor does read KV; see "Confirmed and assumed"): the log line for every publish that reaches the ingest core carries `config_src` (`kv`, `kv_last_known` after a failed refresh, or `handshake`) and, when the config is not a current KV read, `config_age_ms`. The `mqtt_open` line carries `kv_binding`. Two rules keep that re-read from ending connections it should not. First, the actor's cache and the function's are filled at different moments, so when the actor's cached entry disagrees with the connection (another key generation, disabled) either may be the stale one: after a rotation the function can already have accepted the new key while the actor still holds the old entry. A cached entry therefore never revokes by itself; the actor reads KV again past its cache and only that answer closes the connection. Second, a missing entry needs evidence of a delete, because a binding that resolves to something empty must not read as "every device was deleted": either this connection has read the device's own entry through the binding before, or KV holds the record the delete leaves behind (`retired/<id>`, the highest key generation retired) and it covers the connection's generation. The second is the backstop for a delete whose call to the actor did not arrive (the registry entry is retired first, the actor wiped second): a socket the actor then lets in is closed at its first publish past the cache window, as an HTTPS request would be refused, and nothing is written. With neither kind of evidence the actor uses the handshake's config, revokes nothing, and asks the binding again after 30 s. `DEV_ACTOR_KV=0 npm run dev` runs the local backend in the without-KV case.

**Acknowledgement and durability.** A PUBACK is sent only after the actor's storage write for that publish has resolved, and only as the last act of handling the frame: all output for a frame is held until every packet in it has been applied. If any publish in a frame fails to apply, the handler throws, nothing in that frame is acknowledged, the turn's writes are discarded and the socket closes (1011); the device still holds the readings and sends them again. The actor's log lines for a frame are held the same way and printed only once the whole frame has applied, so a rolled-back frame leaves one `mqtt_frame_rolled_back` line and no `ingest ... accepted` or `device_event` line for work that was undone. This is weaker than the HTTPS 200 in one documented respect. The platform holds an RPC result until the turn's writes have committed; it does not hold a socket frame ("`ws.send()` is immediate, and not held for durability"). A crash between the PUBACK leaving and the turn committing would leave an acknowledged reading unstored. The device-side rule that closes the window: after a connection that ended any other way than a clean close (DISCONNECT answered with close code 1000), publish the last acknowledged batch again, first, on the next connection. The backend recognises it by `seq` and counts a duplicate. `MqttUplink` in `device/fieldlink/mqttws.py` implements the rule, including for a batch recorded before a process restart, and `sim mqtt` exercises it by dropping a connection without closing it. The rule lives in that class and nowhere else: the laptop agent's send loop and the ESP32 firmware send over HTTPS. An envelope that can never be accepted (malformed JSON, schema error, another device's id in the body) is acknowledged, so it is not resent, and the reply topic carries the same `ok:false` body and reason as the HTTPS 400.

**Limits a client must be built for.** These are the platform's, read from its documentation:

- A connection lives at most one hour (a 3,600 s duration budget), and ends without a close frame (code 1006). Deploying the function also severs every connection it carries. Reconnecting is ordinary operation, not error handling.
- One inbound frame is at most 1 MiB (1009). The envelope limit of 64 KiB applies inside that, per PUBLISH (4002).
- At most 256 frames, or 1 MiB of them, may be queued for one actor while a handler runs (1013). A device draining a backlog should put up to 100 readings in each envelope and wait for each PUBACK, not pipeline hundreds of small publishes.
- There is no idle timeout on the platform's side, but NATs and carrier gateways have their own. PINGREQ is answered; the server does not enforce the keep-alive interval.
- One connection per device. A newly accepted connection for the same device closes the older one (4004), whether or not either has sent CONNECT yet: after a dead zone the old socket is usually still half-open on the server side.

And two of this endpoint's own, so that one frame or one idle socket cannot cost more than it should:

- At most 16 MQTT packets are handled from one WebSocket frame. The packets up to the limit are handled normally, then the connection is closed (4002). Without it a single 1 MiB frame could carry some 70,000 minimal publishes into one 30 s turn.
- A socket must send CONNECT within 10 s of being accepted, or it is closed (4000). An actor runs only when something calls it, so the deadline is kept with the instance's one alarm, which the silent-device watchdog also uses: accepting a socket pulls the alarm forward to the deadline if it was set later, an HTTPS request that re-arms the watchdog in the meantime keeps the earlier of the two times, and the alarm handler, which has always tolerated firing early, closes the socket and re-arms for the watchdog. If the alarm does not come, the deadline is applied to the socket's next frame, and the device's next connection replaces the socket in any case.

**This endpoint is not a general MQTT broker.** It accepts telemetry from one device per connection and answers that device. There is no fan-out (nothing published by one client is delivered to another), no retained messages, no wildcard subscriptions, no QoS 2, no will, no username or password, and no session state kept between connections. A device may publish to `fl/<its id>/t` and subscribe to `fl/<its id>/r`, and nothing else. A general-purpose MQTT client can use it if it can add the two handshake headers, uses the device id as its client id and asks for a clean session; anything outside the subset closes the connection with a reason.

Close codes, all sent with a human-readable reason:

| Code | Meaning | Device should |
|---|---|---|
| 1000 | The device sent DISCONNECT. | Nothing. |
| 4000 | Malformed MQTT, a packet out of order (for example PUBLISH before CONNECT), a text frame, or no CONNECT within 10 s of the handshake. | Fix the client; reconnecting will not help. |
| 4001 | Valid MQTT that this endpoint does not offer (QoS 2, retain, will, username or password, a stored session, UNSUBSCRIBE, any protocol level other than 3.1.1). | Same. |
| 4002 | A packet over the size limit, or more than 16 packets in one frame. | Send smaller envelopes, one packet per frame. |
| 4003 | A client id that is not the authenticated device, or a topic or subscription other than the device's own two: another device's, a wildcard, anything else. | Same as 4000. |
| 4004 | A newer connection for this device took over. | Nothing, and in particular not reconnect: the newer connection is the device. |
| 4005 | The device was disabled or deleted, or its key was rotated. | Stop; an operator has to act. |
| 1011, 1009, 1013, 1006, 1001 | The platform's own: handler failure, frame too large, queue overflow, severed, actor restart. | Reconnect with backoff, longer after 1013. |

`MqttUplink` implements the right-hand column: after a close with any 4000-4005 code it raises `UplinkStopped` and goes on raising it, without opening a connection, until the caller calls `resume()`; after the platform's codes it leaves reconnecting, and the backoff, to its caller.

**Confirmed and assumed.** "Observed" means seen on the deployed functions on 2026-12-09.

| | Basis |
|---|---|
| An actor accepts a socket by defining `webSocket(ws, req)`; no manifest flag is involved, so `telnyx.toml` is unchanged | Platform documentation |
| The function forwards an upgrade with `stub.fetch(request)` and must return the result as it is: it is an opaque handoff object redeemed by identity, not a `Response` | Installed SDK source (`@telnyx/edge-runtime` 0.16.2) |
| Request headers the function sets reach `webSocket()`'s `req`, with hop-by-hop, `sec-websocket-*` and `x-tlnx-*` headers removed and values limited to printable ASCII | SDK source and the documented limits table |
| Frames are dispatched one at a time, serialised with RPCs and alarms; a throwing handler closes 1011 and its writes are not committed; limits and close codes as listed above | Platform documentation |
| An actor has no timer but its one alarm ("time passing alone runs nothing"), and `webSocket()` may read and set it when a socket is accepted | Platform documentation (the alarm-driven broadcast example). The CONNECT deadline relies on it. Observed: a socket that authenticated and sent nothing was closed with 4000 after 10.0 s, and the same device was still marked offline by the watchdog afterwards. |
| The first subprotocol a client offers is echoed, and the actor sees it as `ws.protocol` | Platform documentation. Observed from the client side: `mqtt` was echoed. The actor does not enforce it. |
| A socket frame is not held for the turn's commit | Platform documentation. This is the durability caveat above, not an assumption in the code's favour. |
| `FLEET_KV` is readable from inside the actor | The documentation does not settle it (`this.env` holds "your bindings"; the examples read secrets, never KV). Observed: it is readable. A device disabled through the fleet API while it held an open connection kept being acknowledged for 26 s and was closed with 4005 at its next publish, 32 s after the change; nothing was stored after that. Without KV in the actor that connection would have stayed up. The code still works either way. |
| The function receives a WebSocket upgrade on an ordinary route and the client's `Authorization` and custom headers arrive intact | Implied by the documented front-door pattern. Observed: signed handshakes are accepted and badly signed, stale and wrongly keyed ones get the uniform 401. |

**Where the actor's log lines are.** Not in the function's log: `telnyx-edge logs telemetry-ingest` held only the function's own `ingest` and `mqtt_upgrade` lines (229 lines covering two MQTT runs and the slow simulator scenarios). The actor type has its own stream, `telnyx-edge actors logs Device`, and the lines the actor writes with `console.log` are there: over one hour on 2026-12-09, `mqtt_open` with `"kv_binding":true` (17 of 17), the per-publish ingest line with `"config_src":"kv"` (42 of 42) and the watchdog's `device_event` lines. That agrees with the revocation probe above: the actor reads KV itself.

## Decisions

**The reducer is pure and lives outside the actor.** `applyEnvelope(state, input, config)` takes and returns plain data. The actor's RPC methods are load, call, save (the class has grown since to carry the WebSocket path as well). That is why the ordering and alert logic can be unit-tested with no runtime at all, and why the in-memory actor runtime used for local development has little to reproduce: serial calls, atomic commits, one alarm, private `_` methods, the codec's refusal of repeated references, and a WebSocket modelled from the platform documentation.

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
| An MQTT broker (outside the platform, or a general one built on actors) | Edge Compute has no MQTT trigger, and an outside broker is a second system with its own credentials, between the device and the one place that may write its state. What the device side wants from MQTT (one long connection, small frames, acknowledged publishes) fits in a WebSocket that ends in the device's own actor; see "The MQTT path". Fan-out, retained messages and wildcard subscriptions are what a broker is for, and nothing here needs them. |
| Cron-style staleness sweep | There is no scheduled trigger; an alarm per actor is the native equivalent and needs no fleet-wide scan. |
| Rejecting a whole batch when one reading is invalid | One corrupt reading would block a backlog forever, because the device retries the same batch. |

## Failure modes

| Failure | Behaviour |
|---|---|
| Response lost on the way back | Device retries; actor answers `duplicate`; no double count. |
| MQTT connection ends before a PUBACK arrives | The same thing: the device publishes the batch again on its next connection and the actor answers `duplicate`. |
| MQTT connection reaches the platform's one-hour budget, or the function is deployed | Closed without a close frame (1006). The device reconnects with a fresh signed handshake and re-publishes its last acknowledged batch; state is the actor's and is where the last connection left it. |
| A publish cannot be applied (storage write fails) | The handler throws: no PUBACK for anything in that frame, the turn's writes are discarded, the socket closes 1011. Equivalent to the HTTPS 503. |
| Actor crashes after sending a PUBACK and before the turn commits | The one case where MQTT is weaker than HTTPS: the acknowledged reading is not stored. Covered by the device re-publishing its last acknowledged batch after any unclean close. See "The MQTT path". |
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
| A send hangs (resolver, connect into a dead zone, a trickling peer) | Sampling runs on its own thread and is unaffected (laptop agent; on the ESP32 a hung send does not block sampling either, but a dropped Wi-Fi link does: the firmware restarts to rejoin and takes no readings until it has, as seen in the 2026-12-09 rehearsal). A whole request is bounded by a deadline (twice the socket timeout), not only each read. |
| Every request answered 400 (wrong `DEVICE_ID`, version mismatch, a proxy in front) | After three single readings refused in a row with nothing accepted in between, the agent stops dead-lettering, puts the condemned readings back, keeps everything and backs off (60 s to 15 min). One genuinely bad reading among good ones is still isolated and dead-lettered. |
| Response the agent cannot frame (bad `Content-Length`, bad chunk size) | A failed request with backoff. It used to be an uncaught error that ended the process. |
