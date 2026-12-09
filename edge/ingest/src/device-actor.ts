/**
 * Device — one Stateful Actor instance per device_id.
 *
 * Owns everything about a device that is read-modify-write: the highest seq
 * processed, which skipped seqs are still outstanding, the rolling window,
 * alert state, counters, the downlink command queue, and the silent-device
 * alarm. The platform runs one method at a time per instance and persists a
 * turn's writes atomically, so none of this needs a lock or a transaction.
 *
 * The decisions themselves live in shared/src/device-state.ts (pure and unit
 * tested). This class only loads, applies, persists and logs.
 *
 * Storage is a single key. Every storage call is a round trip to the actor's
 * state store, so one get and one put per ingest is the cheapest shape, and
 * the document stays small (a 60-reading window plus 50 events is ~15 KB).
 *
 * The actor is also where the MQTT path ends. A device's WebSocket, once the
 * function has authenticated its handshake (shared/src/mqtt-upgrade.ts), is
 * handed to `webSocket()` below. Each PUBLISH then goes through the same
 * applyAuthenticated -> ingest() as an HTTPS POST: the socket is one more
 * way in, not a second set of rules. See "The MQTT path" in
 * docs/ARCHITECTURE.md for what that does and does not guarantee.
 */
import { type AlarmInfo, StatefulActor, env as ambientEnv } from "@telnyx/edge-runtime";
// Types only: the socket is the platform's, the `ws` package is not bundled.
import type { RawData, WebSocket } from "ws";
import {
  COMMAND_MAX_DELIVERIES,
  COMMAND_NAME_RE,
  COMMAND_REDELIVER_MS,
  type Command,
  type CommandArgs,
  type CommandRecord,
  type DeviceActorApi,
  type DeviceSnapshot,
  type IngestCall,
  type IngestReply,
  MAX_COMMANDS,
  MAX_EVENTS,
  commandArgsError,
} from "../../shared/src/actor-contract";
import { type FleetConfig, offlineAfterMs } from "../../shared/src/config";
import {
  ALERT_NAMES,
  type DeviceEvent,
  type DeviceState,
  applyEnvelope,
  initialState,
  markOffline,
  summarize,
} from "../../shared/src/device-state";
import { applyAuthenticated, logIngest, newRequestId } from "../../shared/src/ingest-core";
import { type Logger, makeLogger } from "../../shared/src/log";
import { CLOSE_NOT_AUTHORIZED, CLOSE_PROTOCOL, CLOSE_REVOKED, CLOSE_TAKEN_OVER } from "../../shared/src/mqtt";
import {
  CONNECT_DEADLINE_MS,
  type FrameOutput,
  MqttSession,
  type PublishOutcome,
} from "../../shared/src/mqtt-session";
import { type LinkContext, decodeLinkHeaders } from "../../shared/src/mqtt-upgrade";
import { MAX_BODY_BYTES } from "../../shared/src/protocol";
import { type DeviceRecord, type KvLike, REGISTRY_CACHE_TTL_MS, Registry } from "../../shared/src/registry";

interface DeviceDoc {
  state: DeviceState;
  events: DeviceEvent[];
  commands: CommandRecord[];
  /** Silence, in ms, after which the alarm marks the device offline; null = disarmed. */
  watchdog_ms: number | null;
}

const DOC_KEY = "doc";
/**
 * The highest key generation this device had when it was deleted. The one
 * thing a wipe leaves behind, and it is not device state: snapshot() reports
 * a wiped device as not existing.
 */
const RETIRED_KEY = "retired_key_gen";

/** One live MQTT connection. Held in memory only: it dies with the socket, as it should. */
interface Link {
  ws: WebSocket;
  session: MqttSession;
  ctx: LinkContext;
  /** The fleet config this connection last used, where it came from, and when it was read. */
  config: { config: FleetConfig; problems: string[] };
  configSrc: "kv" | "kv_last_known" | "handshake";
  configMs: number;
  /**
   * True once this device's own registry entry has been read through the
   * actor's KV binding on this connection. A missing entry is then a deleted
   * device. (Before that it needs the deletion's own record; see _standing.)
   */
  kvProven: boolean;
  /**
   * Set when KV had neither the entry nor a record of its deletion: this
   * binding may not reach the registry at all. Not asked again until then.
   */
  kvBlindUntilMs: number;
  /** CONNECT must have arrived by this time (accept + CONNECT_DEADLINE_MS). */
  connectByMs: number;
}

type Revoked = "device_deleted" | "device_disabled" | "key_rotated";

/** Does this registry entry still allow the connection the handshake opened? */
const revokedBy = (record: DeviceRecord, ctx: LinkContext): Revoked | null =>
  !record.enabled
    ? "device_disabled"
    : record.key_gen !== ctx.keyGen || record.kid !== ctx.kid
      ? "key_rotated"
      : null;

/**
 * KV readers, one per binding object, shared by every Device instance this
 * runtime hosts: the same per-container cache the function keeps, with the
 * same TTLs (registry.ts).
 */
const registries = new WeakMap<object, Registry>();

const WS_OPEN = 1;

function toBytes(data: RawData): Uint8Array {
  if (Array.isArray(data)) return Buffer.concat(data);
  if (data instanceof ArrayBuffer) return new Uint8Array(data);
  return data;
}

const NO_CONNECT_REASON = `no CONNECT within ${CONNECT_DEADLINE_MS / 1000} s of the handshake`;

/** A close reason must be printable and fit a close frame (123 bytes). */
const closeReason = (s: string) => s.replace(/[^\x20-\x7e]/g, "?").slice(0, 120);

export class Device extends StatefulActor implements DeviceActorApi {
  /**
   * Live connections of this device. An instance field is right for exactly
   * this: an open socket keeps the instance in memory, and whatever replaces
   * the instance severs its sockets too, so the map and the sockets cannot
   * disagree. Nothing here needs to survive; what does is in storage.
   */
  private _links = new Map<WebSocket, Link>();
  private _kvReader: Registry | null | undefined;

  /**
   * Log lines of the socket frame being handled, held back until the whole
   * frame has been applied. A frame is one turn: if a later packet in it
   * throws, the platform discards every write the turn made, and a line
   * already printed ("accepted seq 1", "device_online") would describe
   * something that never happened. Null outside a frame: an RPC call's lines
   * go straight out, as they always have.
   */
  private _held: string[] | null = null;
  private _log: Logger = makeLogger("device-actor", (line) => {
    if (this._held) this._held.push(line);
    else console.log(line);
  });

  private async _load(): Promise<DeviceDoc | undefined> {
    return this.ctx.storage.get<DeviceDoc>(DOC_KEY);
  }

  private _fresh(): DeviceDoc {
    return { state: initialState(this.ctx.id), events: [], commands: [], watchdog_ms: null };
  }

  private _record(doc: DeviceDoc, events: DeviceEvent[]): void {
    if (events.length === 0) return;
    doc.events.push(...events);
    if (doc.events.length > MAX_EVENTS) doc.events.splice(0, doc.events.length - MAX_EVENTS);
    for (const e of events) {
      this._log(e.type === "device_offline" || e.type === "alert_raised" ? "warn" : "info", "device_event", {
        device_id: this.ctx.id,
        type: e.type,
        at_ms: e.at_ms,
        ...(e.seq !== undefined ? { seq: e.seq } : {}),
        ...e.detail,
      });
    }
  }

  /** Dedupe by seq, update the window and aggregates, evaluate alert transitions. */
  async ingest(call: IngestCall): Promise<IngestReply> {
    const doc = (await this._load()) ?? this._fresh();
    const { input, config } = call;

    const { results, events } = applyEnvelope(doc.state, input, config);
    this._record(doc, events);

    for (const id of call.acks) {
      const cmd = doc.commands.find((c) => c.id === id);
      if (cmd && cmd.acked_ms === null) cmd.acked_ms = input.recv_ms;
    }
    const commands: Command[] = [];
    if (config.flags.downlink) {
      for (const cmd of doc.commands) {
        if (cmd.acked_ms !== null || cmd.deliveries >= COMMAND_MAX_DELIVERIES) continue;
        const due =
          cmd.delivered_ms === null || input.recv_ms - cmd.delivered_ms >= COMMAND_REDELIVER_MS;
        if (!due) continue;
        cmd.delivered_ms = input.recv_ms;
        cmd.deliveries += 1;
        commands.push({ id: cmd.id, name: cmd.name, args: cmd.args });
      }
    }

    // Heartbeat watchdog: every request pushes the alarm back. If the device
    // goes silent the alarm fires and alarm() marks it offline.
    // The alarm is also the CONNECT deadline of a socket that has been
    // accepted and has not connected yet (webSocket() below); there is one
    // alarm per instance, so the earlier of the two is what gets set.
    const connectBy = this._connectDeadline();
    if (config.flags.watchdog) {
      doc.watchdog_ms = offlineAfterMs(config);
      const due = input.recv_ms + doc.watchdog_ms;
      await this.ctx.storage.setAlarm(connectBy === null ? due : Math.min(due, connectBy));
    } else if (doc.watchdog_ms !== null) {
      doc.watchdog_ms = null;
      if (connectBy === null) await this.ctx.storage.deleteAlarm();
      else await this.ctx.storage.setAlarm(connectBy);
    }

    await this.ctx.storage.put(DOC_KEY, doc);

    const counts = { accepted: 0, late: 0, duplicate: 0, stale_epoch: 0, seq_jump: 0 };
    for (const r of results) {
      if (r.outcome === "late") {
        counts.accepted += 1;
        counts.late += 1;
      } else {
        counts[r.outcome] += 1;
      }
    }
    return {
      results,
      counts,
      epoch: doc.state.epoch,
      alerts_active: ALERT_NAMES.filter((n) => doc.state.alerts[n].active),
      commands,
    };
  }

  /**
   * A request that authenticated but failed envelope validation. Counted on
   * the device so a firmware bug shows up in that device's own state.
   */
  async noteRejected(reason: string, recvMs: number): Promise<void> {
    const doc = (await this._load()) ?? this._fresh();
    doc.state.counters.rejected += 1;
    doc.state.last_rejected = { at_ms: recvMs, reason: reason.slice(0, 200) };
    if (doc.state.first_seen_ms === null) doc.state.first_seen_ms = recvMs;
    await this.ctx.storage.put(DOC_KEY, doc);
    this._log("warn", "envelope_rejected", { device_id: this.ctx.id, reason });
  }

  /** Read-only view for the query path. Never writes. */
  async snapshot(nowMs?: number): Promise<DeviceSnapshot> {
    const stored = await this._load();
    const doc = stored ?? this._fresh();
    return {
      exists: stored !== undefined,
      summary: summarize(doc.state, nowMs ?? Date.now()),
      window: doc.state.window,
      events: doc.events,
      commands: doc.commands,
      watchdog_ms: doc.watchdog_ms,
    };
  }

  /** Queue a downlink command; the device receives it in its next ingest response. */
  async enqueueCommand(name: string, args: CommandArgs, nowMs?: number): Promise<CommandRecord> {
    if (!COMMAND_NAME_RE.test(name)) throw new Error("invalid command name");
    const argError = commandArgsError(args);
    if (argError) throw new Error(argError);

    const doc = (await this._load()) ?? this._fresh();
    const record: CommandRecord = {
      id: crypto.randomUUID().replaceAll("-", "").slice(0, 12),
      name,
      args,
      queued_ms: nowMs ?? Date.now(),
      delivered_ms: null,
      deliveries: 0,
      acked_ms: null,
    };
    doc.commands.push(record);
    while (doc.commands.length > MAX_COMMANDS) {
      // Prefer dropping a finished command; otherwise the oldest.
      const done = doc.commands.findIndex(
        (c) => c.acked_ms !== null || c.deliveries >= COMMAND_MAX_DELIVERIES,
      );
      doc.commands.splice(done >= 0 ? done : 0, 1);
    }
    await this.ctx.storage.put(DOC_KEY, doc);
    this._log("info", "command_queued", { device_id: this.ctx.id, command_id: record.id, name });
    return record;
  }

  /** Decommission: clear the alarm first, or it would fire against empty state. */
  async wipe(retiredKeyGen?: number): Promise<void> {
    const before = (await this.ctx.storage.get<number>(RETIRED_KEY)) ?? 0;
    await this.ctx.storage.deleteAlarm();
    await this.ctx.storage.deleteAll();
    // A deleted device must not keep a socket it could go on publishing through,
    // nor open another: the function goes on accepting its old secret from its
    // registry cache for up to 30 s, and a socket accepted then would otherwise
    // live for as long as the platform lets a connection live. The generation
    // that was retired is kept, and webSocket() refuses it. A device registered
    // again under this id gets a later generation and is not affected.
    const retired = Math.max(before, typeof retiredKeyGen === "number" && Number.isInteger(retiredKeyGen) ? retiredKeyGen : 0);
    if (retired > 0) await this.ctx.storage.put(RETIRED_KEY, retired);
    for (const link of [...this._links.values()]) this._drop(link, CLOSE_REVOKED, "device deleted");
    this._log("info", "device_wiped", { device_id: this.ctx.id });
  }

  // --- MQTT over WebSocket -------------------------------------------------------

  /**
   * Take ownership of a connection the front door authenticated. Called once
   * per connection; after it returns, every frame is dispatched to the
   * `message` listener one at a time, serialised with ingest(), snapshot() and
   * the alarm exactly like an RPC call.
   */
  override async webSocket(ws: WebSocket, req: Request): Promise<void> {
    const ctx = decodeLinkHeaders(req.headers);
    if (!ctx || ctx.deviceId !== this.ctx.id) {
      // Only reachable by something other than our front door forwarding here.
      this._log("error", "mqtt_refused", { device_id: this.ctx.id, reason: "no_link_context" });
      ws.close(CLOSE_NOT_AUTHORIZED, "not authenticated by the front door");
      return;
    }
    // Deleted since the function last looked? (wipe() above.) Asked of the
    // actor's own storage, so it holds whether or not KV is readable here.
    const retired = (await this.ctx.storage.get<number>(RETIRED_KEY)) ?? 0;
    if (ctx.keyGen <= retired) {
      this._log("warn", "mqtt_refused", { device_id: this.ctx.id, req_id: ctx.reqId, reason: "device_deleted" });
      ws.close(CLOSE_REVOKED, "device deleted");
      return;
    }
    // One connection per device, the newest wins (MQTT 3.1.4-2), and it wins
    // here, when it is accepted, not when it sends CONNECT: a socket that has
    // authenticated and not yet connected is a connection of this device like
    // any other, and must not be able to pile up beside the others. After a
    // dead zone the old socket is usually still half-open on this side.
    for (const other of [...this._links.values()]) {
      this._drop(other, CLOSE_TAKEN_OVER, "another connection opened for this device");
    }
    const link: Link = {
      ws,
      ctx,
      config: { config: ctx.config, problems: ctx.configProblems },
      configSrc: "handshake",
      configMs: Date.now(),
      kvProven: false,
      kvBlindUntilMs: 0,
      connectByMs: Date.now() + CONNECT_DEADLINE_MS,
      session: new MqttSession({
        deviceId: ctx.deviceId,
        maxPayloadBytes: MAX_BODY_BYTES,
        onPublish: (payload) => this._publish(link, payload),
        onConnect: ({ keepAlive }) => {
          this._log("info", "mqtt_connected", { device_id: this.ctx.id, req_id: ctx.reqId, keep_alive_s: keepAlive });
        },
      }),
    };
    this._links.set(ws, link);
    this._log("info", "mqtt_open", {
      device_id: this.ctx.id,
      req_id: ctx.reqId,
      subprotocol: ws.protocol,
      kv_binding: this._registry() !== null,
      sockets: this._links.size,
    });

    ws.on("message", async (data: RawData, isBinary: boolean) => {
      const held: string[] = [];
      this._held = held;
      try {
        let out: FrameOutput;
        if (!link.session.connected && Date.now() > link.connectByMs) {
          // The alarm normally closes it first; this is the same rule for a
          // deadline the alarm missed.
          link.session.end();
          out = { send: [], close: { code: CLOSE_PROTOCOL, reason: NO_CONNECT_REASON } };
        } else {
          out = await link.session.handleFrame(toBytes(data), isBinary);
        }
        // Sent last, and only now. See _publish for why this is as close to
        // "durable before acknowledged" as a socket frame gets on this platform.
        if (ws.readyState === WS_OPEN) for (const packet of out.send) ws.send(packet);
        if (out.close) {
          this._log(out.close.code === 1000 ? "info" : "warn", "mqtt_close", {
            device_id: this.ctx.id,
            req_id: ctx.reqId,
            code: out.close.code,
            reason: out.close.reason,
          });
          ws.close(out.close.code, closeReason(out.close.reason));
        }
      } catch (err) {
        // Nothing was sent for this frame, and rethrowing makes the platform
        // discard the turn's writes and close the socket (1011): the device
        // was told nothing it could act on and will send the frame again.
        // The lines the frame's packets wrote describe work that is being
        // undone, so they are dropped and this one line stands for them.
        this._held = null;
        this._log("error", "mqtt_frame_rolled_back", {
          device_id: this.ctx.id,
          req_id: ctx.reqId,
          error: err instanceof Error ? err.message : String(err),
          log_lines_withheld: held.length,
        });
        throw err;
      }
      this._held = null;
      for (const line of held) console.log(line);
    });
    ws.on("close", (code: number) => {
      link.session.end();
      this._links.delete(ws);
      this._log("info", "mqtt_closed", { device_id: this.ctx.id, req_id: ctx.reqId, code, sockets: this._links.size });
    });
    ws.on("error", (err: Error) => {
      this._log("warn", "mqtt_socket_error", { device_id: this.ctx.id, req_id: ctx.reqId, error: err.message });
    });

    // The CONNECT deadline. An actor runs only when something calls it, so the
    // only timer there is is the instance's one alarm, which the silent-device
    // watchdog also uses: it is pulled forward to this deadline if it was set
    // later, and alarm() re-arms it for the watchdog afterwards. If it cannot
    // be set, the deadline is still applied to the socket's next frame, and
    // the next connection of this device replaces the socket in any case.
    try {
      const at = await this.ctx.storage.getAlarm();
      if (at === null || at > link.connectByMs) await this.ctx.storage.setAlarm(link.connectByMs);
    } catch (err) {
      this._log("warn", "mqtt_connect_deadline_not_armed", {
        device_id: this.ctx.id,
        req_id: ctx.reqId,
        error: err instanceof Error ? err.message : String(err),
      });
    }
  }

  private _drop(link: Link, code: number, reason: string): void {
    link.session.end();
    this._links.delete(link.ws);
    this._log("warn", "mqtt_close", { device_id: this.ctx.id, req_id: link.ctx.reqId, code, reason });
    link.ws.close(code, closeReason(reason));
  }

  /** The earliest CONNECT deadline among sockets that have not connected yet, or null. */
  private _connectDeadline(): number | null {
    let earliest: number | null = null;
    for (const link of this._links.values()) {
      if (link.session.connected) continue;
      if (earliest === null || link.connectByMs < earliest) earliest = link.connectByMs;
    }
    return earliest;
  }

  /**
   * A KV reader, if this runtime resolves the FLEET_KV binding for actors.
   * Resolved once per instance, so its caches hold even if the runtime hands
   * out a new binding object on every access; shared between instances when
   * the binding object is stable.
   */
  private _registry(): Registry | null {
    if (this._kvReader !== undefined) return this._kvReader;
    this._kvReader = this._resolveRegistry();
    return this._kvReader;
  }

  private _resolveRegistry(): Registry | null {
    for (const source of [this.env, ambientEnv] as unknown[]) {
      let kv: KvLike | undefined;
      try {
        kv = (source as { FLEET_KV?: KvLike } | null | undefined)?.FLEET_KV;
      } catch {
        kv = undefined;
      }
      if (!kv || typeof kv.get !== "function") continue;
      let registry = registries.get(kv);
      if (!registry) {
        registry = new Registry(kv);
        registries.set(kv, registry);
      }
      return registry;
    }
    return null;
  }

  /**
   * May this connection still publish, according to the registry now?
   *
   * The function decided that once, at the handshake. This asks again through
   * the actor's own KV binding, cached like the function's (30 s), so that a
   * device deleted, disabled or re-keyed loses an open connection within the
   * bound an HTTPS request is refused in.
   *
   * Two rules keep that from ending connections it should not:
   *
   * A cached entry never revokes by itself. This cache and the function's are
   * filled at different moments, so when they disagree either may be the
   * stale one: after a key rotation the function can have accepted the new
   * key while this cache still holds the old generation, and the same after
   * disable / re-enable. KV is read again, past the cache, and only that
   * answer ends the connection.
   *
   * A missing entry needs proof that the device was deleted, not merely that
   * this binding returned nothing (it may not reach the function's namespace
   * at all). Proof is either: this connection has read the device's own entry
   * through this binding before; or KV holds the record the delete left
   * behind (registry.ts, retireDevice: `retired/<id>`, the highest key
   * generation retired) and it covers this connection's generation. The
   * second catches a connection of a deleted device that webSocket() let in
   * because the delete's call to this actor never arrived (the registry entry
   * is retired first, the actor wiped second). With neither, the binding is
   * left alone for one cache lifetime and the handshake stands.
   *
   * If the actor has no KV binding, or KV cannot be read, the handshake's
   * decision stands until the connection ends, which the platform forces
   * within an hour.
   */
  private async _standing(
    link: Link,
    registry: Registry | null,
    now: number,
  ): Promise<{ record: DeviceRecord | null; revoked: Revoked | null }> {
    const unknown = { record: null, revoked: null };
    if (!registry || now < link.kvBlindUntilMs) return unknown;
    const id = this.ctx.id;
    let record: DeviceRecord | null;
    try {
      record = await registry.getDevice(id);
      if (record === null || revokedBy(record, link.ctx)) record = await registry.refreshDevice(id);
      if (record === null) {
        if (link.kvProven || (await registry.keyGenFloor(id)) >= link.ctx.keyGen) {
          return { record: null, revoked: "device_deleted" };
        }
        link.kvBlindUntilMs = now + REGISTRY_CACHE_TTL_MS;
        return unknown;
      }
    } catch {
      return unknown; // KV unreadable right now: carry on with what we have
    }
    link.kvProven = true;
    return { record, revoked: revokedBy(record, link.ctx) };
  }

  /**
   * One PUBLISH: the envelope goes through exactly what an HTTPS body goes
   * through after authentication.
   *
   * Two things the HTTPS path gets from the function on every request have to
   * be obtained here, because the function saw only the handshake:
   *
   * Registry entry. Re-read through the actor's own KV binding (_standing),
   * so deleting or disabling a device or rotating its key ends an open
   * connection on its next publish, as it ends HTTPS requests.
   *
   * Fleet config. STALENESS BOUND: read through the same binding with the
   * function's own cache (CONFIG_CACHE_TTL_MS, 15 s), so a threshold changed
   * in KV applies within 15 s with no deploy, the same bound as HTTPS. If the
   * actor cannot read KV, the config the function read at the handshake is
   * used instead, and is then as old as the connection: at most the
   * platform's 3,600 s connection budget plus the function's 15 s cache.
   * `config_src` in the log line says which applied ("kv", "kv_last_known"
   * after a failed refresh, or "handshake"), with `config_age_ms` when it is
   * not a current KV read.
   *
   * Durability. ingest() awaits its storage write before this returns, and
   * the PUBACK is sent after that, as the handler's last act. The platform
   * documents that a socket frame is NOT held for the turn's commit the way an
   * RPC result is ("ws.send() is immediate — and not held for durability"),
   * so a crash between that send and the end-of-turn commit would leave an
   * acknowledged reading unstored. The HTTPS 200 has no such window. A device
   * closes it by re-publishing its last acknowledged batch after a connection
   * that ended without a clean close; the duplicate is recognised by seq.
   */
  private async _publish(link: Link, payload: Uint8Array): Promise<PublishOutcome> {
    const recvMs = Date.now();
    const reqId = newRequestId();
    const { ctx } = link;
    let simCardId = ctx.simCardId;

    const registry = this._registry();
    const { record: current, revoked } = await this._standing(link, registry, recvMs);
    if (current) simCardId = current.sim_card_id;
    if (revoked) {
      logIngest(this._log, {
        transport: "mqtt",
        reqId,
        deviceId: this.ctx.id,
        status: revoked === "device_disabled" ? 403 : 401,
        outcome: "rejected",
        latencyMs: Date.now() - recvMs,
        fields: { reason: revoked, bytes_in: payload.byteLength },
      });
      return { close: { code: CLOSE_REVOKED, reason: revoked.replace("_", " ") } };
    }

    const fresh = registry && link.kvProven && current ? await registry.tryGetConfig() : null;
    if (fresh) {
      link.config = fresh;
      link.configSrc = "kv";
      link.configMs = recvMs;
    } else if (link.configSrc === "kv") {
      link.configSrc = "kv_last_known";
    }

    const result = await applyAuthenticated({
      raw: payload,
      deviceId: this.ctx.id,
      kid: ctx.kid,
      keyGen: ctx.keyGen,
      simCardId,
      recvMs,
      target: {
        // By value, as a call through a stub would be: ingest() owns what it is given.
        ingest: (call) => this.ingest(structuredClone(call)),
        noteRejected: (reason, at) => this.noteRejected(reason, at),
      },
      getConfig: async () => link.config,
    });
    logIngest(this._log, {
      transport: "mqtt",
      reqId,
      deviceId: this.ctx.id,
      status: result.status,
      outcome: result.outcome,
      latencyMs: Date.now() - recvMs,
      fields: {
        ...result.fields,
        config_src: link.configSrc,
        ...(link.configSrc === "kv" ? {} : { config_age_ms: recvMs - link.configMs }),
      },
    });
    if (result.status >= 500) {
      // Nothing was stored. Thrown, so that nothing is acknowledged either.
      throw new Error(`publish not applied: ${String(result.fields.error ?? result.outcome)}`);
    }
    const reply = result.status === 200 ? result.body : { ...result.body, req_id: reqId };
    return { reply: Buffer.from(JSON.stringify(reply), "utf8") };
  }

  /**
   * The instance's one alarm, with two jobs.
   *
   * CONNECT deadline: close any socket that was accepted and has not sent
   * CONNECT in time. Memory only, and repeatable.
   *
   * Silent-device watchdog. Delivery is at-least-once and a handler that
   * throws loses its alarm after three retries, so this re-checks state
   * before acting and never lets an error escape. It has always tolerated
   * firing early (a reading may land after the alarm was scheduled), which is
   * what lets the CONNECT deadline borrow the alarm: fired for a socket, it
   * finds the device not yet due and re-arms for the watchdog's own time.
   */
  override async alarm(info: AlarmInfo): Promise<void> {
    try {
      const now = Date.now();
      for (const link of [...this._links.values()]) {
        // The alarm's precision is about a second; so is this deadline's.
        if (!link.session.connected && now + 1000 >= link.connectByMs) {
          this._drop(link, CLOSE_PROTOCOL, NO_CONNECT_REASON);
        }
      }
      const watchdogDue = await this._watchdog(now);
      const connectBy = this._connectDeadline();
      const next = watchdogDue === null ? connectBy : connectBy === null ? watchdogDue : Math.min(watchdogDue, connectBy);
      if (next !== null) await this.ctx.storage.setAlarm(next);
    } catch (err) {
      this._log("error", "watchdog_failed", {
        device_id: this.ctx.id,
        retry: info.retryCount,
        error: err instanceof Error ? err.message : String(err),
      });
      await this.ctx.storage.setAlarm(Date.now() + 60_000).catch(() => {});
    }
  }

  /** Mark the device offline if it is due; otherwise return when it will be (null: disarmed). */
  private async _watchdog(now: number): Promise<number | null> {
    const doc = await this._load();
    if (!doc || doc.watchdog_ms === null) return null;
    const dueAt = (doc.state.last_seen_ms ?? 0) + doc.watchdog_ms;
    // A reading landed after this alarm was scheduled; wait for the new deadline.
    if (now + 1000 < dueAt) return dueAt;
    const events: DeviceEvent[] = [];
    if (markOffline(doc.state, now, events)) {
      this._record(doc, events);
      await this.ctx.storage.put(DOC_KEY, doc);
    }
    return null;
  }
}
