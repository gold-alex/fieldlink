/**
 * fleet-api — the query, admin and observability path.
 *
 * Reads the same Device actor instances that telemetry-ingest writes (a
 * shared actor: this function declares the type under its own binding and
 * ships no class), plus the KV registry and the Wireless API.
 *
 *   GET    /                              live dashboard (the page is public, its data is not)
 *   GET    /v1/fleet                      every device: state, SIM, verdict
 *   GET    /v1/devices/:id                one device: summary, window, events, commands, SIM
 *   GET    /v1/devices/:id/diagnose       device vs SIM vs network vs backend
 *   POST   /v1/devices/:id/provision      register a device, returns its secret
 *   POST   /v1/devices/:id/rotate         new secret for one device, old one stops working
 *   PATCH  /v1/devices/:id                enable/disable, change sim_card_id or label
 *   DELETE /v1/devices/:id                deregister and wipe the actor
 *   POST   /v1/devices/:id/commands       queue a downlink command
 *   POST   /v1/devices/:id/sim/:action    enable | disable | standby the SIM
 *   GET    /v1/config, PUT /v1/config     thresholds and flags in KV
 *   GET    /v1/canary                     end-to-end probe of the ingest path
 *   GET    /metrics                       Prometheus text
 *
 * Everything except / and /health requires `Authorization: Bearer <FLEET_ADMIN_TOKEN>`.
 */
import {
  COMMAND_NAME_RE,
  type DeviceNamespaceLike,
  type DeviceSnapshot,
  commandArgsError,
} from "./actor-contract";
import { KID_RE, authHeader, deriveDeviceSecret, tokensEqual } from "./auth";
import { type FleetConfig, parseConfig } from "./config";
import { DASHBOARD_HTML } from "./dashboard";
import { type CanaryResult, type Diagnosis, diagnose } from "./diagnose";
import { type Logger } from "./log";
import { renderMetrics } from "./metrics";
import { DEVICE_ID_RE } from "./protocol";
import { type DeviceRecord, type Registry } from "./registry";
import { type SimApi, type SimSnapshot, fetchSimSnapshot, toSimSessions } from "./sim";

/** Synthetic device the canary reports as. Excluded from fleet views and metrics. */
export const CANARY_ID = "canary";
const CANARY_CACHE_MS = 20_000;
const CANARY_TIMEOUT_MS = 8_000;
const SIM_ID_RE = /^[A-Za-z0-9-]{8,64}$/;

export interface ApiDeps {
  devices: DeviceNamespaceLike;
  registry: Registry;
  /** null when the function has no Telnyx API binding. */
  simApi: SimApi | null;
  masterKey(kid: string): string | undefined;
  adminToken: string | undefined;
  /** Public base URL of telemetry-ingest, for the canary. */
  ingestUrl: string | undefined;
  defaultKid: string;
  fetch: typeof fetch;
  now(): number;
  log: Logger;
}

let canaryCache: { at: number; result: CanaryResult } | null = null;
/** Test hook. */
export function resetCanaryCache(): void {
  canaryCache = null;
}

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store", ...headers },
  });
}

const errorBody = (error: string, detail?: string) => ({ ok: false, error, ...(detail ? { detail } : {}) });

async function readJson(req: Request): Promise<Record<string, unknown> | null> {
  try {
    const v: unknown = JSON.parse((await req.text()) || "{}");
    return typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------------------
// SIM state
// ---------------------------------------------------------------------------

async function loadSim(
  deps: ApiDeps,
  simCardId: string | null,
  fresh: boolean,
): Promise<{ sim: SimSnapshot | null; error: string | null }> {
  if (!simCardId) return { sim: null, error: "device has no sim_card_id in the registry" };
  if (!fresh) {
    const cached = await deps.registry.getCachedSim(simCardId).catch(() => null);
    if (cached) return { sim: cached, error: null };
  }
  if (!deps.simApi) return { sim: null, error: "Telnyx API binding is not configured" };
  try {
    const sim = await fetchSimSnapshot(deps.simApi, simCardId, deps.now());
    await deps.registry.putCachedSim(sim).catch(() => {});
    return { sim, error: null };
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    deps.log("warn", "sim_fetch_failed", { sim_card_id: simCardId, error: message });
    return { sim: null, error: `Wireless API call failed: ${message}` };
  }
}

// ---------------------------------------------------------------------------
// Canary: one signed request through the public ingest URL
// ---------------------------------------------------------------------------

/**
 * Proves the whole ingest path right now: DNS, TLS, routing, the function,
 * KV, signature verification and an actor turn. It is the signal that tells
 * "ingest is broken" apart from "that device is silent".
 */
export async function runCanary(deps: ApiDeps, force = false): Promise<CanaryResult> {
  const started = deps.now();
  if (!force && canaryCache && started - canaryCache.at < CANARY_CACHE_MS) return canaryCache.result;

  const finish = (ok: boolean, detail: string, latency: number | null): CanaryResult => {
    const result = { ok, detail, latency_ms: latency };
    canaryCache = { at: deps.now(), result };
    deps.log(ok ? "info" : "error", "canary", { ...result });
    return result;
  };

  if (!deps.ingestUrl) return finish(false, "INGEST_URL is not configured on fleet-api", null);
  const master = deps.masterKey(deps.defaultKid);
  if (!master) return finish(false, `master key for kid '${deps.defaultKid}' is not configured`, null);

  try {
    let record = await deps.registry.readDevice(CANARY_ID);
    if (!record) {
      record = {
        device_id: CANARY_ID,
        sim_card_id: null,
        enabled: true,
        kid: deps.defaultKid,
        key_gen: 1,
        label: "synthetic ingest probe (not a device)",
        created_ms: started,
        updated_ms: started,
      };
      await deps.registry.putDevice(record);
    }
    const secret = deriveDeviceSecret(master, CANARY_ID, record.key_gen);
    // Wall-clock ms as seq: unique and increasing without keeping a counter.
    const body = JSON.stringify({
      v: 1,
      device_id: CANARY_ID,
      sent_ts: started,
      readings: [{ seq: started, ts: started, temp_c: 0, on_mains: true }],
    });
    const res = await deps.fetch(`${deps.ingestUrl.replace(/\/+$/, "")}/v1/telemetry`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: authHeader(secret, CANARY_ID, record.kid, body),
      },
      body,
      signal: AbortSignal.timeout(CANARY_TIMEOUT_MS),
    });
    const latency = deps.now() - started;
    const text = await res.text();
    if (res.status !== 200) return finish(false, `ingest returned HTTP ${res.status}: ${text.slice(0, 160)}`, latency);
    const parsed = JSON.parse(text) as { ok?: boolean; accepted?: number; duplicate?: number };
    if (parsed.ok !== true || (parsed.accepted ?? 0) + (parsed.duplicate ?? 0) < 1) {
      return finish(false, `ingest answered 200 but did not process the probe: ${text.slice(0, 160)}`, latency);
    }
    return finish(true, `signed probe accepted end to end in ${latency} ms`, latency);
  } catch (err) {
    return finish(false, `probe failed: ${err instanceof Error ? err.message : String(err)}`, deps.now() - started);
  }
}

// ---------------------------------------------------------------------------
// Fleet view
// ---------------------------------------------------------------------------

export interface FleetRow {
  device: DeviceRecord;
  snapshot: DeviceSnapshot;
  sim: SimSnapshot | null;
  sim_error: string | null;
  diagnosis: Diagnosis;
}

async function buildRow(
  deps: ApiDeps,
  record: DeviceRecord,
  config: FleetConfig,
  canary: CanaryResult | null,
  freshSim: boolean,
): Promise<FleetRow> {
  const now = deps.now();
  const [snapshot, simResult] = await Promise.all([
    deps.devices.idFromName(record.device_id).snapshot(now),
    loadSim(deps, record.sim_card_id, freshSim),
  ]);
  const diagnosis = diagnose({
    summary: snapshot.summary,
    sim: simResult.sim,
    sim_error: simResult.error,
    canary,
    config,
    now_ms: now,
  });
  return { device: record, snapshot, sim: simResult.sim, sim_error: simResult.error, diagnosis };
}

async function buildFleet(deps: ApiDeps, canary: CanaryResult | null): Promise<FleetRow[]> {
  const { config } = await deps.registry.getConfig();
  const ids = (await deps.registry.listDeviceIds()).filter((id) => id !== CANARY_ID);
  const rows: FleetRow[] = [];
  const CONCURRENCY = 16;
  for (let i = 0; i < ids.length; i += CONCURRENCY) {
    const chunk = await Promise.all(
      ids.slice(i, i + CONCURRENCY).map(async (id) => {
        const record = await deps.registry.readDevice(id);
        return record ? buildRow(deps, record, config, canary, false) : null;
      }),
    );
    for (const row of chunk) if (row) rows.push(row);
  }
  return rows;
}

// ---------------------------------------------------------------------------
// Router
// ---------------------------------------------------------------------------

export async function handleApi(req: Request, deps: ApiDeps): Promise<Response> {
  const url = new URL(req.url);
  const path = url.pathname.replace(/\/+$/, "") || "/";
  const method = req.method;

  if (path === "/" && method === "GET") {
    return new Response(DASHBOARD_HTML, {
      headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" },
    });
  }

  // Fail closed: with no token configured, nothing below is reachable.
  if (!deps.adminToken) return json(503, errorBody("admin_token_not_configured"));
  const bearer = /^Bearer (.+)$/.exec(req.headers.get("authorization") ?? "")?.[1];
  if (!bearer || !tokensEqual(bearer, deps.adminToken)) {
    return json(401, errorBody("unauthorized"), { "www-authenticate": "Bearer" });
  }

  if (path === "/v1/fleet" && method === "GET") {
    const canary = url.searchParams.get("canary") === "0" ? null : await runCanary(deps);
    const rows = await buildFleet(deps, canary);
    const { config, problems } = await deps.registry.getConfig();
    return json(200, {
      ok: true,
      at_ms: deps.now(),
      canary,
      config,
      config_problems: problems,
      devices: rows.map((r) => ({
        device: r.device,
        summary: r.snapshot.summary,
        window: r.snapshot.window.map((e) => ({
          seq: e.seq,
          ts: e.ts_adj,
          temp_c: e.temp_c,
          on_mains: e.on_mains,
          lag_ms: e.lag_ms,
        })),
        events: r.snapshot.events.slice(-12),
        sim: r.sim,
        sim_error: r.sim_error,
        diagnosis: r.diagnosis,
      })),
    });
  }

  if (path === "/metrics" && method === "GET") {
    const canary = await runCanary(deps);
    const rows = await buildFleet(deps, canary);
    return new Response(
      renderMetrics(
        rows.map((r) => ({ summary: r.snapshot.summary, sim: r.sim, verdict: r.diagnosis.verdict })),
        canary,
      ),
      { headers: { "content-type": "text/plain; version=0.0.4; charset=utf-8", "cache-control": "no-store" } },
    );
  }

  if (path === "/v1/canary" && method === "GET") {
    return json(200, { ok: true, canary: await runCanary(deps, true) });
  }

  if (path === "/v1/config") {
    if (method === "GET") {
      const { config, problems } = await deps.registry.getConfig();
      return json(200, { ok: true, config, problems });
    }
    if (method === "PUT") {
      const body = await readJson(req);
      if (!body) return json(400, errorBody("malformed_json"));
      // Merge over the stored config so a PUT of one field changes one field.
      const current = (await deps.registry.getConfig()).config;
      const merged = {
        ...current,
        ...body,
        flags: { ...current.flags, ...(typeof body.flags === "object" && body.flags !== null ? body.flags : {}) },
      };
      const { config, problems } = parseConfig(JSON.stringify(merged));
      if (problems.length > 0) return json(400, { ...errorBody("invalid_config"), problems });
      await deps.registry.putConfig(config);
      deps.log("info", "config_updated", { changed: Object.keys(body) });
      return json(200, { ok: true, config });
    }
    return json(405, errorBody("method_not_allowed"));
  }

  const m = /^\/v1\/devices\/([^/]+)(?:\/(.+))?$/.exec(path);
  if (!m) return json(404, errorBody("not_found"));
  const deviceId = decodeURIComponent(m[1] as string);
  const sub = m[2] ?? "";
  if (!DEVICE_ID_RE.test(deviceId)) return json(400, errorBody("invalid_device_id"));
  const stub = deps.devices.idFromName(deviceId);

  // --- provisioning ---------------------------------------------------------
  if ((sub === "provision" || sub === "rotate") && method === "POST") {
    const body = (await readJson(req)) ?? {};
    const existing = await deps.registry.readDevice(deviceId);
    if (sub === "rotate" && !existing) return json(404, errorBody("unknown_device"));
    const kid = typeof body.kid === "string" ? body.kid : (existing?.kid ?? deps.defaultKid);
    if (!KID_RE.test(kid)) return json(400, errorBody("invalid_kid"));
    const master = deps.masterKey(kid);
    if (!master) return json(503, errorBody("key_unavailable", `no master key configured for kid '${kid}'`));
    const simCardId =
      body.sim_card_id === undefined ? (existing?.sim_card_id ?? null) : (body.sim_card_id as string | null);
    if (simCardId !== null && (typeof simCardId !== "string" || !SIM_ID_RE.test(simCardId))) {
      return json(400, errorBody("invalid_sim_card_id"));
    }
    const now = deps.now();
    const record: DeviceRecord = {
      device_id: deviceId,
      sim_card_id: simCardId,
      enabled: existing?.enabled ?? true,
      kid,
      key_gen: sub === "rotate" ? (existing as DeviceRecord).key_gen + 1 : (existing?.key_gen ?? 1),
      ...(typeof body.label === "string"
        ? { label: body.label.slice(0, 80) }
        : existing?.label
          ? { label: existing.label }
          : {}),
      created_ms: existing?.created_ms ?? now,
      updated_ms: now,
    };
    await deps.registry.putDevice(record);
    deps.log("info", sub === "rotate" ? "device_key_rotated" : "device_provisioned", {
      device_id: deviceId,
      kid,
      key_gen: record.key_gen,
      sim_card_id: simCardId,
    });
    return json(200, {
      ok: true,
      device: record,
      // Shown once here; it is derived, never stored, so it can always be re-derived.
      secret: deriveDeviceSecret(master, deviceId, record.key_gen),
      note:
        sub === "rotate"
          ? "The previous secret stops verifying once ingest's registry cache expires (30 s)."
          : "Put this in the device's DEVICE_SECRET. It is derived from the master key and is not stored anywhere.",
    });
  }

  const record = await deps.registry.readDevice(deviceId);
  if (!record) return json(404, errorBody("unknown_device"));

  if (sub === "" && method === "GET") {
    const [snapshot, sim] = await Promise.all([
      stub.snapshot(deps.now()),
      loadSim(deps, record.sim_card_id, url.searchParams.get("sim") === "fresh"),
    ]);
    return json(200, { ok: true, device: record, ...snapshot, sim: sim.sim, sim_error: sim.error });
  }

  if (sub === "" && method === "PATCH") {
    const body = await readJson(req);
    if (!body) return json(400, errorBody("malformed_json"));
    const next: DeviceRecord = { ...record, updated_ms: deps.now() };
    if (body.enabled !== undefined) {
      if (typeof body.enabled !== "boolean") return json(400, errorBody("enabled must be boolean"));
      next.enabled = body.enabled;
    }
    if (body.sim_card_id !== undefined) {
      if (body.sim_card_id !== null && (typeof body.sim_card_id !== "string" || !SIM_ID_RE.test(body.sim_card_id))) {
        return json(400, errorBody("invalid_sim_card_id"));
      }
      next.sim_card_id = body.sim_card_id as string | null;
    }
    if (typeof body.label === "string") next.label = body.label.slice(0, 80);
    await deps.registry.putDevice(next);
    deps.log("info", "device_updated", { device_id: deviceId, enabled: next.enabled, sim_card_id: next.sim_card_id });
    return json(200, { ok: true, device: next });
  }

  if (sub === "" && method === "DELETE") {
    await deps.registry.deleteDevice(deviceId);
    await stub.wipe();
    deps.log("info", "device_deleted", { device_id: deviceId });
    return json(200, { ok: true });
  }

  if (sub === "diagnose" && method === "GET") {
    const { config } = await deps.registry.getConfig();
    const canary = await runCanary(deps, url.searchParams.get("canary") === "fresh");
    // Always a live Wireless API read here: a cached "enabled" would be the wrong answer.
    const row = await buildRow(deps, record, config, canary, true);
    deps.log("info", "diagnose", {
      device_id: deviceId,
      verdict: row.diagnosis.verdict,
      layer: row.diagnosis.layer,
      confidence: row.diagnosis.confidence,
    });
    return json(200, {
      ok: true,
      device_id: deviceId,
      at_ms: deps.now(),
      ...row.diagnosis,
      sim: row.sim,
      staleness_s: row.snapshot.summary.staleness_s,
    });
  }

  if (sub === "commands" && method === "POST") {
    const body = await readJson(req);
    if (!body) return json(400, errorBody("malformed_json"));
    const name = body.name;
    const args = body.args ?? {};
    if (typeof name !== "string" || !COMMAND_NAME_RE.test(name)) return json(400, errorBody("invalid_command_name"));
    const argError = commandArgsError(args);
    if (argError) return json(400, errorBody("invalid_command_args", argError));
    const command = await stub.enqueueCommand(name, args as Record<string, string | number | boolean>, deps.now());
    return json(202, { ok: true, command, note: "Delivered in the device's next ingest response." });
  }

  if (sub === "sim/sessions" && method === "GET") {
    // What the mobile network recorded for this SIM: registrations and data
    // sessions, with radio technology, serving network and APN. The device
    // cannot fake any of it, which makes it the evidence for "this traffic
    // really used the SIM" and for "which network was it on".
    if (!record.sim_card_id) return json(409, errorBody("no_sim", "device has no sim_card_id"));
    if (!deps.simApi?.listConnectivityLogs) return json(503, errorBody("telnyx_binding_not_configured"));
    const wanted = Number.parseInt(url.searchParams.get("limit") ?? "20", 10);
    const limit = Number.isFinite(wanted) ? Math.min(Math.max(wanted, 1), 100) : 20;
    try {
      const sessions = toSimSessions(await deps.simApi.listConnectivityLogs(record.sim_card_id, limit));
      return json(200, { ok: true, device_id: deviceId, sim_card_id: record.sim_card_id, at_ms: deps.now(), sessions });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      deps.log("error", "sim_sessions_failed", { device_id: deviceId, error: message });
      return json(502, errorBody("wireless_api_error", message));
    }
  }

  const simAction = /^sim\/(enable|disable|standby)$/.exec(sub)?.[1];
  if (simAction && method === "POST") {
    if (!record.sim_card_id) return json(409, errorBody("no_sim", "device has no sim_card_id"));
    if (!deps.simApi) return json(503, errorBody("telnyx_binding_not_configured"));
    try {
      if (simAction === "enable") await deps.simApi.enable(record.sim_card_id);
      else if (simAction === "disable") await deps.simApi.disable(record.sim_card_id);
      else await deps.simApi.setStandby(record.sim_card_id);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      deps.log("error", "sim_action_failed", { device_id: deviceId, action: simAction, error: message });
      return json(502, errorBody("wireless_api_error", message));
    }
    await deps.registry.dropCachedSim(record.sim_card_id).catch(() => {});
    deps.log("warn", "sim_action", { device_id: deviceId, sim_card_id: record.sim_card_id, action: simAction });
    return json(202, {
      ok: true,
      action: simAction,
      sim_card_id: record.sim_card_id,
      note: "SIM state changes are asynchronous; poll /diagnose to watch the status move.",
    });
  }

  return json(404, errorBody("not_found"));
}
