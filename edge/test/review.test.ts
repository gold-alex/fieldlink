/**
 * Regressions for defects found by an independent review of the backend.
 * Each test is the failing scenario from that review, kept as written.
 */
import { describe, expect, it } from "vitest";
import { authHeader, deriveDeviceSecret, sign } from "../shared/src/auth";
import { type Diagnosis } from "../shared/src/diagnose";
import { MAX_SEQ_JUMP, initialState, summarize } from "../shared/src/device-state";
import { handleIngest } from "../shared/src/ingest-handler";
import { CANARY_ID } from "../shared/src/api-handler";
import { MAX_BODY_BYTES } from "../shared/src/protocol";
import {
  REGISTRY_CACHE_MAX,
  REGISTRY_CACHE_TTL_MS,
  REGISTRY_STALE_IF_ERROR_MS,
  Registry,
} from "../shared/src/registry";
import { MASTER, SIM_ID, T0, makeStack, reading } from "./helpers";

type Json = Record<string, any>;

const header = (secret: string, id: string, bytes: Uint8Array) =>
  `TLM1 ${id}:k1:${sign(secret, id, "k1", bytes).toString("base64url")}`;

describe("ingest: reading the body", () => {
  it("stops reading a body with no Content-Length as soon as it passes the limit", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    let pulled = 0;
    const chunk = new Uint8Array(16 * 1024);
    const endless = new ReadableStream<Uint8Array>({
      pull(controller) {
        pulled += chunk.byteLength;
        if (pulled > 50 * 1024 * 1024) controller.close();
        else controller.enqueue(chunk);
      },
    });
    const res = await handleIngest(
      new Request("https://ingest.test/v1/telemetry", {
        method: "POST",
        headers: { authorization: authHeader(secret, "d1", "k1", "{}") },
        body: endless,
        duplex: "half",
      } as RequestInit),
      s.ingestDeps,
    );
    expect(res.status).toBe(413);
    expect(pulled).toBeLessThan(MAX_BODY_BYTES + 4 * chunk.byteLength);
  });

  it("does not read the body at all when there is no credential", async () => {
    const s = makeStack();
    let pulled = 0;
    const body = new ReadableStream<Uint8Array>({
      pull(controller) {
        pulled += 1;
        controller.enqueue(new Uint8Array(1024));
        if (pulled > 100) controller.close();
      },
    });
    const res = await handleIngest(
      new Request("https://ingest.test/v1/telemetry", { method: "POST", body, duplex: "half" } as RequestInit),
      s.ingestDeps,
    );
    expect(res.status).toBe(401);
    expect(pulled).toBeLessThanOrEqual(1); // at most what the stream pre-fetched
  });

  it("verifies the signature over the bytes received, not over decoded text", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    const post = (bytes: Uint8Array, authorization: string) =>
      handleIngest(
        new Request("https://ingest.test/v1/telemetry", { method: "POST", headers: { authorization }, body: bytes }),
        s.ingestDeps,
      );
    const json = JSON.stringify({ v: 1, device_id: "d1", readings: [reading(0, T0)] });

    // A body that starts with a UTF-8 byte-order mark, signed exactly as sent, is the device's to send.
    const withBom = new Uint8Array([0xef, 0xbb, 0xbf, ...Buffer.from(json)]);
    expect((await post(withBom, header(secret, "d1", withBom))).status).toBe(200);
    // The signature of the text without the mark does not cover the bytes with it.
    expect((await post(withBom, authHeader(secret, "d1", "k1", json))).status).toBe(401);

    // Two different invalid byte strings decode to the same replacement characters; they must not share a signature.
    const a = new Uint8Array([0x7b, 0xff, 0x7d]);
    const b = new Uint8Array([0x7b, 0xfe, 0x7d]);
    expect((await post(b, header(secret, "d1", a))).status).toBe(401);
    // Signed correctly, invalid UTF-8 is an authenticated device sending garbage: 400, and it is told why.
    const res = await post(a, header(secret, "d1", a));
    expect(res.status).toBe(400);
    expect(((await res.json()) as Json).details).toEqual(["body is not valid UTF-8"]);
  });
});

describe("ingest: parsing", () => {
  it("does not let a flat-form '__proto__' key carry a reading past validation", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    const body = `{"v":1,"device_id":"d1","__proto__":{"seq":3,"ts":${T0},"temp_c":20,"on_mains":false}}`;
    const res = await s.post("d1", secret, body);
    const out = (await res.json()) as Json;
    expect(out.accepted ?? 0).toBe(0);
    const snap = await s.ingestDeps.devices.idFromName("d1").snapshot(T0);
    expect(snap.window).toEqual([]);
    expect(snap.summary.alerts_active).toEqual([]);
    expect(snap.summary.counters.accepted).toBe(0);
  });

  it("treats an envelope with no reading fields as empty, not as one bad reading", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    const res = await s.post("d1", secret, JSON.stringify({ v: 1, device_id: "d1" }));
    expect(res.status).toBe(400);
    expect(((await res.json()) as Json).error).toBe("schema");
  });
});

describe("ingest: authentication", () => {
  it("answers a key id with no master key the same way whether or not the device exists", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    const body = JSON.stringify({ v: 1, device_id: "d1", readings: [reading(0, T0)] });
    const known = await s.post("d1", secret, body, { authorization: authHeader(secret, "d1", "k9", body) });
    const ghost = await s.post("ghost", secret, body, { authorization: authHeader(secret, "ghost", "k9", body) });
    expect([known.status, ghost.status]).toEqual([401, 401]);
    // Still one log line per request; it is an error because it may be a secret this deployment lacks.
    expect(s.logs.filter((l) => l.evt === "ingest").map((l) => [l.level, l.reason, l.kid])).toEqual([
      ["error", "master_key_missing", "k9"],
      ["error", "master_key_missing", "k9"],
    ]);
    const strip = async (r: Response) => {
      const j = (await r.json()) as Json;
      delete j.req_id;
      return j;
    };
    expect(await strip(known)).toEqual(await strip(ghost));
  });
});

describe("ingest: sequence handling", () => {
  it("does not answer 'duplicate' to readings numbered from an older epoch, and says which epoch is on record", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    await s.send("d1", secret, [reading(0, T0)], { epoch: 1_765_000_000 });
    const res = await s.send("d1", secret, [reading(0, T0), reading(1, T0)], { epoch: 1_700_000_000 });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, accepted: 0, duplicate: 0, stale_epoch: 2, epoch: 1_765_000_000 });
    expect(s.logs.filter((l) => l.evt === "ingest").at(-1)).toMatchObject({ outcome: "stale_epoch", stale_epoch: 2 });
  });

  it("refuses one reading with an absurd seq instead of letting it swallow everything after it", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    await s.send("d1", secret, [reading(0, T0), reading(1, T0), reading(2, T0)]);
    const res = await s.send("d1", secret, [reading(Number.MAX_SAFE_INTEGER, T0)]);
    const out = (await res.json()) as Json;
    expect(out).toMatchObject({ accepted: 0, duplicate: 0 });
    expect(out.rejected).toEqual([{ seq: Number.MAX_SAFE_INTEGER, reason: expect.stringContaining("implausibly far") }]);
    // The counter is not poisoned: the next real readings are stored.
    expect(await (await s.send("d1", secret, [reading(3, T0), reading(4, T0)])).json()).toMatchObject({ accepted: 2 });
    const snap = await s.ingestDeps.devices.idFromName("d1").snapshot(T0);
    expect(snap.summary).toMatchObject({ max_seq: 4, gaps_open: 0 });
    expect(snap.summary.counters.lost).toBe(0);
    // A large but real jump (a long outage with a dropped outbox) is still accepted.
    expect(await (await s.send("d1", secret, [reading(4 + MAX_SEQ_JUMP, T0)])).json()).toMatchObject({ accepted: 1 });
  });

  it("recovers when the very first reading on record carried a corrupt, enormous seq", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    // First contact sets the baseline, so the jump guard has nothing to compare it with.
    await s.send("d1", secret, [reading(Number.MAX_SAFE_INTEGER - 5, T0)]);
    // The device's real counter is far below it. These are new readings, not duplicates.
    expect(await (await s.send("d1", secret, [reading(7, T0)])).json()).toMatchObject({ accepted: 1, duplicate: 0 });
    expect(await (await s.send("d1", secret, [reading(8, T0), reading(9, T0)])).json()).toMatchObject({
      accepted: 2,
      duplicate: 0,
    });
    const snap = await s.ingestDeps.devices.idFromName("d1").snapshot(T0);
    expect(snap.summary).toMatchObject({ max_seq: 9, gaps_open: 0 });
    expect(snap.summary.counters.lost).toBe(0);
    expect(snap.events.some((e) => e.type === "seq_rebased")).toBe(true);
  });

  it("stores a reading that arrives below the first one seen in an epoch, once", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    expect(await (await s.send("d1", secret, [reading(5, T0)])).json()).toMatchObject({ accepted: 1 });
    // seq 3 was never seen: it is new, not a duplicate.
    expect(await (await s.send("d1", secret, [reading(3, T0)])).json()).toMatchObject({ accepted: 1, duplicate: 0 });
    expect(await (await s.send("d1", secret, [reading(3, T0)])).json()).toMatchObject({ accepted: 0, duplicate: 1 });
    // What lies between is now an open gap, and filling it is "late", then duplicate.
    const snap = await s.ingestDeps.devices.idFromName("d1").snapshot(T0);
    expect(snap.summary.gaps_open).toBe(1);
    expect(await (await s.send("d1", secret, [reading(4, T0)])).json()).toMatchObject({ accepted: 1 });
    expect(await (await s.send("d1", secret, [reading(4, T0)])).json()).toMatchObject({ duplicate: 1 });
  });

  it("reports zero readings a minute for a device that stopped hours ago", () => {
    const state = initialState("d1");
    state.rate = [[Math.floor(T0 / 60000) - 1, 6, 0]];
    expect(summarize(state, T0).rate.readings_per_min_avg).toBeGreaterThan(0);
    const later = summarize(state, T0 + 6 * 3600_000).rate;
    expect(later).toMatchObject({ readings_per_min_avg: 0, readings_last_min: 0, duplicate_rate_recent: null });
  });
});

describe("registry cache", () => {
  it("stays bounded however many unknown ids are asked for", async () => {
    const s = makeStack();
    const registry = new Registry(s.kv, s.clock.now);
    for (let i = 0; i < REGISTRY_CACHE_MAX + 500; i++) await registry.getDevice(`ghost-${i}`);
    expect(registry.cachedDevices).toBeLessThanOrEqual(REGISTRY_CACHE_MAX);
  });

  it("stops honouring an expired entry when a KV outage outlasts the grace period", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    expect((await s.send("d1", secret, [reading(0, T0)])).status).toBe(200);
    s.kv.failReads = true;
    s.clock.advance(REGISTRY_CACHE_TTL_MS + 1);
    expect((await s.send("d1", secret, [reading(1, T0)])).status).toBe(200); // a short outage is ridden out
    s.clock.advance(REGISTRY_STALE_IF_ERROR_MS);
    const res = await s.send("d1", secret, [reading(2, T0)]);
    expect(res.status).toBe(503); // a long one is not: the entry may have been revoked meanwhile
    expect(((await res.json()) as Json).error).toBe("registry_unavailable");
  });
});

describe("fleet-api: admin writes", () => {
  it("never re-issues a revoked secret when an id is deleted and registered again", async () => {
    const s = makeStack();
    const first = await s.provision("d1");
    await s.api("POST", "/v1/devices/d1/rotate");
    await s.api("DELETE", "/v1/devices/d1");
    const again = (await (await s.api("POST", "/v1/devices/d1/provision", {})).json()) as Json;
    expect(again.device.key_gen).toBe(3);
    expect(again.secret).not.toBe(first);
    expect(again.secret).not.toBe(deriveDeviceSecret(MASTER, "d1", 2));
    // And a request captured before the rotation does not replay into the fresh actor.
    s.clock.advance(REGISTRY_CACHE_TTL_MS + 1);
    expect((await s.send("d1", first, [reading(0, T0)])).status).toBe(401);
    // Retired ids are not listed as devices.
    const fleet = (await (await s.api("GET", "/v1/fleet")).json()) as { devices: { device: Json }[] };
    expect(fleet.devices.map((d) => d.device.device_id)).toEqual(["d1"]);
  });

  it("can repeat a delete, and clears state a still-sending device wrote after the first one", async () => {
    const s = makeStack();
    const secret = await s.provision("d1");
    await s.send("d1", secret, [reading(0, T0)]);
    await s.api("DELETE", "/v1/devices/d1");
    // Ingest still has the device cached for up to 30 s and lets one more report through.
    expect((await s.send("d1", secret, [reading(1, T0)])).status).toBe(200);
    expect((await s.ingestDeps.devices.idFromName("d1").snapshot(T0)).exists).toBe(true);
    const res = await s.api("DELETE", "/v1/devices/d1");
    expect(res.status).toBe(200);
    expect(((await res.json()) as Json).was_registered).toBe(false);
    expect((await s.ingestDeps.devices.idFromName("d1").snapshot(T0)).exists).toBe(false);
  });

  it("refuses config it does not understand instead of answering 200 and changing nothing", async () => {
    const s = makeStack();
    expect((await s.api("PUT", "/v1/config", { temp_hi_c: 40 })).status).toBe(400);
    expect((await s.api("PUT", "/v1/config", { flags: "off" })).status).toBe(400);
    expect((await s.api("PUT", "/v1/config", { flags: { watchdogs: false } })).status).toBe(400);
  });

  it("merges a config change over what is stored, not over a cached copy", async () => {
    const s = makeStack();
    await s.api("GET", "/v1/config"); // this container now has the defaults cached
    // Another container changes one field...
    const other = new Registry(s.kv, s.clock.now);
    await other.putConfig({ ...(await other.getConfig()).config, temp_high_c: 40, temp_clear_c: 38 });
    // ...and a change to a different field here must not put the first one back.
    const res = (await (await s.api("PUT", "/v1/config", { consecutive: 5 })).json()) as Json;
    expect(res.config).toMatchObject({ temp_high_c: 40, consecutive: 5 });
  });

  it("refuses a provision or rotate whose body is not JSON, and a path that is not a valid escape", async () => {
    const s = makeStack();
    await s.provision("d1");
    const raw = (path: string, body: string) =>
      s.apiDeps.fetch === undefined
        ? Promise.reject(new Error("unreachable"))
        : import("../shared/src/api-handler").then(({ handleApi }) =>
            handleApi(
              new Request(`https://api.test${path}`, {
                method: "POST",
                headers: { authorization: "Bearer unit-test-admin-token" },
                body,
              }),
              s.apiDeps,
            ),
          );
    expect((await raw("/v1/devices/d1/rotate", "{not json")).status).toBe(400);
    const record = JSON.parse((await s.kv.get("device/d1")) as string) as Json;
    expect(record.key_gen).toBe(1); // the key was not rotated on a malformed request
    expect((await raw("/v1/devices/%E0%A4%A/provision", "{}")).status).toBe(400);
  });
});

describe("diagnosis: what the review got it to say wrongly", () => {
  const stack = async () => {
    const s = makeStack();
    s.sims.add({ id: SIM_ID, status: "enabled", live_data_session: "connected", consumed_mb: 3.5, limit_mb: 50 });
    const secret = await s.provision("d1");
    const diagnose = async () =>
      (await (await s.api("GET", "/v1/devices/d1/diagnose?canary=fresh")).json()) as Diagnosis & Json;
    return { ...s, secret, diagnose };
  };
  const silence = (s: { clock: { advance(ms: number): void } }) => s.clock.advance(10 * 60_000);

  it("a disabled device is the backend refusing it, not the device going silent", async () => {
    const s = await stack();
    await s.send("d1", s.secret, [reading(0, T0)]);
    await s.api("PATCH", "/v1/devices/d1", { enabled: false });
    silence(s);
    const d = await s.diagnose();
    expect(d).toMatchObject({ verdict: "device_refused", layer: "backend" });
    expect(d.summary).toContain("403");
  });

  it("a device whose payloads are all rejected is refused, not 'never seen'", async () => {
    const s = await stack();
    await s.post("d1", s.secret, JSON.stringify({ v: 2, device_id: "d1", readings: [reading(0, T0)] }));
    const d = await s.diagnose();
    expect(d).toMatchObject({ verdict: "device_refused", layer: "device" });
    expect(d.summary).toContain("schema");
  });

  it("a device that checks in but only resends is not 'healthy'", async () => {
    const s = await stack();
    await s.send("d1", s.secret, [reading(0, T0)]);
    silence(s);
    await s.send("d1", s.secret, [reading(0, T0)]); // authenticates, stores nothing
    expect(await s.diagnose()).toMatchObject({ verdict: "device_refused", layer: "device" });
  });

  it("names a rotated key as the likely cause when the device went quiet right after it", async () => {
    const s = await stack();
    await s.send("d1", s.secret, [reading(0, T0)]);
    await s.api("POST", "/v1/devices/d1/rotate");
    silence(s);
    const d = await s.diagnose();
    expect(d.verdict).toBe("device_silent");
    expect(d.warnings.join(" ")).toContain("key generation 1");
  });

  it("does not claim a live session, or data to spare, when the Wireless API did not say", async () => {
    const s = await stack();
    await s.send("d1", s.secret, [reading(0, T0)]);
    const sim = s.sims.sims.get(SIM_ID);
    if (!sim) throw new Error("fixture");
    sim.live_data_session = "unknown";
    silence(s);
    const d = await s.diagnose();
    expect(d).toMatchObject({ verdict: "device_silent", confidence: "low" });
    expect(d.summary).not.toContain("data to spare");
    expect(d.evidence.find((e) => e.check === "sim.live_data_session")?.ok).toBe(false);
  });

  it("does not blame ingest when the probe could not be sent", async () => {
    const s = await stack();
    await s.send("d1", s.secret, [reading(0, T0)]);
    s.apiDeps.ingestUrl = undefined;
    silence(s);
    const d = await s.diagnose();
    expect(d.verdict).toBe("device_silent");
    expect(d.confidence).toBe("low");
    expect(d.warnings.join(" ")).toContain("probe could not be sent");
  });

  it("keeps the probe working across a master-key rotation", async () => {
    const s = await stack();
    expect(((await (await s.api("GET", "/v1/canary")).json()) as Json).canary.ok).toBe(true);
    // Rotation, as documented: add k2, make it the default, later retire k1.
    s.masters.k2 = "a-second-master-key-0123456789abcdef0123";
    s.apiDeps.defaultKid = "k2";
    expect(((await (await s.api("GET", "/v1/canary")).json()) as Json).canary.ok).toBe(true); // still signs with k1
    delete s.masters.k1;
    const moved = ((await (await s.api("GET", "/v1/canary")).json()) as Json).canary;
    expect(moved).toMatchObject({ ok: false, ran: false }); // ingest has the old entry cached: inconclusive, not "down"
    s.clock.advance(REGISTRY_CACHE_TTL_MS + 1);
    expect(((await (await s.api("GET", "/v1/canary")).json()) as Json).canary.ok).toBe(true);
    expect(JSON.parse((await s.kv.get(`device/${CANARY_ID}`)) as string)).toMatchObject({ kid: "k2", key_gen: 2 });
  });
});
