/**
 * POST /v1/telemetry — the request path a device hits over cellular.
 *
 * The function is stateless on purpose. It does the work that needs no
 * per-device state (size limit, authentication, schema validation, config
 * lookup) and hands exactly one call to the device's actor, which does
 * everything that does. Nothing unauthenticated ever reaches an actor, so
 * an attacker cannot create instances or write state by guessing device ids.
 *
 * Status codes are chosen for the device's retry logic, which treats them as:
 *
 *   200            processed: drop these readings from the outbox, except any the
 *                  reply lists as `stale_epoch` (keep, adopt a newer epoch, resend)
 *   400 413        will never succeed as sent: isolate the bad reading, dead-letter it
 *   401 403        a credential or registry problem: keep the readings, retry slowly
 *   429 5xx        transient: back off and retry
 *
 * Dependencies are injected so the same code runs on Edge Compute, in the
 * local dev server, and in unit tests.
 */
import { type DeviceNamespaceLike } from "./actor-contract";
import { deriveDeviceSecret, parseAuthHeader, verify } from "./auth";
import { type Logger } from "./log";
import { MAX_BODY_BYTES, parseEnvelope } from "./protocol";
import { type Registry } from "./registry";

export interface IngestDeps {
  devices: DeviceNamespaceLike;
  registry: Registry;
  /** Returns the master key for a key id, or undefined if not configured. */
  masterKey(kid: string): string | undefined;
  now(): number;
  log: Logger;
}

function json(status: number, body: unknown, extraHeaders: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...extraHeaders },
  });
}

// The caller's address is deliberately not logged or stored. Edge Compute does
// not propagate it: x-forwarded-for and x-real-ip carry platform-internal
// addresses, so recording them would look like evidence of the network path
// and be nothing of the kind. Which network a reading used is established
// from the SIM side instead (see diagnose.ts).

function requestId(req: Request): string {
  const given = req.headers.get("x-request-id");
  if (given && /^[A-Za-z0-9._-]{1,64}$/.test(given)) return given;
  return crypto.randomUUID().replaceAll("-", "").slice(0, 12);
}

/** Read the body, giving up as soon as it is larger than `max` bytes. null means too large. */
async function readCapped(req: Request, max: number): Promise<Uint8Array | null> {
  if (!req.body) return new Uint8Array(0);
  if (typeof req.body.getReader !== "function") {
    // A runtime whose Request body is not a web stream: no way to stop early, so check afterwards.
    const all = new Uint8Array(await req.arrayBuffer());
    return all.byteLength > max ? null : all;
  }
  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > max) {
      await reader.cancel().catch(() => {});
      return null;
    }
    chunks.push(value);
  }
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out;
}

export async function handleIngest(req: Request, deps: IngestDeps): Promise<Response> {
  const recvMs = deps.now();
  const reqId = requestId(req);
  let deviceId: string | null = null;

  /** Log the outcome of this call and build the response. Every exit goes through here. */
  const finish = (
    status: number,
    outcome: string,
    body: Record<string, unknown>,
    fields: Record<string, unknown> = {},
    headers: Record<string, string> = {},
  ): Response => {
    // A kid with no master key may be this deployment missing a secret, so it
    // is logged as an error even though the caller only sees the usual 401.
    const level =
      status >= 500 || fields.reason === "master_key_missing" ? "error" : status >= 400 ? "warn" : "info";
    deps.log(level, "ingest", {
      req_id: reqId,
      device_id: deviceId,
      status,
      outcome,
      latency_ms: deps.now() - recvMs,
      ...fields,
    });
    return json(status, status === 200 ? body : { ...body, req_id: reqId }, headers);
  };

  if (req.method !== "POST") {
    return finish(405, "rejected", { ok: false, error: "method_not_allowed" }, { reason: "method" }, {
      allow: "POST",
    });
  }

  // --- authenticate, cheapest checks first ------------------------------------
  // Every authentication failure returns the same body, so the endpoint cannot
  // be used to find out which device ids exist. The precise reason is logged.
  let bytesIn = 0;
  const unauthorized = (reason: string, extra: Record<string, unknown> = {}) =>
    finish(
      401,
      "rejected",
      {
        ok: false,
        error: "unauthorized",
        hint: "Authorization: TLM1 <device_id>:<kid>:<base64url HMAC-SHA256>; see README 'Auth scheme'",
      },
      { reason, bytes_in: bytesIn, ...extra },
    );

  // The header is checked before a single body byte is read: a caller with no
  // credential costs one header parse, not a buffered upload.
  const auth = parseAuthHeader(req.headers.get("authorization"));
  if (!auth) return unauthorized("missing_or_malformed_authorization");
  deviceId = auth.deviceId;

  const tooLarge = (bytes: number) =>
    finish(413, "rejected", { ok: false, error: "payload_too_large", max_bytes: MAX_BODY_BYTES }, {
      reason: "too_large",
      bytes_in: bytes,
    });
  const declared = Number(req.headers.get("content-length") ?? "0");
  if (declared > MAX_BODY_BYTES) return tooLarge(declared);
  // Content-Length is a claim. A chunked upload has none, so the limit is
  // enforced while reading, and reading stops at the first byte past it.
  const raw = await readCapped(req, MAX_BODY_BYTES);
  if (raw === null) return tooLarge(MAX_BODY_BYTES + 1);
  bytesIn = raw.byteLength;

  // Decided by the key id alone, before the registry is consulted, so the
  // answer is the same whether or not the device exists. Usually this is a
  // caller inventing a kid. If it is this deployment missing a secret, every
  // device on that kid lands here: the reason and kid are in the log line, the
  // canary fails with this same 401, and devices keep their readings on a 401.
  const master = deps.masterKey(auth.kid);
  if (!master) return unauthorized("master_key_missing", { kid: auth.kid });

  let record;
  try {
    record = await deps.registry.getDevice(auth.deviceId);
  } catch (err) {
    // The registry is unreachable and this device is not in the cache. That is
    // our outage, not a bad credential: tell the device to keep its readings.
    return finish(503, "error", { ok: false, error: "registry_unavailable" }, {
      reason: "kv_read_failed",
      error: err instanceof Error ? err.message : String(err),
      bytes_in: bytesIn,
    }, { "retry-after": "10" });
  }
  if (!record) return unauthorized("unknown_device");
  if (record.kid !== auth.kid) return unauthorized("wrong_kid");
  const secret = deriveDeviceSecret(master, record.device_id, record.key_gen);
  // Verified over the bytes as received, before anything tries to decode them.
  if (!verify(secret, auth, raw)) return unauthorized("bad_signature");
  if (!record.enabled) {
    return finish(403, "rejected", { ok: false, error: "device_disabled" }, { reason: "device_disabled", bytes_in: bytesIn });
  }

  const stub = deps.devices.idFromName(record.device_id);
  let body: string;
  try {
    body = new TextDecoder("utf-8", { fatal: true }).decode(raw);
  } catch {
    await stub.noteRejected("invalid_utf8", recvMs).catch(() => {});
    return finish(400, "rejected", { ok: false, error: "malformed_json", details: ["body is not valid UTF-8"] }, {
      reason: "invalid_utf8",
      bytes_in: bytesIn,
    });
  }

  // --- validate ---------------------------------------------------------------
  const parsed = parseEnvelope(body);
  if (!parsed.ok) {
    await stub.noteRejected(parsed.error, recvMs).catch(() => {});
    return finish(400, "rejected", { ok: false, error: parsed.error, details: parsed.details }, {
      reason: parsed.error,
      details: parsed.details,
      bytes_in: bytesIn,
    });
  }
  const { envelope, rejected } = parsed;
  if (envelope.device_id !== auth.deviceId) {
    await stub.noteRejected("device_id_mismatch", recvMs).catch(() => {});
    return finish(400, "rejected", { ok: false, error: "device_id_mismatch" }, {
      reason: "device_id_mismatch",
      bytes_in: bytesIn,
    });
  }

  // --- apply ------------------------------------------------------------------
  const { config, problems } = await deps.registry.getConfig();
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
    kid: auth.kid,
    ...(problems.length > 0 ? { config_problems: problems } : {}),
  };

  let reply;
  try {
    reply = await stub.ingest({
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
        kid: auth.kid,
        key_gen: record.key_gen,
        sim_card_id: record.sim_card_id,
      },
      acks: envelope.acks ?? [],
      config,
    });
  } catch (err) {
    const e = err instanceof Error ? err : new Error(String(err));
    return finish(503, "error", { ok: false, error: "actor_unavailable" }, {
      ...common,
      reason: "actor_call_failed",
      error_name: e.name,
      error: e.message,
    }, { "retry-after": "5" });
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

  const responseBody: Record<string, unknown> = {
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
    responseBody.stale_epoch = counts.stale_epoch;
    responseBody.epoch = reply.epoch;
  }
  if (refused.length > 0) responseBody.rejected = refused;
  if (reply.alerts_active.length > 0) responseBody.alerts = reply.alerts_active;
  if (reply.commands.length > 0) responseBody.cmds = reply.commands;

  return finish(200, outcome, responseBody, {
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
  });
}
