import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CANARY_ID } from "../shared/src/api-handler";
import { DEFAULT_CONFIG, offlineAfterMs } from "../shared/src/config";
import { type Diagnosis } from "../shared/src/diagnose";
import { type Reading } from "../shared/src/protocol";
import { SIM_CACHE_TTL_S } from "../shared/src/registry";
import { SIM_ID, T0, makeStack, reading } from "./helpers";

type Json = Record<string, unknown>;
const SILENT_MS = offlineAfterMs(DEFAULT_CONFIG) + 1000;

describe("fleet-api", () => {
  beforeEach(() => {
    vi.spyOn(console, "log").mockImplementation(() => {});
  });
  afterEach(() => {
    vi.restoreAllMocks();
  });

  const stackWithDevice = async () => {
    const s = makeStack();
    s.sims.add({ id: SIM_ID, status: "enabled", live_data_session: "connected", consumed_mb: 3.5, limit_mb: 50 });
    const secret = await s.provision("d1");
    const diagnose = async () =>
      (await (await s.api("GET", "/v1/devices/d1/diagnose?canary=fresh")).json()) as Diagnosis & Json;
    return { ...s, secret, diagnose };
  };

  describe("access control", () => {
    it("serves the dashboard shell publicly and nothing else", async () => {
      const s = makeStack();
      const page = await s.api("GET", "/", undefined, null);
      expect(page.status).toBe(200);
      expect(page.headers.get("content-type")).toContain("text/html");
      expect(await page.text()).toContain("FieldLink fleet");
      for (const path of ["/v1/fleet", "/metrics", "/v1/config", "/v1/devices/d1", "/v1/canary"]) {
        expect((await s.api("GET", path, undefined, null)).status, path).toBe(401);
        expect((await s.api("GET", path, undefined, "wrong-token")).status, path).toBe(401);
      }
    });

    it("fails closed when no admin token is configured", async () => {
      const s = makeStack();
      s.apiDeps.adminToken = undefined;
      expect((await s.api("GET", "/v1/fleet")).status).toBe(503);
    });
  });

  describe("provisioning", () => {
    it("registers a device in KV with its SIM and returns a working secret", async () => {
      const s = makeStack();
      const res = (await (
        await s.api("POST", "/v1/devices/d1/provision", { sim_card_id: SIM_ID, label: "bench unit" })
      ).json()) as { secret: string; device: Json };
      expect(res.device).toMatchObject({ device_id: "d1", sim_card_id: SIM_ID, enabled: true, kid: "k1", key_gen: 1 });
      expect(JSON.parse((await s.kv.get("device/d1")) as string)).toMatchObject({ sim_card_id: SIM_ID });
      expect((await s.send("d1", res.secret, [reading(0, T0)])).status).toBe(200);
      // Provisioning again is idempotent: same generation, same secret.
      const again = (await (await s.api("POST", "/v1/devices/d1/provision", {})).json()) as { secret: string; device: Json };
      expect(again.secret).toBe(res.secret);
      expect(again.device).toMatchObject({ sim_card_id: SIM_ID, label: "bench unit" });
    });

    it("validates ids", async () => {
      const s = makeStack();
      expect((await s.api("POST", "/v1/devices/bad%20id/provision", {})).status).toBe(400);
      expect((await s.api("POST", "/v1/devices/d1/provision", { sim_card_id: "x" })).status).toBe(400);
      expect((await s.api("POST", "/v1/devices/d1/rotate")).status).toBe(404);
      expect((await s.api("GET", "/v1/devices/nope")).status).toBe(404);
    });

    it("deleting a device removes the registry entry and wipes the actor", async () => {
      const { api, send, secret, ingestDeps, kv } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0)]);
      expect((await api("DELETE", "/v1/devices/d1")).status).toBe(200);
      expect(await kv.get("device/d1")).toBeNull();
      expect((await ingestDeps.devices.idFromName("d1").snapshot(T0)).exists).toBe(false);
    });
  });

  describe("shared actor", () => {
    it("reads through fleet-api what was written through ingest", async () => {
      const { api, send, secret } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0, { temp_c: 22.5, battery_pct: 91 }), reading(1, T0 + 10_000)]);
      const res = (await (await api("GET", "/v1/devices/d1")).json()) as Json & {
        summary: { max_seq: number; counters: Json };
        window: Json[];
        sim: Json;
      };
      expect(res.exists).toBe(true);
      expect(res.summary.max_seq).toBe(1);
      expect(res.summary.counters).toMatchObject({ accepted: 2 });
      expect(res.window).toHaveLength(2);
      expect(res.sim).toMatchObject({ status: "enabled", consumed_mb: 3.5, limit_mb: 50, used_pct: 7 });
    });

    it("carries humidity_pct and pressure_hpa through to the fleet window, present or absent", async () => {
      const { api, send, secret } = await stackWithDevice();
      const bme280: Reading = { seq: 0, ts: T0, temp_c: 22.5, humidity_pct: 45.5, pressure_hpa: 1013.2 };
      await send("d1", secret, [bme280, reading(1, T0 + 10_000)]);
      const fleet = (await (await api("GET", "/v1/fleet")).json()) as { devices: { window: Json[] }[] };
      const w = fleet.devices[0]?.window;
      expect(w).toHaveLength(2);
      expect(w?.[0]).toMatchObject({ seq: 0, temp_c: 22.5, humidity_pct: 45.5, pressure_hpa: 1013.2 });
      expect(w?.[0]).not.toHaveProperty("on_mains");
      expect(w?.[1]).toMatchObject({ seq: 1, on_mains: true });
      expect(w?.[1]).not.toHaveProperty("humidity_pct");
      expect(w?.[1]).not.toHaveProperty("pressure_hpa");
    });
  });

  describe("diagnosis: device health vs connectivity health", () => {
    it("healthy while the device is reporting", async () => {
      const { send, secret, diagnose } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0)]);
      const d = await diagnose();
      expect(d).toMatchObject({ verdict: "healthy", layer: "none", confidence: "high" });
      expect(d.evidence.map((e) => [e.check, e.ok])).toEqual([
        ["device.last_seen", true],
        ["ingest.canary", true],
        ["registry.device", true],
        ["sim.status", true],
        ["sim.live_data_session", true],
        ["sim.data_usage", true],
      ]);
    });

    it("never_seen for a registered device with no readings", async () => {
      const { diagnose } = await stackWithDevice();
      expect(await diagnose()).toMatchObject({ verdict: "never_seen", layer: "device" });
    });

    it("device_silent when SIM and ingest are fine but readings stopped", async () => {
      const { send, secret, diagnose, clock } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0)]);
      clock.advance(SILENT_MS);
      expect(await diagnose()).toMatchObject({ verdict: "device_silent", layer: "device", confidence: "high" });
    });

    it("sim_not_enabled when the SIM was disabled: same silence, different owner", async () => {
      const { api, send, secret, diagnose, clock } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0)]);
      expect((await api("POST", "/v1/devices/d1/sim/disable")).status).toBe(202);
      clock.advance(SILENT_MS);
      const d = await diagnose();
      expect(d).toMatchObject({ verdict: "sim_not_enabled", layer: "sim" });
      expect(d.summary).toContain("disabled");

      await api("POST", "/v1/devices/d1/sim/enable");
      await send("d1", secret, [reading(1, clock.now())]);
      expect(await diagnose()).toMatchObject({ verdict: "healthy" });
    });

    // Seen on the real SIM on 2026-12-09: a SIM put in standby kept its data session, the device
    // kept reporting, and Telnyx set it back to enabled when it next attached. Standby is not a
    // cut-off, so a silent device on a standby SIM must not be blamed on the SIM.
    it("a SIM in standby is not blamed for a silent device: it can still connect", async () => {
      const { api, send, secret, diagnose, clock } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0)]);
      expect((await api("POST", "/v1/devices/d1/sim/standby")).status).toBe(202);
      clock.advance(SILENT_MS);
      const d = await diagnose();
      expect(d).toMatchObject({ verdict: "device_silent", layer: "device" });
      const status = (d.evidence as { check: string; ok: boolean; detail: string }[]).find((e) => e.check === "sim.status");
      expect(status).toMatchObject({ ok: true });
      expect(status?.detail).toContain("standby");
    });

    it("no warning when readings arrive over a SIM in standby with a live session", async () => {
      const { api, send, secret, diagnose } = await stackWithDevice();
      expect((await api("POST", "/v1/devices/d1/sim/standby")).status).toBe(202);
      await send("d1", secret, [reading(0, T0)]);
      const d = await diagnose();
      expect(d).toMatchObject({ verdict: "healthy" });
      expect(JSON.stringify(d.warnings ?? [])).not.toContain("standby");
    });

    it("sim_data_exhausted when the SIM hit its data limit", async () => {
      const { send, secret, diagnose, clock, sims } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0)]);
      (sims.sims.get(SIM_ID) as { consumed_mb: number }).consumed_mb = 50;
      clock.advance(SILENT_MS);
      const d = await diagnose();
      expect(d).toMatchObject({ verdict: "sim_data_exhausted", layer: "sim" });
      expect((d.sim as Json).status).toBe("data_limit_exceeded");
    });

    it("no_data_session when the SIM is enabled but nothing is attached", async () => {
      const { send, secret, diagnose, clock, sims } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0)]);
      (sims.sims.get(SIM_ID) as { live_data_session: string }).live_data_session = "disconnected";
      clock.advance(SILENT_MS);
      expect(await diagnose()).toMatchObject({ verdict: "no_data_session", layer: "network" });
    });

    it("ingest_down when the canary cannot get a reading through, whatever the SIM says", async () => {
      const { send, secret, diagnose, clock, apiDeps } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0)]);
      apiDeps.fetch = (async () => new Response("bad gateway", { status: 502 })) as typeof fetch;
      clock.advance(SILENT_MS);
      const d = await diagnose();
      expect(d).toMatchObject({ verdict: "ingest_down", layer: "backend" });
      expect(d.evidence.find((e) => e.check === "ingest.canary")).toMatchObject({ ok: false });
    });

    it("says so, with low confidence, when the Wireless API cannot be reached", async () => {
      const { send, secret, diagnose, clock, sims } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0)]);
      clock.advance(SILENT_MS);
      sims.failNext = true;
      const d = await diagnose();
      expect(d).toMatchObject({ verdict: "device_silent", confidence: "low" });
      expect(d.evidence.find((e) => e.check === "sim.status")?.detail).toContain("Wireless API call failed");
    });

    it("flags telemetry that is arriving by some path other than its SIM", async () => {
      // The laptop quietly rejoined Wi-Fi: readings keep coming, the SIM carries nothing.
      const { send, secret, diagnose, sims } = await stackWithDevice();
      (sims.sims.get(SIM_ID) as { live_data_session: string }).live_data_session = "disconnected";
      await send("d1", secret, [reading(0, T0)]);
      const d = await diagnose();
      expect(d.verdict).toBe("healthy");
      expect(d.warnings.join(" ")).toContain("travelling over another network");
    });

    it("warns before the data runs out", async () => {
      const { send, secret, diagnose, sims } = await stackWithDevice();
      await send("d1", secret, [reading(0, T0)]);
      (sims.sims.get(SIM_ID) as { consumed_mb: number }).consumed_mb = 42;
      const d = await diagnose();
      expect(d.verdict).toBe("healthy");
      expect(d.warnings).toContain("SIM has used 84% of its data limit");
    });
  });

  describe("SIM status cache in KV", () => {
    it("serves the fleet view from KV and refreshes after the TTL", async () => {
      const { api, sims, clock } = await stackWithDevice();
      await api("GET", "/v1/fleet");
      await api("GET", "/v1/fleet");
      await api("GET", "/v1/devices/d1");
      expect(sims.calls).toBe(1);
      clock.advance(SIM_CACHE_TTL_S * 1000 + 1);
      await api("GET", "/v1/fleet");
      expect(sims.calls).toBe(2);
    });

    it("drops the cached status after a SIM action", async () => {
      const { api, sims } = await stackWithDevice();
      await api("GET", "/v1/fleet");
      await api("POST", "/v1/devices/d1/sim/disable");
      const fleet = (await (await api("GET", "/v1/fleet")).json()) as { devices: { sim: Json }[] };
      expect(fleet.devices[0]?.sim.status).toBe("disabled");
      expect(sims.calls).toBe(2);
    });
  });

  describe("SIM connectivity log", () => {
    it("returns what the network recorded, without the SIM's identifiers", async () => {
      const { api } = await stackWithDevice();
      const res = await api("GET", "/v1/devices/d1/sim/sessions?limit=1");
      expect(res.status).toBe(200);
      const body = (await res.json()) as { sim_card_id: string; sessions: Json[] };
      expect(body.sim_card_id).toBe(SIM_ID);
      expect(body.sessions).toEqual([
        expect.objectContaining({ type: "data", rat: "LTE", plmn: "310-260", apn: "data00.telnyx", ipv4: "100.64.0.7" }),
      ]);
      expect(JSON.stringify(body)).not.toMatch(/imsi|imei|310260000000001/);
    });

    it("needs the admin token and a mapped SIM", async () => {
      const stack = await stackWithDevice();
      expect((await stack.api("GET", "/v1/devices/d1/sim/sessions", undefined, "wrong")).status).toBe(401);
      await stack.provision("nosim", null);
      expect((await stack.api("GET", "/v1/devices/nosim/sim/sessions")).status).toBe(409);
    });
  });

  describe("canary", () => {
    it("sends a signed probe through ingest and stays out of fleet views", async () => {
      const { api, ingestDeps } = await stackWithDevice();
      const res = (await (await api("GET", "/v1/canary")).json()) as { canary: Json };
      expect(res.canary).toMatchObject({ ok: true });
      expect((await ingestDeps.devices.idFromName(CANARY_ID).snapshot(T0)).summary.counters.accepted).toBe(1);
      const fleet = (await (await api("GET", "/v1/fleet")).json()) as { devices: { device: Json }[] };
      expect(fleet.devices.map((d) => d.device.device_id)).toEqual(["d1"]);
    });

    it("reports a clear reason when it cannot run", async () => {
      const s = makeStack();
      s.apiDeps.ingestUrl = undefined;
      const res = (await (await s.api("GET", "/v1/canary")).json()) as { canary: Json };
      expect(res.canary).toMatchObject({ ok: false, ran: false });
      expect(res.canary.detail).toContain("INGEST_URL is not configured");
    });
  });

  describe("config", () => {
    it("changes one field and leaves the rest", async () => {
      const s = makeStack();
      const res = (await (await s.api("PUT", "/v1/config", { temp_high_c: 8, temp_clear_c: 6, flags: { watchdog: false } })).json()) as {
        config: typeof DEFAULT_CONFIG;
      };
      expect(res.config).toMatchObject({ temp_high_c: 8, temp_clear_c: 6, consecutive: 3 });
      expect(res.config.flags).toEqual({ watchdog: false, downlink: true, alerts: true });
      const read = (await (await s.api("GET", "/v1/config")).json()) as { config: typeof DEFAULT_CONFIG };
      expect(read.config.temp_high_c).toBe(8);
    });

    it("refuses invalid values instead of storing them", async () => {
      const s = makeStack();
      const res = await s.api("PUT", "/v1/config", { consecutive: 0 });
      expect(res.status).toBe(400);
      expect(await s.kv.get("config/fleet")).toBeNull();
    });
  });

  it("validates downlink commands", async () => {
    const { api } = await stackWithDevice();
    expect((await api("POST", "/v1/devices/d1/commands", { name: "Reboot Now" })).status).toBe(400);
    expect((await api("POST", "/v1/devices/d1/commands", { name: "ping", args: { a: { b: 1 } } })).status).toBe(400);
    expect((await api("POST", "/v1/devices/d1/commands", { name: "ping" })).status).toBe(202);
  });

  it("exposes Prometheus metrics for the fleet", async () => {
    const { api, send, secret } = await stackWithDevice();
    await send("d1", secret, [reading(0, T0), reading(1, T0), reading(3, T0)]);
    await send("d1", secret, [reading(1, T0)]);
    const res = await api("GET", "/metrics");
    expect(res.headers.get("content-type")).toContain("text/plain");
    const text = await res.text();
    for (const line of [
      'fieldlink_device_online{device_id="d1"} 1',
      'fieldlink_device_readings_total{device_id="d1",outcome="accepted"} 3',
      'fieldlink_device_readings_total{device_id="d1",outcome="duplicate"} 1',
      'fieldlink_device_duplicate_rate{device_id="d1"} 0.25',
      'fieldlink_device_gaps_open{device_id="d1"} 1',
      'fieldlink_device_verdict{device_id="d1",verdict="healthy"} 1',
      `fieldlink_sim_enabled{device_id="d1",sim_card_id="${SIM_ID}",status="enabled"} 1`,
      `fieldlink_sim_consumed_megabytes{device_id="d1",sim_card_id="${SIM_ID}"} 3.5`,
      "fieldlink_ingest_canary_ok 1",
      "# TYPE fieldlink_device_readings_total counter",
    ]) {
      expect(text).toContain(line);
    }
    expect(text).not.toContain(`device_id="${CANARY_ID}"`);
  });

  it("emits humidity and pressure gauges only for devices whose latest reading has them", async () => {
    const { api, send, secret, provision } = await stackWithDevice();
    const bme280: Reading = { seq: 0, ts: T0, temp_c: 22.61, humidity_pct: 33.1, pressure_hpa: 836.9 };
    await send("d1", secret, [bme280]);
    const secret2 = await provision("d2");
    await send("d2", secret2, [reading(0, T0)]);
    const text = await (await api("GET", "/metrics")).text();
    for (const line of [
      "# TYPE fieldlink_device_humidity_percent gauge",
      "# TYPE fieldlink_device_pressure_hpa gauge",
      'fieldlink_device_humidity_percent{device_id="d1"} 33.1',
      'fieldlink_device_pressure_hpa{device_id="d1"} 836.9',
    ]) {
      expect(text).toContain(line);
    }
    expect(text).not.toContain('fieldlink_device_humidity_percent{device_id="d2"}');
    expect(text).not.toContain('fieldlink_device_pressure_hpa{device_id="d2"}');
  });
});
