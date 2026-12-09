/**
 * telemetry-ingest — the Edge Function devices POST to over cellular.
 *
 * This function owns the Device actor type: it re-exports the class so the
 * bundle ships it, and telnyx.toml binds it as env.DEVICES. The fleet-api
 * function reaches the very same actor instances through a reference binding.
 *
 *   POST /v1/telemetry   signed telemetry envelope (see schema/telemetry.v1.schema.json)
 *   GET  /v1/mqtt        WebSocket upgrade: the same envelopes as MQTT 3.1.1 publishes.
 *                        Authenticated here, then handed to the device's actor.
 *   GET  /               what this endpoint is, for a human who opens the URL
 *   GET  /health[/...]   liveness/readiness probes, answered before any other work
 */
export { Device } from "./device-actor";

import { type KvNamespace, env as ambientEnv } from "@telnyx/edge-runtime";
import { type DeviceSocketNamespaceLike } from "../../shared/src/actor-contract";
import { handleIngest } from "../../shared/src/ingest-handler";
import { makeLogger } from "../../shared/src/log";
import { handleMqttUpgrade } from "../../shared/src/mqtt-upgrade";
import { SCHEMA_VERSION } from "../../shared/src/protocol";
import { Registry } from "../../shared/src/registry";

interface Env {
  /** [[actors]] binding = "DEVICES", type = "Device" */
  DEVICES: DeviceSocketNamespaceLike;
  /** [storage.kv.FLEET_KV] */
  FLEET_KV: KvNamespace;
}

const log = makeLogger("telemetry-ingest");

// Module scope: built once per container and reused, so the registry and
// config caches survive across requests on a warm container.
let registry: Registry | undefined;

function masterKey(kid: string): string | undefined {
  // Secrets added with `telnyx-edge secrets add DEVICE_MASTER_KEY_K1 ...` are
  // injected into the function as environment variables.
  const value = process.env[`DEVICE_MASTER_KEY_${kid.toUpperCase()}`];
  return value && value.length >= 32 ? value : undefined;
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

export default {
  async fetch(req: Request, handlerEnv?: Partial<Env>): Promise<Response> {
    const url = new URL(req.url);
    if (url.pathname === "/health" || url.pathname.startsWith("/health/")) {
      return new Response("ok");
    }

    try {
      // The handler argument and the ambient import carry the same bindings.
      // Read each one by name from whichever has it: plain property access works
      // whether the object is a literal or a lazy proxy, where spreading would not.
      const ambient = ambientEnv as unknown as Partial<Env>;
      const env: Env = {
        DEVICES: (handlerEnv?.DEVICES ?? ambient.DEVICES) as Env["DEVICES"],
        FLEET_KV: (handlerEnv?.FLEET_KV ?? ambient.FLEET_KV) as Env["FLEET_KV"],
      };

      if (url.pathname === "/v1/telemetry" || url.pathname === "/v1/mqtt") {
        if (!env.DEVICES || !env.FLEET_KV) {
          // A manifest without the bindings would otherwise fail as a TypeError
          // deep in the handler. Say what is wrong, and let devices keep their data.
          log("error", "bindings_missing", { devices: Boolean(env.DEVICES), fleet_kv: Boolean(env.FLEET_KV) });
          return new Response(JSON.stringify({ ok: false, error: "bindings_missing" }), {
            status: 503,
            headers: { "content-type": "application/json", "retry-after": "60" },
          });
        }
        registry ??= new Registry(env.FLEET_KV);
        if (url.pathname === "/v1/mqtt") {
          // For an accepted upgrade this resolves to the platform's handoff
          // object, not a Response. It is returned exactly as received.
          return await handleMqttUpgrade(req, {
            devices: env.DEVICES,
            registry,
            masterKey,
            now: Date.now,
            log,
          });
        }
        return await handleIngest(req, {
          devices: env.DEVICES,
          registry,
          masterKey,
          now: Date.now,
          log,
        });
      }

      if (url.pathname === "/" && req.method === "GET") {
        return json(200, {
          service: "telemetry-ingest",
          schema_version: SCHEMA_VERSION,
          ingest: "POST /v1/telemetry",
          mqtt: "GET /v1/mqtt (WebSocket, subprotocol 'mqtt', MQTT 3.1.1)",
          auth: "Authorization: TLM1 <device_id>:<kid>:<base64url HMAC-SHA256 of the body>",
          docs: "See the repository README: 'Telemetry schema' and 'Auth scheme'.",
        });
      }

      return json(404, { ok: false, error: "not_found" });
    } catch (err) {
      // An exception that escapes the handler kills the container and drops
      // every in-flight request with it. Nothing gets past this point.
      log("error", "unhandled", {
        path: url.pathname,
        error: err instanceof Error ? err.message : String(err),
      });
      return json(500, { ok: false, error: "internal" });
    }
  },
};
