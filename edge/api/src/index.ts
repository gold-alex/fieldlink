/**
 * fleet-api — query, admin and observability function.
 *
 * Declares the Device actor type under its own binding name (FLEET_DEVICES, as the shared-actor docs prescribe) and ships no
 * class, which makes it a reference binding: calls land on the instances that
 * telemetry-ingest owns. Importing ../../ingest/src/device-actor from here
 * would bundle a second copy of the class and break that — import the
 * type-only contract instead.
 */
import { type KvNamespace, env as ambientEnv } from "@telnyx/edge-runtime";
import { type DeviceNamespaceLike } from "../../shared/src/actor-contract";
import { handleApi } from "../../shared/src/api-handler";
import { makeLogger } from "../../shared/src/log";
import { Registry } from "../../shared/src/registry";
import { type SimApi } from "../../shared/src/sim";

/** The slice of the pre-authenticated Telnyx client ([telnyx] binding) used here. */
interface TelnyxClient {
  simCards: {
    retrieve(id: string): Promise<unknown>;
    listWirelessConnectivityLogs?(id: string, query?: { "page[size]"?: number }): Promise<unknown>;
    actions: {
      enable(id: string): Promise<unknown>;
      disable(id: string): Promise<unknown>;
      setStandby(id: string): Promise<unknown>;
    };
  };
  simCardGroups: { retrieve(id: string): Promise<unknown> };
}

interface Env {
  /** [[actors]] binding = "FLEET_DEVICES", type = "Device" (reference: no class shipped) */
  FLEET_DEVICES: DeviceNamespaceLike;
  /** [storage.kv.FLEET_KV] */
  FLEET_KV: KvNamespace;
  /** [telnyx] binding = "TELNYX" */
  TELNYX?: TelnyxClient;
}

const log = makeLogger("fleet-api");
let registry: Registry | undefined;

function masterKey(kid: string): string | undefined {
  const value = process.env[`DEVICE_MASTER_KEY_${kid.toUpperCase()}`];
  return value && value.length >= 32 ? value : undefined;
}

function simApiFrom(client: TelnyxClient | undefined): SimApi | null {
  if (!client) return null;
  return {
    getSim: (id) => client.simCards.retrieve(id),
    getGroup: (id) => client.simCardGroups.retrieve(id),
    enable: (id) => client.simCards.actions.enable(id),
    disable: (id) => client.simCards.actions.disable(id),
    setStandby: (id) => client.simCards.actions.setStandby(id),
    listConnectivityLogs: async (id, limit) => {
      if (!client.simCards.listWirelessConnectivityLogs) throw new Error("this Telnyx client has no connectivity log call");
      // Awaiting the SDK's page promise yields the first page: an object with a `data` array.
      return await client.simCards.listWirelessConnectivityLogs(id, { "page[size]": limit });
    },
  };
}

export default {
  async fetch(req: Request, handlerEnv?: Partial<Env>): Promise<Response> {
    const url = new URL(req.url);
    if (url.pathname === "/health" || url.pathname.startsWith("/health/")) {
      return new Response("ok");
    }
    try {
      // Read each binding by name from whichever object has it (see telemetry-ingest).
      const ambient = ambientEnv as unknown as Partial<Env>;
      const env: Env = {
        FLEET_DEVICES: (handlerEnv?.FLEET_DEVICES ?? ambient.FLEET_DEVICES) as Env["FLEET_DEVICES"],
        FLEET_KV: (handlerEnv?.FLEET_KV ?? ambient.FLEET_KV) as Env["FLEET_KV"],
        TELNYX: handlerEnv?.TELNYX ?? ambient.TELNYX,
      };
      if (!env.FLEET_DEVICES || !env.FLEET_KV) {
        log("error", "bindings_missing", { devices: Boolean(env.FLEET_DEVICES), fleet_kv: Boolean(env.FLEET_KV) });
        return new Response(JSON.stringify({ ok: false, error: "bindings_missing" }), {
          status: 503,
          headers: { "content-type": "application/json" },
        });
      }
      registry ??= new Registry(env.FLEET_KV);
      return await handleApi(req, {
        devices: env.FLEET_DEVICES,
        registry,
        simApi: simApiFrom(env.TELNYX),
        masterKey,
        adminToken: process.env.FLEET_ADMIN_TOKEN,
        ingestUrl: process.env.INGEST_URL,
        defaultKid: process.env.DEFAULT_KID ?? "k1",
        fetch,
        now: Date.now,
        log,
      });
    } catch (err) {
      log("error", "unhandled", {
        path: url.pathname,
        error: err instanceof Error ? err.message : String(err),
      });
      return new Response(JSON.stringify({ ok: false, error: "internal" }), {
        status: 500,
        headers: { "content-type": "application/json" },
      });
    }
  },
};
