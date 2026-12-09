/**
 * In-memory stand-ins for the three platform pieces the functions touch:
 * the actor runtime, KV, and the Wireless API.
 *
 * They exist so the cloud side can run with no Telnyx account (unit tests,
 * CI, the simulator, the benchmark harness on loopback). They are NOT the
 * platform. What they do reproduce, because the code depends on it:
 *
 *   actors   one instance per name; calls to an instance run one at a time;
 *            a turn's writes commit together or, if the method throws, not at
 *            all; arguments and results cross the boundary by value, and a
 *            value whose graph contains a repeated reference is rejected, as
 *            the platform's actor codec does; one alarm per instance;
 *            `_`-prefixed methods are not callable
 *   KV       string values, prefix list, TTL expiry
 *   SIM API  the fields sim.ts reads, plus enable / disable / standby
 *
 * For full fidelity run the real stack locally: `telnyx-edge dev` in
 * edge/ingest (needs Docker), or deploy with `telnyx-edge ship`.
 */
import { type DeviceActorApi, type DeviceNamespaceLike } from "../shared/src/actor-contract";
import { type KvLike } from "../shared/src/registry";
import { type SimApi } from "../shared/src/sim";

/**
 * The platform's actor codec refuses to encode a value whose object graph
 * contains a repeated reference — a shared subgraph just as much as a true
 * cycle — and reports it as "cannot encode circular reference" with the path
 * (CodecError), where JSON would have coped silently. structuredClone, used
 * below for the by-value crossing, preserves shared references without a
 * word, so without this check the fake happily passes code the platform
 * rejects. (Bitten on the first deploy: Device.snapshot returned
 * summary.latest and window[last] as one object, and every fleet-api device
 * read answered 500.)
 */
export function assertCodecEncodable(value: unknown): void {
  const seen = new Set<object>();
  const walk = (v: unknown, path: string): void => {
    if (typeof v !== "object" || v === null) return;
    if (seen.has(v)) {
      const err = new Error(`failed to encode: cannot encode circular reference at ${path}`);
      err.name = "CodecError";
      throw err;
    }
    seen.add(v);
    if (Array.isArray(v)) {
      v.forEach((item, i) => walk(item, `${path}[${i}]`));
    } else {
      for (const [k, item] of Object.entries(v)) walk(item, `${path}.${k}`);
    }
  };
  walk(value, "");
}

// ---------------------------------------------------------------------------
// Actor runtime
// ---------------------------------------------------------------------------

interface FakeInstance {
  committed: Map<string, unknown>;
  alarmAt: number | null;
  queue: Promise<unknown>;
  actor: Record<string, unknown> | null;
}

// `any` because the real constructor takes the platform's ActorContext, which this fake only imitates.
type ActorClass = new (ctx: any, env: any) => object;

export class FakeActorRuntime {
  private instances = new Map<string, FakeInstance>();
  private timer: ReturnType<typeof setInterval> | null = null;

  constructor(
    private readonly actorClass: ActorClass,
    private readonly now: () => number = Date.now,
  ) {}

  private instance(name: string): FakeInstance {
    let inst = this.instances.get(name);
    if (!inst) {
      inst = { committed: new Map(), alarmAt: null, queue: Promise.resolve(), actor: null };
      this.instances.set(name, inst);
    }
    return inst;
  }

  /** Run one turn: serialised per instance, writes committed only on success. */
  private turn<T>(name: string, run: (actor: Record<string, unknown>) => Promise<T>): Promise<T> {
    const inst = this.instance(name);
    const result = inst.queue.then(async () => {
      const pending = new Map<string, unknown>();
      const deleted = new Set<string>();
      let cleared = false;
      let alarm: { at: number | null } | null = null;

      const storage = {
        get: async (key: string) => {
          if (pending.has(key)) return structuredClone(pending.get(key));
          if (cleared || deleted.has(key)) return undefined;
          return structuredClone(inst.committed.get(key));
        },
        put: async (key: string, value: unknown) => {
          pending.set(key, structuredClone(value));
          deleted.delete(key);
        },
        delete: async (key: string) => {
          const existed = pending.has(key) || (!cleared && !deleted.has(key) && inst.committed.has(key));
          pending.delete(key);
          deleted.add(key);
          return existed;
        },
        deleteAll: async () => {
          pending.clear();
          deleted.clear();
          cleared = true;
        },
        setAlarm: async (when: number) => {
          alarm = { at: when };
        },
        getAlarm: async () => (alarm ? alarm.at : inst.alarmAt),
        deleteAlarm: async () => {
          alarm = { at: null };
        },
      };
      const ctx = { id: name, storage, setAlarm: storage.setAlarm };
      // A fresh object per turn: nothing kept on `this` survives, exactly the
      // discipline the platform demands (only persisted state is real).
      const actor = new this.actorClass(ctx, {}) as Record<string, unknown>;

      const value = await run(actor); // a throw here skips the commit below
      if (cleared) inst.committed.clear();
      for (const key of deleted) inst.committed.delete(key);
      for (const [key, v] of pending) inst.committed.set(key, v);
      if (alarm) inst.alarmAt = (alarm as { at: number | null }).at;
      return value;
    });
    inst.queue = result.catch(() => {});
    return result;
  }

  namespace(): DeviceNamespaceLike {
    return {
      idFromName: (name: string) =>
        new Proxy(
          {},
          {
            get: (_target, method) => {
              if (typeof method !== "string" || method === "then") return undefined;
              return (...args: unknown[]) => {
                if (method.startsWith("_")) {
                  const err = new Error(`method '${method}' is private`);
                  err.name = "ActorPrivateMethodError";
                  return Promise.reject(err);
                }
                return this.turn(name, async (actor) => {
                  const fn = actor[method];
                  if (typeof fn !== "function") {
                    const err = new Error(`no method '${method}'`);
                    err.name = "ActorUnknownMethodError";
                    throw err;
                  }
                  assertCodecEncodable(args);
                  const out = await (fn as (...a: unknown[]) => unknown).apply(actor, structuredClone(args));
                  assertCodecEncodable(out);
                  return structuredClone(out);
                });
              };
            },
          },
        ) as DeviceActorApi,
    };
  }

  /** Fire every alarm that is due. Returns how many fired. */
  async fireDueAlarms(): Promise<number> {
    let fired = 0;
    for (const [name, inst] of this.instances) {
      if (inst.alarmAt === null || inst.alarmAt > this.now()) continue;
      inst.alarmAt = null; // one-shot; the handler re-arms if it wants another
      fired += 1;
      await this.turn(name, async (actor) => {
        await (actor.alarm as (info: unknown) => Promise<void>).call(actor, { retryCount: 0, isRetry: false });
      }).catch(() => {});
    }
    return fired;
  }

  alarmAt(name: string): number | null {
    return this.instances.get(name)?.alarmAt ?? null;
  }

  /** Poll for due alarms, as the platform's scheduler would. */
  start(intervalMs = 500): void {
    this.timer ??= setInterval(() => void this.fireDueAlarms(), intervalMs);
    this.timer.unref?.();
  }

  stop(): void {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
  }
}

// ---------------------------------------------------------------------------
// KV
// ---------------------------------------------------------------------------

export class FakeKv implements KvLike {
  private data = new Map<string, { value: string; expires: number | null }>();
  reads = 0;
  writes = 0;
  /** Set to make every read throw, as during a KV outage. */
  failReads = false;

  constructor(private readonly now: () => number = Date.now) {}

  private live(key: string): string | null {
    const e = this.data.get(key);
    if (!e) return null;
    if (e.expires !== null && e.expires <= this.now()) {
      this.data.delete(key);
      return null;
    }
    return e.value;
  }

  async get(key: string): Promise<string | null> {
    this.reads += 1;
    if (this.failReads) throw new Error("KV unavailable");
    return this.live(key);
  }

  async put(key: string, value: string, options?: { expirationTtl?: number }): Promise<void> {
    if (!/^[A-Za-z0-9\-_/=.]{1,256}$/.test(key)) throw new Error(`KV put: invalid key '${key}'`);
    this.writes += 1;
    const ttl = Math.floor(options?.expirationTtl ?? 0);
    this.data.set(key, { value, expires: ttl >= 1 ? this.now() + ttl * 1000 : null });
  }

  async delete(key: string): Promise<void> {
    this.data.delete(key);
  }

  async list(options?: { prefix?: string; limit?: number; cursor?: string }) {
    const prefix = options?.prefix ?? "";
    const keys = [...this.data.keys()]
      .filter((k) => k.startsWith(prefix) && this.live(k) !== null)
      .sort()
      .map((name) => ({ name }));
    return { keys, list_complete: true };
  }
}

// ---------------------------------------------------------------------------
// Wireless API
// ---------------------------------------------------------------------------

export interface FakeSim {
  id: string;
  status: string;
  live_data_session: "connected" | "disconnected" | "unknown";
  consumed_mb: number;
  limit_mb: number | null;
}

export class FakeSimApi implements SimApi {
  sims = new Map<string, FakeSim>();
  calls = 0;
  failNext = false;

  add(sim: FakeSim): FakeSim {
    this.sims.set(sim.id, sim);
    return sim;
  }

  private need(id: string): FakeSim {
    const sim = this.sims.get(id);
    if (!sim) throw new Error("404 Resource not found");
    return sim;
  }

  async getSim(id: string): Promise<unknown> {
    this.calls += 1;
    if (this.failNext) {
      this.failNext = false;
      throw new Error("503 Service Unavailable");
    }
    const sim = this.need(id);
    const exceeded = sim.limit_mb !== null && sim.consumed_mb >= sim.limit_mb;
    return {
      data: {
        id: sim.id,
        record_type: "sim_card",
        type: "esim",
        iccid: `8931041010${sim.id.replace(/[^0-9]/g, "").padEnd(10, "0").slice(0, 10)}`,
        status: { value: exceeded && sim.status === "enabled" ? "data_limit_exceeded" : sim.status },
        live_data_session: sim.status === "enabled" && !exceeded ? sim.live_data_session : "disconnected",
        current_billing_period_consumed_data: { amount: sim.consumed_mb.toFixed(3), unit: "MB" },
        ...(sim.limit_mb !== null ? { data_limit: { amount: String(sim.limit_mb), unit: "MB" } } : {}),
        sim_card_group_id: "00000000-0000-4000-8000-00000000g001",
        current_mcc: "310",
        current_mnc: "260",
      },
    };
  }

  async getGroup(): Promise<unknown> {
    return { data: { id: "00000000-0000-4000-8000-00000000g001", data_limit: { amount: "100", unit: "MB" } } };
  }

  async enable(id: string): Promise<unknown> {
    this.need(id).status = "enabled";
    return { data: { status: { value: "in-progress" } } };
  }

  async disable(id: string): Promise<unknown> {
    this.need(id).status = "disabled";
    return { data: { status: { value: "in-progress" } } };
  }

  async setStandby(id: string): Promise<unknown> {
    this.need(id).status = "standby";
    return { data: { status: { value: "in-progress" } } };
  }

  /** Shaped like GET /v2/sim_cards/{id}/wireless_connectivity_logs: newest first, identifiers included. */
  async listConnectivityLogs(id: string, limit: number): Promise<unknown> {
    const sim = this.need(id);
    const base = {
      record_type: "wireless_connectivity_log",
      sim_card_id: sim.id,
      imsi: "310260000000001",
      imei: "350000000000001",
      mobile_country_code: "310",
      mobile_network_code: "260",
      radio_access_technology: "LTE",
      apn: "data00.telnyx",
      cell_id: "310-260-12345-678",
    };
    const data = [
      { ...base, id: 2, log_type: "data", state: sim.live_data_session === "connected" ? "start" : "stop", ipv4: "100.64.0.7", created_at: "2026-01-01T00:00:05Z", last_seen: "2026-01-01T00:10:00Z", start_time: "2026-01-01T00:00:05Z" },
      { ...base, id: 1, log_type: "registration", state: "location_update", created_at: "2026-01-01T00:00:00Z", last_seen: "2026-01-01T00:00:00Z" },
    ];
    return { data: data.slice(0, limit), meta: { total_results: data.length } };
  }
}
