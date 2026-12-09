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
 *            `_`-prefixed methods are not callable; a WebSocket upgrade passed
 *            to a stub's fetch is handed to `webSocket(ws, req)`, each frame is
 *            a turn of its own, and a frame sent from a handler leaves at once
 *            (it is not held for the turn's commit)
 *   KV       string values, prefix list, TTL expiry
 *   SIM API  the fields sim.ts reads, plus enable / disable / standby
 *
 * For full fidelity run the real stack locally: `telnyx-edge dev` in
 * edge/ingest (needs Docker), or deploy with `telnyx-edge ship`.
 */
import {
  type DeviceActorApi,
  type DeviceNamespaceLike,
  type DeviceSocketNamespaceLike,
} from "../shared/src/actor-contract";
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

interface TurnStorage {
  get(key: string): Promise<unknown>;
  put(key: string, value: unknown): Promise<void>;
  delete(key: string): Promise<boolean>;
  deleteAll(): Promise<void>;
  setAlarm(when: number): Promise<void>;
  getAlarm(): Promise<number | null>;
  deleteAlarm(): Promise<void>;
}

interface FakeInstance {
  committed: Map<string, unknown>;
  alarmAt: number | null;
  queue: Promise<unknown>;
  /** The storage view of the turn in progress; null between turns. */
  storage: TurnStorage | null;
  /** The actor object, kept only while it holds a socket. */
  resident: Record<string, unknown> | null;
  sockets: Set<FakeActorSocket>;
}

// `any` because the real constructor takes the platform's ActorContext, which this fake only imitates.
type ActorClass = new (ctx: any, env: any) => object;

/** The platform's inbound frame limit; a larger frame closes the socket with 1009. */
export const WS_MAX_FRAME_BYTES = 1024 * 1024;

/** Whatever carries the bytes to the client: a real `ws` socket in the dev server, a recorder in tests. */
export interface SocketCarrier {
  send(data: Uint8Array | string): void;
  close(code: number, reason: string): void;
}

/** The client's side of an accepted fake socket: push what the client did. */
export interface SocketFeed {
  message(data: Uint8Array | string, isBinary: boolean): void;
  /** The client closed, or the transport dropped (1006). */
  closed(code: number, reason: string): void;
  /** Resolves when every event pushed so far has been handled. */
  idle(): Promise<void>;
}

type Listener = (...args: any[]) => unknown;

/**
 * The socket object an actor's `webSocket(ws, req)` receives: the part of the
 * Node `ws` API the platform documents (`on`, `send`, `close`, `readyState`,
 * `protocol`). `send` goes out at once, during the turn, exactly as on the
 * platform: it is not held back for the turn's commit.
 */
export class FakeActorSocket {
  readonly OPEN = 1;
  readyState = 1;
  bufferedAmount = 0;
  private listeners = new Map<string, Listener[]>();

  constructor(
    readonly protocol: string,
    private readonly carrier: SocketCarrier,
    private readonly onClosing: (sock: FakeActorSocket, code: number) => void,
  ) {}

  on(event: string, listener: Listener): this {
    const list = this.listeners.get(event) ?? [];
    list.push(listener);
    this.listeners.set(event, list);
    return this;
  }

  send(data: Uint8Array | string): void {
    if (this.readyState !== 1) throw new Error("WebSocket is not open: readyState " + this.readyState);
    this.carrier.send(typeof data === "string" ? data : Uint8Array.from(data));
  }

  close(code = 1005, reason = ""): void {
    if (this.readyState !== 1) return;
    this.readyState = 2;
    this.carrier.close(code, reason);
    this.onClosing(this, code);
  }

  /** Run every listener for an event, in order, awaiting each. Runtime use only. */
  async emit(event: string, ...args: unknown[]): Promise<void> {
    for (const listener of this.listeners.get(event) ?? []) await listener(...args);
  }
}

/**
 * What a stub's `fetch` resolves to for a WebSocket upgrade. Like the
 * platform's handoff object it is not a Response: the function must return it
 * untouched, and whoever serves the function (the dev server, a test) redeems
 * it with `accept`. A copy is not redeemable, and it can be redeemed once.
 */
export class FakeWsHandoff {
  constructor(private readonly open: (carrier: SocketCarrier, protocol: string) => SocketFeed) {
    Object.freeze(this);
  }

  accept(carrier: SocketCarrier, protocol: string): SocketFeed {
    if (handoffsTaken.has(this)) throw new Error("this WebSocket handoff was already redeemed");
    handoffsTaken.add(this);
    return this.open(carrier, protocol);
  }
}
const handoffsTaken = new WeakSet<FakeWsHandoff>();

/** Headers that describe the hop, not the application: the actor never sees them. */
const HANDSHAKE_HEADERS = new Set([
  "host",
  "connection",
  "keep-alive",
  "proxy-connection",
  "upgrade",
  "transfer-encoding",
  "te",
  "trailer",
  "sec-websocket-key",
  "sec-websocket-version",
  "sec-websocket-extensions",
  "sec-websocket-protocol",
  "sec-websocket-accept",
]);

export class FakeActorRuntime {
  private instances = new Map<string, FakeInstance>();
  private timer: ReturnType<typeof setInterval> | null = null;

  /**
   * @param env what the actor receives as `this.env`. Pass `{ FLEET_KV: kv }`
   *   to model a runtime that resolves the function's KV binding inside
   *   actors, or leave it empty to model one that does not.
   */
  constructor(
    private readonly actorClass: ActorClass,
    private readonly now: () => number = Date.now,
    private readonly env: Record<string, unknown> = {},
  ) {}

  private instance(name: string): FakeInstance {
    let inst = this.instances.get(name);
    if (!inst) {
      inst = {
        committed: new Map(),
        alarmAt: null,
        queue: Promise.resolve(),
        storage: null,
        resident: null,
        sockets: new Set(),
      };
      this.instances.set(name, inst);
    }
    return inst;
  }

  private construct(name: string, inst: FakeInstance): Record<string, unknown> {
    // Storage only exists inside a turn. An actor that touches it from a
    // timer or a callback that outlived its handler finds out here.
    const turnStorage = (): TurnStorage => {
      if (!inst.storage) throw new Error("actor storage used outside a turn");
      return inst.storage;
    };
    const storage: TurnStorage = {
      get: (key) => turnStorage().get(key),
      put: (key, value) => turnStorage().put(key, value),
      delete: (key) => turnStorage().delete(key),
      deleteAll: () => turnStorage().deleteAll(),
      setAlarm: (when) => turnStorage().setAlarm(when),
      getAlarm: () => turnStorage().getAlarm(),
      deleteAlarm: () => turnStorage().deleteAlarm(),
    };
    const open = () => [...inst.sockets].filter((sock) => sock.readyState === 1);
    const ctx = {
      id: name,
      storage,
      setAlarm: storage.setAlarm,
      count: () => open().length,
      sockets: () => open(),
      broadcast: (data: Uint8Array | string) => {
        const targets = open();
        for (const sock of targets) sock.send(data);
        return targets.length;
      },
    };
    return new this.actorClass(ctx, this.env) as Record<string, unknown>;
  }

  /** Run one turn: serialised per instance, writes committed only on success. */
  private turn<T>(name: string, run: (actor: Record<string, unknown>) => Promise<T>): Promise<T> {
    const inst = this.instance(name);
    const result = inst.queue.then(async () => {
      const pending = new Map<string, unknown>();
      const deleted = new Set<string>();
      let cleared = false;
      let alarm: { at: number | null } | null = null;

      inst.storage = {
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
      // A fresh object per turn, so nothing kept on `this` survives: exactly
      // the discipline the platform demands (only persisted state is real).
      // The one exception is the platform's own: an instance holding a socket
      // stays in memory for as long as the socket is open.
      const actor = inst.resident ?? this.construct(name, inst);

      try {
        const value = await run(actor); // a throw here skips the commit below
        if (cleared) inst.committed.clear();
        for (const key of deleted) inst.committed.delete(key);
        for (const [key, v] of pending) inst.committed.set(key, v);
        if (alarm) inst.alarmAt = (alarm as { at: number | null }).at;
        return value;
      } finally {
        inst.storage = null;
      }
    });
    inst.queue = result.catch(() => {});
    return result;
  }

  /**
   * Hand a WebSocket to the actor, as the platform does once the function has
   * returned a stub's `fetch` result for an upgrade. Reproduced because the
   * MQTT path depends on it: `webSocket(ws, req)` runs once; each frame, and
   * the close, is then its own turn, serialised with RPC calls and the alarm;
   * a message handler that throws commits nothing and closes the socket with
   * 1011; a frame over 1 MiB closes it with 1009; the instance stays resident
   * while a socket is open. Not reproduced: the 256-event queue limit, the
   * one-hour duration budget, the cross-site hop.
   */
  private openSocket(name: string, req: Request, carrier: SocketCarrier, protocol: string): SocketFeed {
    const inst = this.instance(name);
    let last: Promise<unknown> = Promise.resolve();
    const track = (p: Promise<unknown>) => {
      last = p.catch(() => {});
    };
    const teardown = (sock: FakeActorSocket, code: number) => {
      track(
        this.turn(name, async () => {
          sock.readyState = 3;
          inst.sockets.delete(sock);
          await sock.emit("close", code, Buffer.alloc(0));
        }).finally(() => {
          // After the last socket's close handler the instance is ordinary again: evictable.
          if (inst.sockets.size === 0) inst.resident = null;
        }),
      );
    };
    const sock = new FakeActorSocket(protocol, carrier, teardown);
    inst.resident ??= this.construct(name, inst);
    inst.sockets.add(sock);

    track(
      this.turn(name, async (actor) => {
        const handler = actor.webSocket;
        if (typeof handler !== "function") {
          sock.close(1011, "actor has no webSocket handler");
          return;
        }
        await (handler as (ws: unknown, req: Request) => unknown).call(actor, sock, req);
      }).catch(() => sock.close(1011, "webSocket handler threw")),
    );

    return {
      message: (data, isBinary) => {
        const bytes = typeof data === "string" ? Buffer.from(data, "utf8") : Buffer.from(data);
        if (bytes.length > WS_MAX_FRAME_BYTES) {
          sock.close(1009, "frame exceeds 1 MiB");
          return;
        }
        track(
          this.turn(name, async () => {
            if (sock.readyState !== 1) return; // closed while this frame was queued
            await sock.emit("message", bytes, isBinary);
          }).catch(() => sock.close(1011, "message handler threw")),
        );
      },
      closed: (code) => {
        if (sock.readyState === 3) return;
        const wasOpen = sock.readyState === 1;
        sock.readyState = 2;
        if (wasOpen) teardown(sock, code);
      },
      idle: async () => {
        // Handling an event can queue another (a close from inside a handler).
        for (let seen: unknown = null; seen !== last; ) {
          seen = last;
          await last;
        }
      },
    };
  }

  /** `stub.fetch(req)`: an upgrade resolves to a handoff, anything else runs the actor's fetch(). */
  private fetchStub(name: string, req: Request): Promise<Response> {
    if (req.headers.get("upgrade")?.toLowerCase() === "websocket") {
      const headers = new Headers();
      req.headers.forEach((value, key) => {
        if (!HANDSHAKE_HEADERS.has(key) && !key.startsWith("x-tlnx-")) headers.set(key, value);
      });
      const forwarded = new Request(req.url, { method: req.method, headers });
      const handoff = new FakeWsHandoff((carrier, protocol) => this.openSocket(name, forwarded, carrier, protocol));
      return Promise.resolve(handoff as unknown as Response);
    }
    return this.turn(name, async (actor) => {
      const handler = actor.fetch;
      if (typeof handler !== "function") return new Response("Not Found", { status: 404 });
      return (await (handler as (r: Request) => unknown).call(actor, req)) as Response;
    });
  }

  namespace(): DeviceSocketNamespaceLike {
    return {
      idFromName: (name: string) =>
        new Proxy(
          {},
          {
            get: (_target, method) => {
              if (typeof method !== "string" || method === "then") return undefined;
              if (method === "fetch") return (req: Request) => this.fetchStub(name, req);
              return (...args: unknown[]) => {
                if (method.startsWith("_") || method === "webSocket") {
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
        ) as DeviceActorApi & { fetch(req: Request): Promise<Response> },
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

  /** Open sockets on one instance; exposed for tests. */
  socketCount(name: string): number {
    return [...(this.instances.get(name)?.sockets ?? [])].filter((sock) => sock.readyState === 1).length;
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
        // Standby keeps its session: seen on the real SIM, where only `disabled` cut one.
        live_data_session:
          (sim.status === "enabled" || sim.status === "standby") && !exceeded ? sim.live_data_session : "disconnected",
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
