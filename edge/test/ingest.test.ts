import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { authHeader } from "../shared/src/auth";
import { CONFIG_KEY, DEFAULT_CONFIG } from "../shared/src/config";
import { MAX_BODY_BYTES } from "../shared/src/protocol";
import { CONFIG_CACHE_TTL_MS, REGISTRY_CACHE_TTL_MS } from "../shared/src/registry";
import { T0, makeStack, reading, secretFor } from "./helpers";

type Json = Record<string, unknown>;

describe("POST /v1/telemetry", () => {
  beforeEach(() => {
    vi.spyOn(console, "log").mockImplementation(() => {});
  });
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("accepts a signed reading and logs one structured line for the call", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    s.clock.advance(180); // the request took 180 ms to arrive
    const res = await s.send("d1", secret, [reading(0, T0, { temp_c: 22.5 })]);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, accepted: 1, duplicate: 0 });

    const line = s.logs.find((l) => l.evt === "ingest");
    expect(line).toMatchObject({
      level: "info",
      device_id: "d1",
      seq: 0,
      status: 200,
      outcome: "accepted",
      accepted: 1,
      duplicate: 0,
      rejected: 0,
      lag_ms: 180,
      kid: "k1",
    });
    expect(typeof line?.latency_ms).toBe("number");
    expect(typeof line?.req_id).toBe("string");
  });

  it("gives each request a short req_id of its own, whatever x-request-id says", async () => {
    // Edge Compute sets a 32-hex x-request-id on every request, and `telnyx-edge logs`
    // prints a value of that shape as "[redacted]". Adopting it made the ingest log
    // lines on the platform impossible to match to the req_id a device was given.
    const s = makeStack();
    const secret = await s.provision("d1");
    const platformId = "79fce4aa8538754779d89d0641fdaaef";
    const res = await s.post("d1", secret, "not json", { headers: { "x-request-id": platformId } });
    expect(res.status).toBe(400);
    const body = (await res.json()) as { req_id: string };
    expect(body.req_id).toMatch(/^[0-9a-f]{12}$/);
    expect(s.logs.some((l) => l.req_id === body.req_id)).toBe(true);
    expect(s.logs.some((l) => l.req_id === platformId)).toBe(false);
  });

  it("reports a retry as a duplicate, still with 200 so the device stops retrying", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    await s.send("d1", secret, [reading(4, T0)]);
    const res = await s.send("d1", secret, [reading(4, T0)]);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, accepted: 0, duplicate: 1 });
    expect(s.logs.filter((l) => l.evt === "ingest").at(-1)).toMatchObject({ outcome: "duplicate", seq: 4 });
  });

  it("accepts the good readings of a batch and names the bad one", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    const body = JSON.stringify({
      v: 1,
      device_id: "d1",
      sent_ts: T0,
      readings: [reading(0, T0), { seq: 1, ts: T0, temp_c: 999, on_mains: true }, reading(2, T0)],
    });
    const res = await s.post("d1", secret, body);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({
      ok: true,
      accepted: 2,
      duplicate: 0,
      rejected: [{ seq: 1, reason: "temp_c out of range [-90, 200]" }],
    });
    expect(s.logs.find((l) => l.evt === "ingest")).toMatchObject({
      outcome: "mixed",
      n: 3,
      seq_min: 0,
      seq_max: 2,
      rejected: 1,
    });
    const snap = await s.ingestDeps.devices.idFromName("d1").snapshot(T0);
    expect(snap.summary.counters).toMatchObject({ accepted: 2, rejected: 1 });
    // The device will never resend seq 1 (it dead-letters it), so it is not left open as a gap.
    expect(snap.summary.gaps_open).toBe(0);
    expect(snap.summary.counters.lost).toBe(0);
    expect(snap.events.some((e) => e.type === "gap_detected")).toBe(false);
  });

  describe("authentication", () => {
    it("answers every authentication failure identically and logs the real reason", async () => {
      const s = makeStack();
      s.masters.k2 = "a-second-master-key-0123456789abcdef0123";
      const secret = await s.provision("d1");
      const body = JSON.stringify({ v: 1, device_id: "d1", readings: [reading(0, T0)] });
      const cases: [string, Promise<Response>][] = [
        ["missing_or_malformed_authorization", s.post("d1", secret, body, { authorization: null })],
        ["missing_or_malformed_authorization", s.post("d1", secret, body, { authorization: "Bearer nope" })],
        ["unknown_device", s.post("ghost", secretFor("ghost"), body.replace("d1", "ghost"))],
        ["bad_signature", s.post("d1", secretFor("d1", 2), body)],
        ["bad_signature", s.post("d1", secret, body, { authorization: authHeader(secret, "d1", "k1", `${body} `) })],
        ["wrong_kid", s.post("d1", secret, body, { authorization: authHeader(secret, "d1", "k2", body) })],
      ];
      const bodies = new Set<string>();
      for (const [, pending] of cases) {
        const res = await pending;
        expect(res.status).toBe(401);
        const json = (await res.json()) as Json;
        delete json.req_id;
        bodies.add(JSON.stringify(json));
      }
      expect(bodies.size).toBe(1); // nothing distinguishes "no such device" from "bad signature"
      expect(s.logs.filter((l) => l.evt === "ingest").map((l) => l.reason)).toEqual(cases.map(([r]) => r));
      // And none of it created actor state.
      expect((await s.ingestDeps.devices.idFromName("ghost").snapshot(T0)).exists).toBe(false);
      expect((await s.ingestDeps.devices.idFromName("d1").snapshot(T0)).exists).toBe(false);
    });

    it("refuses a disabled device within the registry cache TTL, with no redeploy", async () => {
      const s = makeStack();
      const secret = await s.provision("d1");
      expect((await s.send("d1", secret, [reading(0, T0)])).status).toBe(200);

      await s.api("PATCH", "/v1/devices/d1", { enabled: false });
      // Ingest still has the old registry entry cached...
      expect((await s.send("d1", secret, [reading(1, T0)])).status).toBe(200);
      s.clock.advance(REGISTRY_CACHE_TTL_MS + 1);
      // ...and picks up the change once it expires.
      const res = await s.send("d1", secret, [reading(2, T0)]);
      expect(res.status).toBe(403);
      expect(((await res.json()) as Json).error).toBe("device_disabled");
    });

    it("rotating one device's key invalidates its old secret and nothing else", async () => {
      const s = makeStack();
      const d1 = await s.provision("d1");
      const d2 = await s.provision("d2");
      const rotated = ((await (await s.api("POST", "/v1/devices/d1/rotate")).json()) as { secret: string }).secret;
      expect(rotated).not.toBe(d1);
      s.clock.advance(REGISTRY_CACHE_TTL_MS + 1);

      expect((await s.send("d1", d1, [reading(0, T0)])).status).toBe(401);
      expect((await s.send("d1", rotated, [reading(0, T0)])).status).toBe(200);
      expect((await s.send("d2", d2, [reading(0, T0)])).status).toBe(200);
      const snap = await s.ingestDeps.devices.idFromName("d1").snapshot(s.clock.now());
      expect(snap.summary).toMatchObject({ kid: "k1", key_gen: 2 });
    });

    it("answers the uniform 401 when the master key is missing server-side, and logs it as an error", async () => {
      // 401 rather than 503: the decision is made from the key id alone, so it
      // cannot be used to tell registered ids from unregistered ones. The agent
      // keeps its readings on a 401 either way.
      const s = makeStack();
      const secret = await s.provision("d1");
      s.ingestDeps.masterKey = () => undefined;
      const res = await s.send("d1", secret, [reading(0, T0)]);
      expect(res.status).toBe(401);
      expect(s.logs.find((l) => l.evt === "ingest")).toMatchObject({ level: "error", reason: "master_key_missing" });
      expect((await s.ingestDeps.devices.idFromName("d1").snapshot(T0)).exists).toBe(false);
    });
  });

  describe("malformed requests", () => {
    it("explains schema errors to an authenticated device and counts them on it", async () => {
      const s = makeStack();
      const secret = await s.provision("d1");
      const cases: [string, string][] = [
        ["{not json", "malformed_json"],
        ["[1,2,3]", "schema"],
        ['{"device_id":"d1","seq":1}', "schema"],
        [JSON.stringify({ v: 1, device_id: "d1", readings: [] }), "schema"],
        [JSON.stringify({ v: 1, device_id: "d1", extra: true, readings: [reading(0, T0)] }), "schema"],
      ];
      for (const [body, error] of cases) {
        const res = await s.post("d1", secret, body);
        expect(res.status, body).toBe(400);
        const json = (await res.json()) as Json;
        expect(json.error).toBe(error);
        expect(Array.isArray(json.details)).toBe(true);
      }
      const snap = await s.ingestDeps.devices.idFromName("d1").snapshot(T0);
      expect(snap.summary.counters.rejected).toBe(cases.length);
      expect(snap.summary.counters.accepted).toBe(0);
    });

    it("rejects a body signed by one device but claiming to be another", async () => {
      const s = makeStack();
      const secret = await s.provision("d1");
      await s.provision("d2");
      const body = JSON.stringify({ v: 1, device_id: "d2", readings: [reading(0, T0)] });
      const res = await s.post("d1", secret, body);
      expect(res.status).toBe(400);
      expect(((await res.json()) as Json).error).toBe("device_id_mismatch");
      expect((await s.ingestDeps.devices.idFromName("d2").snapshot(T0)).exists).toBe(false);
    });

    it("holds the envelope to the id the request was signed as, whatever the registry entry calls itself", async () => {
      // A registry entry stored under one id and naming another (hand-edited,
      // or copied). The device signs as the id it was looked up by, and that
      // is the id its envelope must carry.
      const s = makeStack();
      await s.provision("d1");
      const entry = JSON.parse((await s.kv.get("device/d1")) as string) as Json;
      await s.kv.put("device/alias", JSON.stringify({ ...entry, device_id: "d1" }));
      const secret = secretFor("d1", 1);
      const asAlias = JSON.stringify({ v: 1, device_id: "alias", readings: [reading(0, T0)] });
      expect((await s.post("alias", secret, asAlias)).status).toBe(200);
      const asEntry = JSON.stringify({ v: 1, device_id: "d1", readings: [reading(1, T0)] });
      const res = await s.post("alias", secret, asEntry);
      expect(res.status).toBe(400);
      expect(((await res.json()) as Json).error).toBe("device_id_mismatch");
    });

    it("refuses oversized bodies before doing any other work", async () => {
      const s = makeStack();
      const secret = await s.provision("d1");
      const readsBefore = s.kv.reads;
      const res = await s.post("d1", secret, "x".repeat(MAX_BODY_BYTES + 1));
      expect(res.status).toBe(413);
      expect(s.kv.reads).toBe(readsBefore);
    });

    it("only accepts POST", async () => {
      const s = makeStack();
      const res = await s.post("d1", "00", "", { method: "GET", authorization: null });
      expect(res.status).toBe(405);
      expect(res.headers.get("allow")).toBe("POST");
    });
  });

  it("returns 503 with Retry-After when the actor call fails, so the device keeps the readings", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    s.ingestDeps.devices = {
      idFromName: () =>
        ({
          ingest: () => Promise.reject(Object.assign(new Error("turn exceeded 30s"), { name: "ActorMethodTimeoutError" })),
        }) as never,
    };
    const res = await s.send("d1", secret, [reading(0, T0)]);
    expect(res.status).toBe(503);
    expect(res.headers.get("retry-after")).toBe("5");
    expect(s.logs.find((l) => l.evt === "ingest")).toMatchObject({
      level: "error",
      outcome: "error",
      error_name: "ActorMethodTimeoutError",
    });
  });

  it("picks up a threshold change from KV without a deploy", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    const hot = (seq: number) => reading(seq, T0, { temp_c: 30 });
    for (let i = 0; i < 3; i++) await s.send("d1", secret, [hot(i)]);
    // 30 °C is under the default 35 °C threshold.
    expect((await (await s.send("d1", secret, [hot(3)])).json()) as Json).not.toHaveProperty("alerts");

    await s.kv.put(CONFIG_KEY, JSON.stringify({ ...DEFAULT_CONFIG, temp_high_c: 25, temp_clear_c: 24 }));
    s.clock.advance(CONFIG_CACHE_TTL_MS + 1);
    const res = (await (await s.send("d1", secret, [hot(4)])).json()) as Json;
    expect(res.alerts).toEqual(["over_temp"]);
  });

  it("keeps ingesting on defaults when the config in KV is garbage", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    await s.kv.put(CONFIG_KEY, "{definitely not json");
    const res = await s.send("d1", secret, [reading(0, T0)]);
    expect(res.status).toBe(200);
    expect(s.logs.find((l) => l.evt === "ingest")?.config_problems).toEqual([
      "config is not valid JSON; using defaults",
    ]);
  });

  it("rides out a KV outage for devices it already knows, and asks the rest to retry", async () => {
    const s = makeStack();
    const known = await s.provision("d1");
    const cold = await s.provision("d2");
    await s.send("d1", known, [reading(0, T0)]);
    s.clock.advance(REGISTRY_CACHE_TTL_MS + CONFIG_CACHE_TTL_MS + 1); // every cache entry has expired
    s.kv.failReads = true;

    // Known device: served from the expired registry entry, on last known config.
    const ok = await s.send("d1", known, [reading(1, T0)]);
    expect(ok.status).toBe(200);
    expect(s.logs.filter((l) => l.evt === "ingest").at(-1)?.config_problems).toEqual([
      "config could not be read from KV; using last known values",
    ]);

    // Never-seen device: cannot be authenticated, but that is not its fault.
    const retry = await s.send("d2", cold, [reading(0, T0)]);
    expect(retry.status).toBe(503);
    expect(retry.headers.get("retry-after")).toBe("10");
    expect(s.logs.filter((l) => l.evt === "ingest").at(-1)).toMatchObject({ outcome: "error", reason: "kv_read_failed" });

    s.kv.failReads = false;
    expect((await s.send("d2", cold, [reading(0, T0)])).status).toBe(200);
  });

  it("reads KV once per cache window, not once per request", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    await s.send("d1", secret, [reading(0, T0)]);
    const after = s.kv.reads;
    for (let i = 1; i <= 20; i++) await s.send("d1", secret, [reading(i, T0)]);
    expect(s.kv.reads).toBe(after);
  });

  it("accepts a BME280 reading without on_mains end to end", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    const res = await s.send("d1", secret, [
      { seq: 0, ts: T0, temp_c: 22.5, humidity_pct: 45.5, pressure_hpa: 1013.2 } as unknown as import("../shared/src/protocol").Reading,
    ]);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, accepted: 1, duplicate: 0 });
    const snap = await s.ingestDeps.devices.idFromName("d1").snapshot(T0);
    expect(snap.summary.latest).toMatchObject({ temp_c: 22.5, humidity_pct: 45.5, pressure_hpa: 1013.2 });
    expect(snap.summary.latest?.on_mains).toBeUndefined();
  });

  it("rejects out-of-range humidity and pressure per reading with a reason naming the field", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    const body = JSON.stringify({
      v: 1,
      device_id: "d1",
      sent_ts: T0,
      readings: [
        reading(0, T0, { humidity_pct: 100.1 }),
        reading(1, T0, { pressure_hpa: 299.9 }),
      ],
    });
    const res = await s.post("d1", secret, body);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({
      ok: true,
      accepted: 0,
      duplicate: 0,
      rejected: [
        { seq: 0, reason: "humidity_pct out of range [0, 100]" },
        { seq: 1, reason: "pressure_hpa out of range [300, 1100]" },
      ],
    });
  });

  it("hands queued commands to the device and accepts its ack", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    const queued = (await (
      await s.api("POST", "/v1/devices/d1/commands", { name: "set_interval", args: { seconds: 60 } })
    ).json()) as { command: { id: string } };
    const res = (await (await s.send("d1", secret, [reading(0, T0)])).json()) as { cmds: Json[] };
    expect(res.cmds).toEqual([{ id: queued.command.id, name: "set_interval", args: { seconds: 60 } }]);
    await s.send("d1", secret, [reading(1, T0)], { acks: [queued.command.id] });
    const snap = await s.ingestDeps.devices.idFromName("d1").snapshot(T0);
    expect(snap.commands[0]?.acked_ms).not.toBeNull();
  });
});
