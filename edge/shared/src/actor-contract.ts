/**
 * The Device actor's RPC surface, as types only.
 *
 * Both functions import this file. telemetry-ingest also imports the class
 * (it owns the actor type); fleet-api must not, or its bundle would ship a
 * second copy of the class and stop being a reference binding. Keeping the
 * contract here, with no runtime code, is what makes that easy to get right.
 */
import { type FleetConfig } from "./config";
import {
  type AlertName,
  type DeviceEvent,
  type DeviceSummary,
  type EnvelopeInput,
  type ReadingResult,
  type WindowEntry,
} from "./device-state";

export const ACTOR_TYPE = "Device";
export const MAX_EVENTS = 50;
export const MAX_COMMANDS = 20;
/** An unacknowledged command is re-sent after this long. */
export const COMMAND_REDELIVER_MS = 30_000;
export const COMMAND_MAX_DELIVERIES = 10;

export type CommandArgs = Record<string, string | number | boolean>;

/** What goes down to the device in an ingest response. */
export interface Command {
  id: string;
  name: string;
  args: CommandArgs;
}

export interface CommandRecord extends Command {
  queued_ms: number;
  delivered_ms: number | null;
  deliveries: number;
  acked_ms: number | null;
}

export interface IngestCall {
  input: EnvelopeInput;
  acks: string[];
  config: FleetConfig;
}

export interface IngestReply {
  results: ReadingResult[];
  counts: { accepted: number; late: number; duplicate: number; stale_epoch: number; seq_jump: number };
  /** The epoch the actor is tracking after this call, so a device behind it can catch up. */
  epoch: number;
  alerts_active: AlertName[];
  commands: Command[];
}

export interface DeviceSnapshot {
  /** false when no request has ever reached this actor instance. */
  exists: boolean;
  summary: DeviceSummary;
  window: WindowEntry[];
  events: DeviceEvent[];
  commands: CommandRecord[];
  /** Milliseconds of silence after which the watchdog fires; null when disarmed. */
  watchdog_ms: number | null;
}

/** Methods callable on a Device stub. */
export interface DeviceActorApi {
  ingest(call: IngestCall): Promise<IngestReply>;
  noteRejected(reason: string, recvMs: number): Promise<void>;
  snapshot(nowMs?: number): Promise<DeviceSnapshot>;
  enqueueCommand(name: string, args: CommandArgs, nowMs?: number): Promise<CommandRecord>;
  /**
   * Decommission. `retiredKeyGen` is the key generation of the registry entry
   * being deleted, when there was one: the actor remembers it, so that a
   * connection authenticated with that generation or an older one (from a
   * cache that has not noticed the delete yet) is refused afterwards.
   */
  wipe(retiredKeyGen?: number): Promise<void>;
}

/** The shape of env.<BINDING> for the Device actor in either function. */
export interface DeviceNamespaceLike {
  idFromName(name: string): DeviceActorApi;
}

/**
 * The same binding as telemetry-ingest uses it for the MQTT path: a stub also
 * has `fetch`, and a WebSocket upgrade passed to it is handed to the actor's
 * `webSocket()` handler.
 *
 * What `fetch` resolves to for an upgrade is NOT a Response, whatever the
 * platform's type says: it is an opaque handoff object that the platform
 * recognises by identity when the function returns it. Return it untouched.
 * Do not read it, wrap it, clone it or log it.
 */
export interface DeviceSocketNamespaceLike {
  idFromName(name: string): DeviceActorApi & { fetch(req: Request): Promise<Response> };
}

export const COMMAND_NAME_RE = /^[a-z][a-z0-9_]{0,31}$/;

export function commandArgsError(args: unknown): string | null {
  if (typeof args !== "object" || args === null || Array.isArray(args)) {
    return "args must be an object";
  }
  for (const [k, v] of Object.entries(args)) {
    if (!/^[a-z][a-z0-9_]{0,31}$/.test(k)) return `invalid arg name '${k}'`;
    if (!["string", "number", "boolean"].includes(typeof v)) return `arg '${k}' must be a scalar`;
    if (typeof v === "number" && !Number.isFinite(v)) return `arg '${k}' must be finite`;
  }
  if (JSON.stringify(args).length > 256) return "args too large (256 bytes max)";
  return null;
}
