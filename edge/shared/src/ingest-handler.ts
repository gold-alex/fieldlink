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
import { parseAuthHeader } from "./auth";
import { UNAUTHORIZED_BODY, applyAuthenticated, logIngest, newRequestId, verifyDevice } from "./ingest-core";
import { type Logger } from "./log";
import { MAX_BODY_BYTES } from "./protocol";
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

// The request id is always our own. Edge Compute puts an `x-request-id` of 32 hex
// characters on every request, and `telnyx-edge logs` prints a value of that shape
// as "[redacted]": adopting it made every ingest log line unmatchable to the req_id
// the device was given (205 of 205 lines on the deployed function, 2026-12-09). A
// short id of our own is shown as it is.
const requestId = newRequestId;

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
  const reqId = requestId();
  let deviceId: string | null = null;

  /** Log the outcome of this call and build the response. Every exit goes through here. */
  const finish = (
    status: number,
    outcome: string,
    body: Record<string, unknown>,
    fields: Record<string, unknown> = {},
    headers: Record<string, string> = {},
  ): Response => {
    logIngest(deps.log, {
      transport: "https",
      reqId,
      deviceId,
      status,
      outcome,
      latencyMs: deps.now() - recvMs,
      fields,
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
    finish(401, "rejected", UNAUTHORIZED_BODY, { reason, bytes_in: bytesIn, ...extra });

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

  // Key id, registry entry, signature over the bytes as received, enabled flag:
  // the same checks, in the same order, as the MQTT front door (verifyDevice).
  const verified = await verifyDevice(auth, raw, deps);
  if (!verified.ok) {
    if (verified.status === 503) {
      return finish(503, "error", { ok: false, error: "registry_unavailable" }, {
        reason: verified.reason,
        error: verified.error,
        bytes_in: bytesIn,
      }, { "retry-after": "10" });
    }
    if (verified.status === 403) {
      return finish(403, "rejected", { ok: false, error: "device_disabled" }, { reason: verified.reason, bytes_in: bytesIn });
    }
    return unauthorized(verified.reason, verified.extra);
  }
  const { record } = verified;

  // Decode, validate, apply and describe the outcome: shared with the MQTT path.
  const result = await applyAuthenticated({
    raw,
    // The id the request was signed as: what the envelope must name.
    deviceId: auth.deviceId,
    kid: auth.kid,
    keyGen: record.key_gen,
    simCardId: record.sim_card_id,
    recvMs,
    target: deps.devices.idFromName(record.device_id),
    getConfig: () => deps.registry.getConfig(),
  });
  return finish(result.status, result.outcome, result.body, result.fields, result.headers);
}
