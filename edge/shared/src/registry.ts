/**
 * Everything this system keeps in Telnyx KV, behind one small class.
 *
 *   device/<device_id>   registry: device -> sim_card_id, enabled flag, key generation
 *   config/fleet         alert thresholds and feature flags (see config.ts)
 *   sim/<sim_card_id>    short-TTL cache of SIM status from the Wireless API
 *
 * KV is the right primitive for all three because each is read far more often
 * than written, is small, tolerates last-write-wins, and has to be changeable
 * by an operator without a deploy. None of it is read-modify-write under
 * concurrency — that kind of state belongs to the Device actor.
 *
 * Reads on the ingest path go through a per-container cache so a device
 * reporting every few seconds costs one KV read per TTL, not one per request.
 * The price is that disabling a device or changing a threshold takes up to
 * the TTL to reach every container, which is the trade this file makes
 * explicit in REGISTRY_CACHE_TTL_MS / CONFIG_CACHE_TTL_MS.
 */
import { CONFIG_KEY, DEFAULT_CONFIG, type FleetConfig, parseConfig } from "./config";
import { DEVICE_ID_RE } from "./protocol";
import { type SimSnapshot } from "./sim";

export const REGISTRY_CACHE_TTL_MS = 30_000;
export const REGISTRY_NEGATIVE_TTL_MS = 5_000;
/** How long past its expiry a known device's entry may still be used while KV cannot be read. */
export const REGISTRY_STALE_IF_ERROR_MS = 10 * 60_000;
/** Most entries kept per container, positive and negative together. */
export const REGISTRY_CACHE_MAX = 5_000;
export const CONFIG_CACHE_TTL_MS = 15_000;
export const SIM_CACHE_TTL_S = 60;

/** The subset of the KV binding this code uses (matches KvNamespace). */
export interface KvLike {
  get(key: string): Promise<string | null>;
  put(key: string, value: string, options?: { expirationTtl?: number }): Promise<void>;
  delete(key: string): Promise<void>;
  list(options?: {
    prefix?: string;
    limit?: number;
    cursor?: string;
  }): Promise<{ keys: { name: string }[]; list_complete: boolean; cursor?: string }>;
}

export interface DeviceRecord {
  device_id: string;
  /** Telnyx SIM card id for the SIM this device's traffic rides on. */
  sim_card_id: string | null;
  /** false = reject this device's requests (kill switch, no redeploy). */
  enabled: boolean;
  /** Which master key this device's secret was derived from. */
  kid: string;
  /** Bumping this invalidates the device's current secret. */
  key_gen: number;
  label?: string;
  created_ms: number;
  updated_ms: number;
}

interface CacheEntry<T> {
  value: T;
  expires: number;
}

const deviceKey = (id: string) => `device/${id}`;
const simKey = (simCardId: string) => `sim/${simCardId}`;
/** Not under "device/": listing devices must not return retired ids. */
const tombKey = (id: string) => `retired/${id}`;

export function parseDeviceRecord(raw: string | null): DeviceRecord | null {
  if (raw === null) return null;
  try {
    const o = JSON.parse(raw) as Partial<DeviceRecord>;
    if (
      typeof o.device_id !== "string" ||
      !DEVICE_ID_RE.test(o.device_id) ||
      typeof o.enabled !== "boolean" ||
      typeof o.kid !== "string" ||
      !Number.isInteger(o.key_gen)
    ) {
      return null;
    }
    return {
      device_id: o.device_id,
      sim_card_id: typeof o.sim_card_id === "string" && o.sim_card_id ? o.sim_card_id : null,
      enabled: o.enabled,
      kid: o.kid,
      key_gen: o.key_gen as number,
      ...(typeof o.label === "string" ? { label: o.label } : {}),
      created_ms: typeof o.created_ms === "number" ? o.created_ms : 0,
      updated_ms: typeof o.updated_ms === "number" ? o.updated_ms : 0,
    };
  } catch {
    return null;
  }
}

export class Registry {
  private devices = new Map<string, CacheEntry<DeviceRecord | null>>();
  private config: CacheEntry<{ config: FleetConfig; problems: string[] }> | null = null;

  constructor(
    private readonly kv: KvLike,
    private readonly now: () => number = Date.now,
  ) {}

  /** Cached lookup for the ingest hot path. */
  async getDevice(deviceId: string): Promise<DeviceRecord | null> {
    const hit = this.devices.get(deviceId);
    const now = this.now();
    if (hit && hit.expires > now) return hit.value;
    let raw: string | null;
    try {
      raw = await this.kv.get(deviceKey(deviceId));
    } catch (err) {
      // KV is briefly unreachable. A device we authenticated a moment ago is
      // better served from the expired entry than turned away, but only for a
      // bounded time: past it, a key rotated or a device disabled during the
      // outage would still be honoured. A device we know nothing about cannot
      // be authenticated at all, so the error propagates.
      if (hit?.value && now - hit.expires < REGISTRY_STALE_IF_ERROR_MS) return hit.value;
      throw err;
    }
    const record = parseDeviceRecord(raw);
    this.devices.delete(deviceId); // re-insert at the end: the Map doubles as an age order
    this.devices.set(deviceId, {
      value: record,
      expires: now + (record ? REGISTRY_CACHE_TTL_MS : REGISTRY_NEGATIVE_TTL_MS),
    });
    this.evict(now);
    return record;
  }

  /**
   * Read a device past the cache, and cache the answer. For a caller that may
   * hold newer evidence than the cached entry: the Device actor, when a
   * connection the function authenticated disagrees with what is cached here.
   * Throws if KV cannot be read: an expired entry is no answer to "is the
   * cache wrong?".
   */
  async refreshDevice(deviceId: string): Promise<DeviceRecord | null> {
    this.devices.delete(deviceId);
    return this.getDevice(deviceId);
  }

  /** Keep the cache bounded: anyone can make it grow by asking for ids that do not exist. */
  private evict(now: number): void {
    if (this.devices.size <= REGISTRY_CACHE_MAX) return;
    for (const [id, entry] of this.devices) {
      if (entry.expires <= now) this.devices.delete(id);
    }
    for (const id of this.devices.keys()) {
      if (this.devices.size <= REGISTRY_CACHE_MAX) break;
      this.devices.delete(id);
    }
  }

  /** Entries held right now; exposed for tests. */
  get cachedDevices(): number {
    return this.devices.size;
  }

  /**
   * The highest key generation ever issued for a device id, kept after the
   * device is deleted. Without it, deleting and re-registering an id would
   * start again at generation 1 and hand out a secret that was revoked.
   */
  async keyGenFloor(deviceId: string): Promise<number> {
    const raw = await this.kv.get(tombKey(deviceId));
    const n = raw === null ? 0 : Number.parseInt(raw, 10);
    return Number.isInteger(n) && n > 0 ? n : 0;
  }

  async retireDevice(record: DeviceRecord): Promise<void> {
    const floor = Math.max(record.key_gen, await this.keyGenFloor(record.device_id));
    await this.kv.put(tombKey(record.device_id), String(floor));
    await this.deleteDevice(record.device_id);
  }

  /** Read the stored config with no cache, for read-modify-write on the admin path. */
  async readConfig(): Promise<{ config: FleetConfig; problems: string[] }> {
    return parseConfig(await this.kv.get(CONFIG_KEY));
  }

  /** Uncached read for admin paths, where staleness would be confusing. */
  async readDevice(deviceId: string): Promise<DeviceRecord | null> {
    return parseDeviceRecord(await this.kv.get(deviceKey(deviceId)));
  }

  async putDevice(record: DeviceRecord): Promise<void> {
    await this.kv.put(deviceKey(record.device_id), JSON.stringify(record));
    this.devices.delete(record.device_id);
  }

  async deleteDevice(deviceId: string): Promise<void> {
    await this.kv.delete(deviceKey(deviceId));
    this.devices.delete(deviceId);
  }

  async listDeviceIds(): Promise<string[]> {
    const ids: string[] = [];
    let cursor: string | undefined;
    do {
      const page = await this.kv.list({ prefix: "device/", limit: 1000, ...(cursor ? { cursor } : {}) });
      for (const k of page.keys) ids.push(k.name.slice("device/".length));
      cursor = page.list_complete ? undefined : page.cursor;
    } while (cursor);
    return ids.sort();
  }

  async getConfig(): Promise<{ config: FleetConfig; problems: string[] }> {
    const value = await this.tryGetConfig();
    if (value) return value;
    // Config is never worth failing a reading over: keep the last known
    // values, or the defaults, and say so in the log.
    const fallback = this.config?.value.config ?? DEFAULT_CONFIG;
    return { config: fallback, problems: ["config could not be read from KV; using last known values"] };
  }

  /**
   * The cached config, or a fresh read; null when KV cannot be read. For a
   * caller with a better fallback than the defaults: the Device actor on the
   * MQTT path was handed a copy at the handshake.
   */
  async tryGetConfig(): Promise<{ config: FleetConfig; problems: string[] } | null> {
    const now = this.now();
    if (this.config && this.config.expires > now) return this.config.value;
    let raw: string | null;
    try {
      raw = await this.kv.get(CONFIG_KEY);
    } catch {
      return null;
    }
    const value = parseConfig(raw);
    this.config = { value, expires: now + CONFIG_CACHE_TTL_MS };
    return value;
  }

  async putConfig(config: FleetConfig): Promise<void> {
    await this.kv.put(CONFIG_KEY, JSON.stringify(config));
    this.config = null;
  }

  async getCachedSim(simCardId: string): Promise<SimSnapshot | null> {
    const raw = await this.kv.get(simKey(simCardId));
    if (raw === null) return null;
    try {
      return JSON.parse(raw) as SimSnapshot;
    } catch {
      return null;
    }
  }

  async putCachedSim(snapshot: SimSnapshot): Promise<void> {
    await this.kv.put(simKey(snapshot.sim_card_id), JSON.stringify(snapshot), {
      expirationTtl: SIM_CACHE_TTL_S,
    });
  }

  async dropCachedSim(simCardId: string): Promise<void> {
    await this.kv.delete(simKey(simCardId));
  }
}
