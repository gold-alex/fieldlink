import { Device } from "../ingest/src/device-actor";
import { FakeActorRuntime, FakeKv, FakeSimApi } from "../local/fakes";
import { type ApiDeps, handleApi, resetCanaryCache } from "../shared/src/api-handler";
import { authHeader, deriveDeviceSecret } from "../shared/src/auth";
import { type IngestDeps, handleIngest } from "../shared/src/ingest-handler";
import { type LogFields, type LogLevel } from "../shared/src/log";
import { type MqttUpgradeDeps } from "../shared/src/mqtt-upgrade";
import { type Reading } from "../shared/src/protocol";
import { Registry } from "../shared/src/registry";

export const MASTER = "unit-test-master-key-0123456789abcdef0123";
export const ADMIN = "unit-test-admin-token";
export const SIM_ID = "11111111-2222-4333-8444-555555555555";
export const T0 = 1_765_152_000_000; // 2025-12-08T00:00:00Z

export interface LogLine extends LogFields {
  level: LogLevel;
  evt: string;
}

export interface StackOptions {
  /**
   * Give the actor the KV binding as `this.env.FLEET_KV`. Off by default: the
   * platform documents `this.env` but not that a KV binding resolves there,
   * so the MQTT tests run both ways.
   */
  actorKv?: boolean;
  /** A Device subclass, for tests that need the actor to misbehave. */
  actorClass?: typeof Device;
}

/** Both functions wired to one set of fakes, with a controllable clock. */
export function makeStack(options: StackOptions = {}) {
  let now = T0;
  const clock = {
    now: () => now,
    set: (t: number) => {
      now = t;
    },
    advance: (ms: number) => {
      now += ms;
    },
  };
  const logs: LogLine[] = [];
  const log = (level: LogLevel, evt: string, fields: LogFields = {}) => {
    logs.push({ level, evt, ...fields });
  };
  const kv = new FakeKv(clock.now);
  const actors = new FakeActorRuntime(
    options.actorClass ?? Device,
    clock.now,
    options.actorKv ? { FLEET_KV: kv } : {},
  );
  const sims = new FakeSimApi();
  /** Master keys by key id. Tests add or remove entries to model a rotation or a missing secret. */
  const masters: Record<string, string> = { k1: MASTER };
  const masterKey = (kid: string) => masters[kid];

  const ingestDeps: IngestDeps = {
    devices: actors.namespace(),
    registry: new Registry(kv, clock.now),
    masterKey,
    now: clock.now,
    log,
  };
  /** The MQTT front door shares the ingest function's registry (and so its cache), as deployed. */
  const mqttDeps: MqttUpgradeDeps = {
    devices: actors.namespace(),
    registry: ingestDeps.registry,
    masterKey,
    now: clock.now,
    log,
  };
  const apiDeps: ApiDeps = {
    devices: actors.namespace(),
    // A separate Registry instance, as in production: each function has its own cache.
    registry: new Registry(kv, clock.now),
    simApi: sims,
    masterKey,
    adminToken: ADMIN,
    ingestUrl: "https://ingest.test",
    defaultKid: "k1",
    // The canary goes "over the network" straight into the ingest handler.
    fetch: ((input: string | URL | Request, init?: RequestInit) =>
      handleIngest(new Request(input, init), ingestDeps)) as typeof fetch,
    now: clock.now,
    log,
  };
  resetCanaryCache();

  const api = (method: string, path: string, body?: unknown, token: string | null = ADMIN) =>
    handleApi(
      new Request(`https://api.test${path}`, {
        method,
        headers: {
          ...(token ? { authorization: `Bearer ${token}` } : {}),
          "content-type": "application/json",
        },
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
      }),
      apiDeps,
    );

  const provision = async (deviceId: string, simCardId: string | null = SIM_ID): Promise<string> => {
    const res = await api("POST", `/v1/devices/${deviceId}/provision`, { sim_card_id: simCardId });
    if (res.status !== 200) throw new Error(`provision failed: ${res.status}`);
    return ((await res.json()) as { secret: string }).secret;
  };

  /** Send a raw body as a device. `secret` signs it; headers can be overridden. */
  const post = (
    deviceId: string,
    secret: string,
    body: string,
    opts: { authorization?: string | null; method?: string; headers?: Record<string, string> } = {},
  ) => {
    const authorization =
      opts.authorization === undefined ? authHeader(secret, deviceId, "k1", body) : opts.authorization;
    return handleIngest(
      new Request("https://ingest.test/v1/telemetry", {
        method: opts.method ?? "POST",
        headers: {
          "content-type": "application/json",
          ...(authorization ? { authorization } : {}),
          ...opts.headers,
        },
        ...((opts.method ?? "POST") === "POST" ? { body } : {}),
      }),
      ingestDeps,
    );
  };

  /** Send readings as a device, with sent_ts = now. */
  const send = (
    deviceId: string,
    secret: string,
    readings: Reading[],
    extra: Record<string, unknown> = {},
  ) =>
    post(
      deviceId,
      secret,
      JSON.stringify({ v: 1, device_id: deviceId, sent_ts: clock.now(), readings, ...extra }),
    );

  return { clock, logs, actors, kv, sims, masters, ingestDeps, mqttDeps, apiDeps, api, provision, post, send };
}

export function reading(seq: number, ts: number, over: Partial<Reading> = {}): Reading {
  return { seq, ts, temp_c: 21, on_mains: true, ...over };
}

export const secretFor = (deviceId: string, keyGen = 1) => deriveDeviceSecret(MASTER, deviceId, keyGen);
