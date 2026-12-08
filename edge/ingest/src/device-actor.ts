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
 */
import { type AlarmInfo, StatefulActor } from "@telnyx/edge-runtime";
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
import { offlineAfterMs } from "../../shared/src/config";
import {
  ALERT_NAMES,
  type DeviceEvent,
  type DeviceState,
  applyEnvelope,
  initialState,
  markOffline,
  summarize,
} from "../../shared/src/device-state";
import { makeLogger } from "../../shared/src/log";

interface DeviceDoc {
  state: DeviceState;
  events: DeviceEvent[];
  commands: CommandRecord[];
  /** Silence, in ms, after which the alarm marks the device offline; null = disarmed. */
  watchdog_ms: number | null;
}

const DOC_KEY = "doc";
const log = makeLogger("device-actor");

export class Device extends StatefulActor implements DeviceActorApi {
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
      log(e.type === "device_offline" || e.type === "alert_raised" ? "warn" : "info", "device_event", {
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
    if (config.flags.watchdog) {
      doc.watchdog_ms = offlineAfterMs(config);
      await this.ctx.storage.setAlarm(input.recv_ms + doc.watchdog_ms);
    } else if (doc.watchdog_ms !== null) {
      doc.watchdog_ms = null;
      await this.ctx.storage.deleteAlarm();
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
    log("warn", "envelope_rejected", { device_id: this.ctx.id, reason });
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
    log("info", "command_queued", { device_id: this.ctx.id, command_id: record.id, name });
    return record;
  }

  /** Decommission: clear the alarm first, or it would fire against empty state. */
  async wipe(): Promise<void> {
    await this.ctx.storage.deleteAlarm();
    await this.ctx.storage.deleteAll();
    log("info", "device_wiped", { device_id: this.ctx.id });
  }

  /**
   * Silent-device watchdog. Delivery is at-least-once and a handler that
   * throws loses its alarm after three retries, so this re-checks state
   * before acting and never lets an error escape.
   */
  override async alarm(info: AlarmInfo): Promise<void> {
    try {
      const doc = await this._load();
      if (!doc || doc.watchdog_ms === null) return;
      const now = Date.now();
      const dueAt = (doc.state.last_seen_ms ?? 0) + doc.watchdog_ms;
      if (now + 1000 < dueAt) {
        // A reading landed after this alarm was scheduled; wait for the new deadline.
        await this.ctx.storage.setAlarm(dueAt);
        return;
      }
      const events: DeviceEvent[] = [];
      if (markOffline(doc.state, now, events)) {
        this._record(doc, events);
        await this.ctx.storage.put(DOC_KEY, doc);
      }
    } catch (err) {
      log("error", "watchdog_failed", {
        device_id: this.ctx.id,
        retry: info.retryCount,
        error: err instanceof Error ? err.message : String(err),
      });
      await this.ctx.storage.setAlarm(Date.now() + 60_000).catch(() => {});
    }
  }
}
