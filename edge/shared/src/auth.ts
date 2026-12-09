/**
 * Device authentication: HMAC-SHA256 over the raw request body.
 *
 *   Authorization: TLM1 <device_id>:<kid>:<base64url(signature)>
 *   signature = HMAC_SHA256(device_secret, "TLM1\n" + device_id + "\n" + kid + "\n" + body)
 *
 * Device secrets are derived, not stored:
 *
 *   device_secret = HMAC_SHA256(master_key[kid], "tlm1:device:" + device_id + ":" + key_gen)
 *
 * so the backend holds one master key per `kid` (a Telnyx secret) and nothing
 * per device. Two independent rotation levers fall out of that:
 *
 *   - one device (lost, cloned, decommissioned): bump `key_gen` in its KV
 *     registry entry. The old secret stops verifying as soon as the registry
 *     cache expires; no redeploy, no other device affected.
 *   - the master key: add DEVICE_MASTER_KEY_K2, ship, re-provision devices
 *     with kid=k2 at their own pace (both master keys stay loaded meanwhile),
 *     then delete K1. Each registry entry names the one `kid` its device may
 *     use, so a device that has moved to k2 can no longer be reached with k1.
 *
 * There is deliberately no timestamp-freshness check. A device that sat in a
 * dead zone legitimately delivers hours-old signed requests, so a freshness
 * window would reject exactly the traffic store-and-forward exists for.
 * Replay is neutralised one layer down instead: a replayed request carries
 * seqs the actor has already processed and is counted as a duplicate.
 */
import { createHmac, timingSafeEqual } from "node:crypto";
import { DEVICE_ID_RE } from "./protocol";

export const AUTH_SCHEME = "TLM1";
export const KID_RE = /^[a-z0-9]{1,8}$/;

export interface ParsedAuth {
  deviceId: string;
  kid: string;
  signature: Buffer;
}

export function deriveDeviceSecret(masterKey: string, deviceId: string, keyGen: number): string {
  return createHmac("sha256", masterKey)
    .update(`tlm1:device:${deviceId}:${keyGen}`)
    .digest("hex");
}

/**
 * The body is signed as the bytes that travel, never as decoded text: two
 * different byte strings must not share a signature because a decoder mapped
 * them to the same characters.
 */
export function sign(deviceSecretHex: string, deviceId: string, kid: string, body: string | Uint8Array): Buffer {
  return createHmac("sha256", Buffer.from(deviceSecretHex, "hex"))
    .update(`${AUTH_SCHEME}\n${deviceId}\n${kid}\n`)
    .update(typeof body === "string" ? Buffer.from(body, "utf8") : body)
    .digest();
}

/**
 * The key a device signs its MQTT handshake line with (mqtt-upgrade.ts):
 *
 *   connect_key = HMAC_SHA256(device_secret, "fieldlink-mqtt-connect-v1")
 *
 * A different key for a different purpose. A body signature is made with the
 * device secret itself, over a message that begins "TLM1\n", so no body a
 * device ever signs yields this key or a signature made with it, and a
 * handshake signature never verifies as a body signature. Without this, the
 * signed line of a captured handshake would also be a valid credential for
 * POST /v1/telemetry, with no expiry.
 */
export const MQTT_CONNECT_KEY_LABEL = "fieldlink-mqtt-connect-v1";

export function deriveConnectKey(deviceSecretHex: string): string {
  return createHmac("sha256", Buffer.from(deviceSecretHex, "hex")).update(MQTT_CONNECT_KEY_LABEL).digest("hex");
}

/** The Authorization value for the MQTT handshake: `line` is the X-FieldLink-Connect value. */
export function connectAuthHeader(deviceSecretHex: string, deviceId: string, kid: string, line: string): string {
  return authHeader(deriveConnectKey(deviceSecretHex), deviceId, kid, line);
}

export function authHeader(
  deviceSecretHex: string,
  deviceId: string,
  kid: string,
  body: string,
): string {
  const sig = sign(deviceSecretHex, deviceId, kid, body).toString("base64url");
  return `${AUTH_SCHEME} ${deviceId}:${kid}:${sig}`;
}

export function parseAuthHeader(header: string | null | undefined): ParsedAuth | null {
  if (!header) return null;
  const space = header.indexOf(" ");
  if (space < 0 || header.slice(0, space) !== AUTH_SCHEME) return null;
  const parts = header.slice(space + 1).trim().split(":");
  if (parts.length !== 3) return null;
  const [deviceId, kid, sigB64] = parts as [string, string, string];
  if (!DEVICE_ID_RE.test(deviceId) || !KID_RE.test(kid)) return null;
  if (!/^[A-Za-z0-9_-]{43}$/.test(sigB64)) return null;
  const signature = Buffer.from(sigB64, "base64url");
  if (signature.length !== 32) return null;
  return { deviceId, kid, signature };
}

export function verify(
  deviceSecretHex: string,
  auth: ParsedAuth,
  body: string | Uint8Array,
): boolean {
  const expected = sign(deviceSecretHex, auth.deviceId, auth.kid, body);
  return expected.length === auth.signature.length && timingSafeEqual(expected, auth.signature);
}

/** Constant-time comparison for bearer tokens. */
export function tokensEqual(a: string, b: string): boolean {
  const ha = createHmac("sha256", "token-compare").update(a).digest();
  const hb = createHmac("sha256", "token-compare").update(b).digest();
  return timingSafeEqual(ha, hb);
}
