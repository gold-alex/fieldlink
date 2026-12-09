/**
 * GET /v1/mqtt — the front door of the MQTT path.
 *
 * A device opens one WebSocket and speaks MQTT 3.1.1 inside it. This function
 * runs once, at the handshake: it authenticates the device and hands the
 * connection to that device's actor. It never sees a frame. Everything after
 * the handshake (CONNECT, PUBLISH, the reply) is handled by the actor's
 * `webSocket()` (ingest/src/device-actor.ts).
 *
 *   GET /v1/mqtt
 *   Upgrade: websocket
 *   Sec-WebSocket-Protocol: mqtt
 *   X-FieldLink-Connect: mqtt-connect <unix seconds>
 *   Authorization: TLM1 <device_id>:<kid>:<base64url HMAC-SHA256>
 *
 * The signature has the ordinary TLM1 shape (auth.ts) over the exact bytes of
 * the X-FieldLink-Connect value, but it is made with a key derived from the
 * device secret for this purpose alone (deriveConnectKey), not with the secret
 * itself. A handshake signature is therefore useless as the signature of an
 * HTTPS body, and the signature of a body is useless here, whatever the body
 * says. The registry checks are the ones the HTTPS path makes (verifyDevice),
 * with the same uniform 401.
 *
 * Why a timestamp here when the HTTPS path deliberately has none: an HTTPS
 * request carries its readings inside the signature, so replaying it only
 * produces duplicates. A handshake carries nothing, and whoever completes one
 * holds a socket that may publish as the device. So the connect line is bound
 * to the clock: it is accepted for CONNECT_WINDOW_S either side of server
 * time. A captured handshake can therefore be replayed for at most that long.
 * Capturing one means reading inside TLS, and TLS is also the only thing that
 * protects the publishes that follow: they are not individually signed.
 *
 * A device whose clock is unset (no RTC, before NTP) cannot connect this way
 * until it has the time. It can still POST over HTTPS, which needs no clock.
 */
import { type DeviceSocketNamespaceLike } from "./actor-contract";
import { parseAuthHeader } from "./auth";
import { type FleetConfig, parseConfig } from "./config";
import { UNAUTHORIZED_BODY, newRequestId, verifyDevice } from "./ingest-core";
import { type Logger } from "./log";
import { DEVICE_ID_RE } from "./protocol";
import { type Registry } from "./registry";

export const CONNECT_HEADER = "x-fieldlink-connect";
export const CONNECT_WINDOW_S = 120;
const CONNECT_LINE_RE = /^mqtt-connect ([0-9]{1,11})$/;

/** Everything under this prefix is set by the front door. A client's own are removed first. */
const LINK_PREFIX = "x-fieldlink-";
const H_DEVICE = "x-fieldlink-device";
const H_KID = "x-fieldlink-kid";
const H_KEY_GEN = "x-fieldlink-key-gen";
const H_SIM = "x-fieldlink-sim";
const H_CONFIG = "x-fieldlink-config";
const H_PROBLEMS = "x-fieldlink-config-problems";
const H_REQ_ID = "x-fieldlink-req-id";

export const connectLine = (unixSeconds: number) => `mqtt-connect ${unixSeconds}`;

/** What the front door established about a connection, as the actor receives it. */
export interface LinkContext {
  deviceId: string;
  kid: string;
  keyGen: number;
  simCardId: string | null;
  /** Fleet config as the function read it at the handshake. */
  config: FleetConfig;
  configProblems: string[];
  reqId: string;
}

const b64 = (value: unknown) => Buffer.from(JSON.stringify(value), "utf8").toString("base64url");

/** Forwarded header values must be printable ASCII; base64url keeps arbitrary JSON inside that. */
export function encodeLinkHeaders(headers: Headers, link: LinkContext): void {
  headers.set(H_DEVICE, link.deviceId);
  headers.set(H_KID, link.kid);
  headers.set(H_KEY_GEN, String(link.keyGen));
  if (link.simCardId !== null) headers.set(H_SIM, link.simCardId);
  headers.set(H_CONFIG, b64(link.config));
  if (link.configProblems.length > 0) headers.set(H_PROBLEMS, b64(link.configProblems));
  headers.set(H_REQ_ID, link.reqId);
}

/** null when the request did not come through the front door. */
export function decodeLinkHeaders(headers: Headers): LinkContext | null {
  const deviceId = headers.get(H_DEVICE);
  const kid = headers.get(H_KID);
  const keyGen = Number(headers.get(H_KEY_GEN));
  const rawConfig = headers.get(H_CONFIG);
  if (!deviceId || !DEVICE_ID_RE.test(deviceId) || !kid || !Number.isInteger(keyGen) || keyGen < 1 || !rawConfig) {
    return null;
  }
  // The front door wrote these, but they are validated like any other input:
  // parseConfig falls back field by field, it never throws.
  const parsed = parseConfig(Buffer.from(rawConfig, "base64url").toString("utf8"));
  let problems: string[] = parsed.problems;
  const rawProblems = headers.get(H_PROBLEMS);
  if (rawProblems) {
    try {
      const listed: unknown = JSON.parse(Buffer.from(rawProblems, "base64url").toString("utf8"));
      if (Array.isArray(listed)) problems = [...listed.map((p) => String(p).slice(0, 200)), ...problems];
    } catch {
      // Only ever informational.
    }
  }
  return {
    deviceId,
    kid,
    keyGen,
    simCardId: headers.get(H_SIM),
    config: parsed.config,
    configProblems: problems,
    reqId: headers.get(H_REQ_ID) ?? newRequestId(),
  };
}

export interface MqttUpgradeDeps {
  devices: DeviceSocketNamespaceLike;
  registry: Registry;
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

export async function handleMqttUpgrade(req: Request, deps: MqttUpgradeDeps): Promise<Response> {
  const startMs = deps.now();
  const reqId = newRequestId();
  let deviceId: string | null = null;

  const refuse = (
    status: number,
    body: Record<string, unknown>,
    fields: Record<string, unknown>,
    headers: Record<string, string> = {},
  ): Response => {
    deps.log(status >= 500 || fields.reason === "master_key_missing" ? "error" : "warn", "mqtt_upgrade", {
      req_id: reqId,
      device_id: deviceId,
      status,
      outcome: status >= 500 ? "error" : "rejected",
      ...fields,
    });
    return json(status, { ...body, req_id: reqId }, headers);
  };
  const unauthorized = (reason: string, extra: Record<string, unknown> = {}) =>
    refuse(401, UNAUTHORIZED_BODY, { reason, ...extra });

  if (req.headers.get("upgrade")?.toLowerCase() !== "websocket") {
    return refuse(
      426,
      { ok: false, error: "upgrade_required", hint: "GET /v1/mqtt is a WebSocket endpoint (subprotocol 'mqtt')" },
      { reason: "no_upgrade" },
      { upgrade: "websocket" },
    );
  }
  if (req.method !== "GET") {
    return refuse(405, { ok: false, error: "method_not_allowed" }, { reason: "method" }, { allow: "GET" });
  }

  const auth = parseAuthHeader(req.headers.get("authorization"));
  if (!auth) return unauthorized("missing_or_malformed_authorization");
  deviceId = auth.deviceId;

  const line = req.headers.get(CONNECT_HEADER) ?? "";
  const match = CONNECT_LINE_RE.exec(line);
  if (!match) return unauthorized("missing_or_malformed_connect_line");
  const skewS = Number(match[1]) - Math.floor(startMs / 1000);
  if (Math.abs(skewS) > CONNECT_WINDOW_S) return unauthorized("connect_line_outside_window", { skew_s: skewS });

  const verified = await verifyDevice(auth, Buffer.from(line, "utf8"), deps, "mqtt-connect");
  if (!verified.ok) {
    if (verified.status === 503) {
      return refuse(503, { ok: false, error: "registry_unavailable" }, { reason: verified.reason, error: verified.error }, {
        "retry-after": "10",
      });
    }
    if (verified.status === 403) {
      return refuse(403, { ok: false, error: "device_disabled" }, { reason: verified.reason });
    }
    return unauthorized(verified.reason, verified.extra);
  }
  const { record } = verified;
  const { config, problems } = await deps.registry.getConfig();

  // What the actor may trust is exactly what is set here. The client's
  // credential is not forwarded, nothing it sent under our prefix survives,
  // and a value the platform could not carry (it requires printable ASCII)
  // is dropped rather than allowed to fail the connection.
  const headers = new Headers();
  req.headers.forEach((value, name) => {
    if (name === "authorization" || name.startsWith(LINK_PREFIX)) return;
    if (!/^[\x20-\x7e]*$/.test(value)) return;
    headers.set(name, value);
  });
  encodeLinkHeaders(headers, {
    deviceId: record.device_id,
    kid: auth.kid,
    keyGen: record.key_gen,
    simCardId: record.sim_card_id,
    config,
    configProblems: problems,
    reqId,
  });

  let handoff: Response;
  try {
    handoff = await deps.devices.idFromName(record.device_id).fetch(new Request(req, { headers }));
  } catch (err) {
    const e = err instanceof Error ? err : new Error(String(err));
    return refuse(503, { ok: false, error: "actor_unavailable" }, { reason: "actor_handoff_failed", error_name: e.name, error: e.message }, {
      "retry-after": "5",
    });
  }
  deps.log("info", "mqtt_upgrade", {
    req_id: reqId,
    device_id: deviceId,
    outcome: "handed_off",
    latency_ms: deps.now() - startMs,
    kid: auth.kid,
    skew_s: skewS,
    ...(problems.length > 0 ? { config_problems: problems } : {}),
  });
  // Not a Response to inspect: on the platform this is the handoff object the
  // host recognises by identity. It goes back exactly as it came.
  return handoff;
}
