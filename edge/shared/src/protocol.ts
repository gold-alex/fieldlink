/**
 * Telemetry wire protocol, v1.
 *
 * The JSON Schema in schema/telemetry.v1.schema.json is the source of truth.
 * This hand-written validator exists because it ships inside the ingest
 * function: no dependency, a few hundred bytes of bundle, and error messages
 * a firmware developer can act on. test/protocol.test.ts checks that it
 * agrees with the schema (via ajv) on every vector in schema/vectors/.
 */

export const SCHEMA_VERSION = 1;
export const MAX_BODY_BYTES = 64 * 1024;
export const MAX_READINGS_PER_ENVELOPE = 100;
export const MAX_ACKS = 32;
export const MAX_EPOCH = 4294967295;

export const DEVICE_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
export const COMMAND_ID_RE = /^[A-Za-z0-9_-]{1,40}$/;

export interface Reading {
  seq: number;
  ts: number;
  temp_c: number;
  on_mains?: boolean;
  humidity_pct?: number;
  pressure_hpa?: number;
  battery_pct?: number;
  current_ma?: number;
  voltage_mv?: number;
}

export interface Envelope {
  v: 1;
  device_id: string;
  epoch: number;
  sent_ts?: number;
  acks?: string[];
  readings: Reading[];
}

export interface RejectedReading {
  /** Index in the original `readings` array. */
  index: number;
  /** The seq the device claimed, when it was at least a usable integer. */
  seq: number | null;
  reason: string;
}

export type ParseResult =
  | { ok: true; envelope: Envelope; rejected: RejectedReading[] }
  | { ok: false; error: "malformed_json" | "schema"; details: string[] };

const ENVELOPE_KEYS = new Set(["v", "device_id", "epoch", "sent_ts", "acks", "readings"]);
const READING_KEYS = new Set([
  "seq",
  "ts",
  "temp_c",
  "on_mains",
  "humidity_pct",
  "pressure_hpa",
  "battery_pct",
  "current_ma",
  "voltage_mv",
]);

const NUMERIC_RANGES: Record<string, { min: number; max: number; required: boolean }> = {
  temp_c: { min: -90, max: 200, required: true },
  humidity_pct: { min: 0, max: 100, required: false },
  pressure_hpa: { min: 300, max: 1100, required: false },
  battery_pct: { min: 0, max: 100, required: false },
  current_ma: { min: -100000, max: 100000, required: false },
  voltage_mv: { min: 0, max: 1000000, required: false },
};

function isPlainObject(x: unknown): x is Record<string, unknown> {
  return typeof x === "object" && x !== null && !Array.isArray(x);
}

function isUint(x: unknown, max = Number.MAX_SAFE_INTEGER): x is number {
  return typeof x === "number" && Number.isInteger(x) && x >= 0 && x <= max;
}

/** Validate one reading. Returns the reason it is unusable, or null. */
export function readingError(r: unknown): string | null {
  if (!isPlainObject(r)) return "reading must be an object";
  for (const k of Object.keys(r)) {
    if (!READING_KEYS.has(k)) return `unknown field '${k}'`;
  }
  if (!isUint(r.seq)) return "seq must be a non-negative integer";
  if (!isUint(r.ts)) return "ts must be a non-negative integer (unix ms)";
  if (r.on_mains !== undefined && typeof r.on_mains !== "boolean") return "on_mains must be a boolean";
  for (const [name, range] of Object.entries(NUMERIC_RANGES)) {
    const v = r[name];
    if (v === undefined) {
      if (range.required) return `${name} is required`;
      continue;
    }
    if (typeof v !== "number" || !Number.isFinite(v)) return `${name} must be a number`;
    if (v < range.min || v > range.max) {
      return `${name} out of range [${range.min}, ${range.max}]`;
    }
  }
  return null;
}

/**
 * Parse and validate a request body.
 *
 * Envelope-level problems fail the whole request (the device cannot have meant
 * anything useful). Reading-level problems do not: one corrupt reading in a
 * 50-reading backlog must not block the 49 good ones, or a device coming out of
 * a dead zone retries the same poisoned batch forever. Bad readings come back
 * in `rejected` so the caller can report them per-seq.
 *
 * The "flat" single-reading form — reading fields at the top level, no
 * `readings` array — is accepted and normalised, so the simplest possible
 * device (`{"v":1,"device_id":"d1","seq":1,...}`) is still a valid client.
 */
export function parseEnvelope(body: string): ParseResult {
  let raw: unknown;
  try {
    raw = JSON.parse(body);
  } catch {
    return { ok: false, error: "malformed_json", details: ["body is not valid JSON"] };
  }
  if (!isPlainObject(raw)) {
    return { ok: false, error: "schema", details: ["body must be a JSON object"] };
  }

  let obj = raw;
  if (!("readings" in obj)) {
    // Flat form: split envelope keys from reading keys. Keys are defined, not
    // assigned: assigning "__proto__" would set the object's prototype and let
    // a reading's fields hide there, out of sight of the validation below.
    const env: Record<string, unknown> = {};
    const reading: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(obj)) {
      Object.defineProperty(ENVELOPE_KEYS.has(k) ? env : reading, k, {
        value: v,
        enumerable: true,
        writable: true,
        configurable: true,
      });
    }
    // No reading fields at all is not "one invalid reading"; it is an empty envelope.
    env.readings = Object.keys(reading).length > 0 ? [reading] : [];
    obj = env;
  }

  const details: string[] = [];
  for (const k of Object.keys(obj)) {
    if (!ENVELOPE_KEYS.has(k)) details.push(`unknown field '${k}'`);
  }
  if (obj.v !== SCHEMA_VERSION) details.push(`v must be ${SCHEMA_VERSION}`);
  if (typeof obj.device_id !== "string" || !DEVICE_ID_RE.test(obj.device_id)) {
    details.push("device_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$");
  }
  if (obj.epoch !== undefined && !isUint(obj.epoch, MAX_EPOCH)) {
    details.push(`epoch must be an integer in [0, ${MAX_EPOCH}]`);
  }
  if (obj.sent_ts !== undefined && !isUint(obj.sent_ts)) {
    details.push("sent_ts must be a non-negative integer (unix ms)");
  }
  if (obj.acks !== undefined) {
    if (
      !Array.isArray(obj.acks) ||
      obj.acks.length > MAX_ACKS ||
      !obj.acks.every((a) => typeof a === "string" && COMMAND_ID_RE.test(a))
    ) {
      details.push(`acks must be an array of at most ${MAX_ACKS} command ids`);
    }
  }
  if (!Array.isArray(obj.readings)) {
    details.push("readings must be an array");
  } else if (obj.readings.length < 1 || obj.readings.length > MAX_READINGS_PER_ENVELOPE) {
    details.push(`readings must contain 1..${MAX_READINGS_PER_ENVELOPE} items`);
  }
  if (details.length > 0) return { ok: false, error: "schema", details: details.slice(0, 10) };

  const readings: Reading[] = [];
  const rejected: RejectedReading[] = [];
  (obj.readings as unknown[]).forEach((r, index) => {
    const reason = readingError(r);
    if (reason === null) {
      readings.push(r as Reading);
    } else {
      const seq = isPlainObject(r) && isUint(r.seq) ? r.seq : null;
      rejected.push({ index, seq, reason });
    }
  });

  const envelope: Envelope = {
    v: 1,
    device_id: obj.device_id as string,
    epoch: (obj.epoch as number | undefined) ?? 0,
    readings,
  };
  if (obj.sent_ts !== undefined) envelope.sent_ts = obj.sent_ts as number;
  if (obj.acks !== undefined) envelope.acks = obj.acks as string[];
  return { ok: true, envelope, rejected };
}
