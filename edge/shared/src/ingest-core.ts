/**
 * The part of ingest that does not care how the bytes arrived.
 *
 * A reading reaches the backend two ways: an HTTPS POST handled by the
 * function (ingest-handler.ts), or an MQTT PUBLISH on a WebSocket the Device
 * actor holds (ingest/src/device-actor.ts). Both paths end here, so there is
 * one copy of each rule:
 *
 *   verifyDevice         key id -> registry entry -> signature -> enabled
 *   applyAuthenticated   decode, validate, apply to the actor, describe the outcome
 *   logIngest            the one structured "ingest" log line, with its transport
 *
 * What differs per transport is only what was signed and with which key (the
 * HTTPS body with the device secret, or the MQTT handshake's connect line with
 * a key derived from it) and how the outcome travels back (a status code and
 * body, or a PUBACK and a message on the reply topic).
 */
import { type IngestCall, type IngestReply } from "./actor-contract";
import { type ParsedAuth, deriveConnectKey, deriveDeviceSecret, verify } from "./auth";
import { type FleetConfig } from "./config";
import { type Logger } from "./log";
import { parseEnvelope } from "./protocol";
import { type DeviceRecord, type Registry } from "./registry";

export type Transport = "https" | "mqtt";

/** The same body for every authentication failure on either transport (plus a req_id). */
export const UNAUTHORIZED_BODY: Record<string, unknown> = Object.freeze({
  ok: false,
  error: "unauthorized",
  hint: "Authorization: TLM1 <device_id>:<kid>:<base64url HMAC-SHA256>; see README 'Auth scheme'",
});

export function newRequestId(): string {
  return crypto.randomUUID().replaceAll("-", "").slice(0, 12);
}

// ---------------------------------------------------------------------------
// Authentication
// ---------------------------------------------------------------------------

export type VerifyResult =
  | { ok: true; record: DeviceRecord }
  | { ok: false; status: 401; reason: string; extra?: Record<string, unknown> }
  | { ok: false; status: 403; reason: "device_disabled" }
  | { ok: false; status: 503; reason: "kv_read_failed"; error: string };

/**
 * What a signature is for. A request body is signed with the device secret;
 * the MQTT handshake line with a key derived from it (auth.ts,
 * deriveConnectKey), so a signature made for one never verifies as the other.
 */
export type SignedPurpose = "body" | "mqtt-connect";

/**
 * Is this the device it claims to be, and may it talk to us? `signed` is the
 * exact byte string the signature must cover. Every 401 looks the same to the
 * caller; `reason` is for the log.
 */
export async function verifyDevice(
  auth: ParsedAuth,
  signed: Uint8Array,
  deps: { registry: Registry; masterKey(kid: string): string | undefined },
  purpose: SignedPurpose = "body",
): Promise<VerifyResult> {
  // Decided by the key id alone, before the registry is consulted, so the
  // answer is the same whether or not the device exists. Usually this is a
  // caller inventing a kid. If it is this deployment missing a secret, every
  // device on that kid lands here: the reason and kid are in the log line, the
  // canary fails with this same 401, and devices keep their readings on a 401.
  const master = deps.masterKey(auth.kid);
  if (!master) return { ok: false, status: 401, reason: "master_key_missing", extra: { kid: auth.kid } };

  let record: DeviceRecord | null;
  try {
    record = await deps.registry.getDevice(auth.deviceId);
  } catch (err) {
    // The registry is unreachable and this device is not in the cache. That is
    // our outage, not a bad credential: tell the device to keep its readings.
    return { ok: false, status: 503, reason: "kv_read_failed", error: err instanceof Error ? err.message : String(err) };
  }
  if (!record) return { ok: false, status: 401, reason: "unknown_device" };
  if (record.kid !== auth.kid) return { ok: false, status: 401, reason: "wrong_kid" };
  const secret = deriveDeviceSecret(master, record.device_id, record.key_gen);
  // Verified over the bytes as received, before anything tries to decode them.
  const key = purpose === "mqtt-connect" ? deriveConnectKey(secret) : secret;
  if (!verify(key, auth, signed)) return { ok: false, status: 401, reason: "bad_signature" };
  if (!record.enabled) return { ok: false, status: 403, reason: "device_disabled" };
  return { ok: true, record };
}

// ---------------------------------------------------------------------------
// The log line
// ---------------------------------------------------------------------------

/** One line per envelope, whichever way it came. `transport` says which. */
export function logIngest(
  log: Logger,
  line: {
    transport: Transport;
    reqId: string;
    deviceId: string | null;
    status: number;
    outcome: string;
    latencyMs: number;
    fields: Record<string, unknown>;
  },
): void {
  // A kid with no master key may be this deployment missing a secret, so it
  // is logged as an error even though the caller only sees the usual 401.
  const level =
    line.status >= 500 || line.fields.reason === "master_key_missing" ? "error" : line.status >= 400 ? "warn" : "info";
  log(level, "ingest", {
    req_id: line.reqId,
    device_id: line.deviceId,
    transport: line.transport,
    status: line.status,
    outcome: line.outcome,
    latency_ms: line.latencyMs,
    ...line.fields,
  });
}

// ---------------------------------------------------------------------------
// Decode, validate, apply
// ---------------------------------------------------------------------------

/** The two actor methods ingest needs: a stub for the function, the instance itself inside the actor. */
export interface IngestTarget {
  ingest(call: IngestCall): Promise<IngestReply>;
  noteRejected(reason: string, recvMs: number): Promise<void>;
}

export interface AuthenticatedEnvelope {
  /** The envelope bytes: an HTTPS body or an MQTT PUBLISH payload. */
  raw: Uint8Array;
  deviceId: string;
  kid: string;
  keyGen: number;
  simCardId: string | null;
  recvMs: number;
  target: IngestTarget;
  getConfig(): Promise<{ config: FleetConfig; problems: string[] }>;
}

export interface IngestResult {
  /**
   * What the HTTPS path answers with, and how the device must treat it on
   * either transport:
   *   200  processed: the body says what became of each reading
   *   400  will never succeed as sent: do not send it again
   *   503  nothing was stored: send it again
   */
  status: 200 | 400 | 503;
  outcome: string;
  /** The reply to the device (the HTTPS path adds req_id to anything but a 200). */
  body: Record<string, unknown>;
  /** Fields for the log line. */
  fields: Record<string, unknown>;
  headers: Record<string, string>;
}

export async function applyAuthenticated(env: AuthenticatedEnvelope): Promise<IngestResult> {
  const { raw, recvMs, target } = env;
  const bytesIn = raw.byteLength;
  const rejected400 = (
    error: string,
    reason: string,
    extraBody: Record<string, unknown> = {},
    extraFields: Record<string, unknown> = {},
  ): IngestResult => ({
    status: 400,
    outcome: "rejected",
    body: { ok: false, error, ...extraBody },
    fields: { reason, ...extraFields, bytes_in: bytesIn },
    headers: {},
  });

  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(raw);
  } catch {
    await target.noteRejected("invalid_utf8", recvMs).catch(() => {});
    return rejected400("malformed_json", "invalid_utf8", { details: ["body is not valid UTF-8"] });
  }

  // --- validate ---------------------------------------------------------------
  const parsed = parseEnvelope(text);
  if (!parsed.ok) {
    await target.noteRejected(parsed.error, recvMs).catch(() => {});
    return rejected400(parsed.error, parsed.error, { details: parsed.details }, { details: parsed.details });
  }
  const { envelope, rejected } = parsed;
  if (envelope.device_id !== env.deviceId) {
    await target.noteRejected("device_id_mismatch", recvMs).catch(() => {});
    return rejected400("device_id_mismatch", "device_id_mismatch");
  }

  // --- apply ------------------------------------------------------------------
  const { config, problems } = await env.getConfig();
  const seqs = envelope.readings.map((r) => r.seq);
  const tsMax = envelope.readings.reduce((m, r) => Math.max(m, r.ts), 0);
  const tsMin = envelope.readings.reduce((m, r) => Math.min(m, r.ts), Number.POSITIVE_INFINITY);
  const common = {
    bytes_in: bytesIn,
    n: envelope.readings.length + rejected.length,
    ...(seqs.length === 1
      ? { seq: seqs[0] }
      : seqs.length > 1
        ? { seq_min: Math.min(...seqs), seq_max: Math.max(...seqs) }
        : {}),
    epoch: envelope.epoch,
    kid: env.kid,
    ...(problems.length > 0 ? { config_problems: problems } : {}),
  };

  let reply: IngestReply;
  try {
    reply = await target.ingest({
      input: {
        epoch: envelope.epoch,
        ...(envelope.sent_ts !== undefined ? { sent_ts: envelope.sent_ts } : {}),
        readings: envelope.readings,
        recv_ms: recvMs,
        rejected_count: rejected.length,
        ...(rejected.length > 0
          ? {
              rejected_seqs: rejected.flatMap((r) => (r.seq === null ? [] : [r.seq])),
              rejected_reason: (rejected[0]?.reason ?? "").slice(0, 200),
            }
          : {}),
        kid: env.kid,
        key_gen: env.keyGen,
        sim_card_id: env.simCardId,
      },
      acks: envelope.acks ?? [],
      config,
    });
  } catch (err) {
    const e = err instanceof Error ? err : new Error(String(err));
    return {
      status: 503,
      outcome: "error",
      body: { ok: false, error: "actor_unavailable" },
      fields: { ...common, reason: "actor_call_failed", error_name: e.name, error: e.message },
      headers: { "retry-after": "5" },
    };
  }

  const { counts } = reply;
  // Readings the actor refused (an implausible seq) join the ones validation refused.
  const refused = [
    ...rejected.map((r) => ({ seq: r.seq, reason: r.reason })),
    ...reply.results
      .filter((r) => r.outcome === "seq_jump")
      .map((r) => ({ seq: r.seq as number | null, reason: "seq is implausibly far ahead of the last one accepted" })),
  ];
  const outcome =
    counts.stale_epoch > 0 && counts.accepted === 0
      ? "stale_epoch"
      : refused.length > 0 && counts.accepted === 0 && counts.duplicate === 0
        ? "rejected"
        : counts.accepted > 0 && counts.duplicate + refused.length === 0
          ? "accepted"
          : counts.accepted === 0 && refused.length === 0
            ? "duplicate"
            : "mixed";

  const body: Record<string, unknown> = {
    ok: true,
    accepted: counts.accepted,
    duplicate: counts.duplicate,
  };
  if (counts.stale_epoch > 0) {
    // Not "duplicate": these were not stored and were never seen. The device is
    // numbering from an epoch older than the one on record (its store was
    // re-created while its clock was behind). Telling it the epoch on record
    // lets it move past it and send the same readings again, instead of
    // deleting them on a 200.
    body.stale_epoch = counts.stale_epoch;
    body.epoch = reply.epoch;
  }
  if (refused.length > 0) body.rejected = refused;
  if (reply.alerts_active.length > 0) body.alerts = reply.alerts_active;
  if (reply.commands.length > 0) body.cmds = reply.commands;

  return {
    status: 200,
    outcome,
    body,
    fields: {
      ...common,
      accepted: counts.accepted,
      late: counts.late,
      duplicate: counts.duplicate,
      stale_epoch: counts.stale_epoch,
      rejected: refused.length,
      // Ingest lag: server receive time minus device timestamp. For a batch,
      // the freshest and the oldest reading bound it.
      ...(envelope.readings.length > 0 ? { lag_ms: recvMs - tsMax, lag_oldest_ms: recvMs - tsMin } : {}),
      ...(envelope.sent_ts !== undefined ? { skew_ms: recvMs - envelope.sent_ts } : {}),
      ...(reply.alerts_active.length > 0 ? { alerts: reply.alerts_active } : {}),
      ...(reply.commands.length > 0 ? { cmds_sent: reply.commands.length } : {}),
    },
    headers: {},
  };
}
