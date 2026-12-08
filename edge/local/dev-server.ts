/**
 * Local stand-in for the deployed backend: `npm run dev` in edge/.
 *
 * Runs the two real function entry points (ingest/src/index.ts and
 * api/src/index.ts) against the in-memory fakes in ./fakes.ts, so the device
 * agent, the simulator and the benchmark harness have something to talk to
 * with no Telnyx account and no Docker.
 *
 *   http://127.0.0.1:8787   telemetry-ingest   (POST /v1/telemetry)
 *   http://127.0.0.1:8788   fleet-api          (dashboard, /v1/..., /metrics)
 *
 * State lives in memory and is gone when the process exits. This is a
 * development convenience, not a deployment target: the real thing is
 * `telnyx-edge ship`, and `telnyx-edge dev` is the higher-fidelity local run.
 */
import * as http from "node:http";
import { FakeActorRuntime, FakeKv, FakeSimApi } from "./fakes";

const INGEST_PORT = Number(process.env.INGEST_PORT ?? 8787);
const API_PORT = Number(process.env.API_PORT ?? 8788);
const HOST = process.env.HOST ?? "127.0.0.1";

// Deliberately weak, fixed development credentials. The deployed functions
// read these from Telnyx secrets; these values exist nowhere but here.
process.env.DEVICE_MASTER_KEY_K1 ??= "local-dev-master-key-never-deploy-this-0000";
process.env.FLEET_ADMIN_TOKEN ??= "local-dev-admin-token";
process.env.INGEST_URL ??= `http://${HOST}:${INGEST_PORT}`;

const DEV_SIM_ID = "00000000-0000-4000-8000-000000000001";
const DEV_DEVICE_ID = process.env.DEV_DEVICE_ID ?? "dev-device-01";

type FetchHandler = { fetch(req: Request, env: unknown): Promise<Response> };

async function toRequest(req: http.IncomingMessage, base: string): Promise<Request> {
  const chunks: Buffer[] = [];
  for await (const chunk of req) chunks.push(chunk as Buffer);
  const headers = new Headers();
  for (const [k, v] of Object.entries(req.headers)) {
    if (typeof v === "string") headers.set(k, v);
    else if (Array.isArray(v)) headers.set(k, v.join(", "));
  }
  const method = req.method ?? "GET";
  const hasBody = method !== "GET" && method !== "HEAD";
  return new Request(new URL(req.url ?? "/", base), {
    method,
    headers,
    ...(hasBody ? { body: Buffer.concat(chunks) } : {}),
  });
}

function serve(port: number, handle: (req: Request) => Promise<Response>): Promise<http.Server> {
  const server = http.createServer(async (req, res) => {
    try {
      const response = await handle(await toRequest(req, `http://${HOST}:${port}`));
      const body = Buffer.from(await response.arrayBuffer());
      const headers: Record<string, string> = {};
      response.headers.forEach((v, k) => {
        headers[k] = v;
      });
      headers["content-length"] = String(body.length);
      res.writeHead(response.status, headers);
      res.end(body);
    } catch (err) {
      res.writeHead(500, { "content-type": "application/json" });
      res.end(JSON.stringify({ ok: false, error: "dev_server", detail: String(err) }));
    }
  });
  // Devices hold connections open between reports; let them.
  server.keepAliveTimeout = 120_000;
  return new Promise((resolve) => server.listen(port, HOST, () => resolve(server)));
}

async function main(): Promise<void> {
  // Import after the environment is set: the entry points read it at call time,
  // but keeping the order explicit avoids surprises.
  const ingest = (await import("../ingest/src/index")) as unknown as {
    default: FetchHandler;
    Device: new (ctx: unknown, env: unknown) => object;
  };
  const api = (await import("../api/src/index")) as unknown as { default: FetchHandler };

  const actors = new FakeActorRuntime(ingest.Device);
  const kv = new FakeKv();
  const sims = new FakeSimApi();
  const devSim = sims.add({
    id: DEV_SIM_ID,
    status: "enabled",
    live_data_session: "connected",
    consumed_mb: 1.25,
    limit_mb: 100,
  });
  actors.start();

  const telnyx = {
    simCards: {
      retrieve: (id: string) => sims.getSim(id),
      listWirelessConnectivityLogs: (id: string, query?: { "page[size]"?: number }) =>
        sims.listConnectivityLogs(id, query?.["page[size]"] ?? 20),
      actions: {
        enable: (id: string) => sims.enable(id),
        disable: (id: string) => sims.disable(id),
        setStandby: (id: string) => sims.setStandby(id),
      },
    },
    simCardGroups: { retrieve: () => sims.getGroup() },
  };
  // One actor namespace handed to both functions: the local form of a shared actor.
  const devices = actors.namespace();
  const ingestEnv = { DEVICES: devices, FLEET_KV: kv };
  const apiEnv = { FLEET_DEVICES: devices, FLEET_KV: kv, TELNYX: telnyx };

  await serve(INGEST_PORT, (req) => ingest.default.fetch(req, ingestEnv));
  await serve(API_PORT, async (req) => {
    const url = new URL(req.url);
    // Dev-only: change the fake SIM to rehearse SIM-side failures without a real one.
    //   curl -X POST :8788/_dev/sim -d '{"status":"disabled"}'
    //   curl -X POST :8788/_dev/sim -d '{"consumed_mb":100}'
    //   curl -X POST :8788/_dev/sim -d '{"live_data_session":"disconnected"}'
    if (url.pathname === "/_dev/sim" && req.method === "POST") {
      Object.assign(devSim, JSON.parse((await req.text()) || "{}"));
      await kv.delete(`sim/${DEV_SIM_ID}`);
      return Response.json({ ok: true, sim: devSim });
    }
    return api.default.fetch(req, apiEnv);
  });

  // Provision one device through the real admin API so there is something to send as.
  const provision = await api.default.fetch(
    new Request(`http://${HOST}:${API_PORT}/v1/devices/${DEV_DEVICE_ID}/provision`, {
      method: "POST",
      headers: { authorization: `Bearer ${process.env.FLEET_ADMIN_TOKEN}`, "content-type": "application/json" },
      body: JSON.stringify({ sim_card_id: DEV_SIM_ID, label: "local development device" }),
    }),
    apiEnv,
  );
  const { secret } = (await provision.json()) as { secret: string };

  const banner = [
    "",
    "FieldLink local backend (in-memory fakes; not the Telnyx platform)",
    `  ingest     http://${HOST}:${INGEST_PORT}/v1/telemetry`,
    `  dashboard  http://${HOST}:${API_PORT}/#token=${process.env.FLEET_ADMIN_TOKEN}`,
    `  metrics    curl -H 'authorization: Bearer ${process.env.FLEET_ADMIN_TOKEN}' http://${HOST}:${API_PORT}/metrics`,
    "",
    "Environment for the device agent, simulator and benchmark:",
    `  export INGEST_URL=http://${HOST}:${INGEST_PORT}`,
    `  export FLEET_API_URL=http://${HOST}:${API_PORT}`,
    `  export FLEET_ADMIN_TOKEN=${process.env.FLEET_ADMIN_TOKEN}`,
    `  export DEVICE_ID=${DEV_DEVICE_ID}`,
    `  export DEVICE_SECRET=${secret}`,
    "",
  ];
  // Plain text on stderr so stdout stays pure JSON log lines.
  process.stderr.write(`${banner.join("\n")}\n`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
