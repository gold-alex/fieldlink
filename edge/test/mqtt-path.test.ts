/**
 * The MQTT path end to end, on the fakes: front door (handleMqttUpgrade) ->
 * handoff -> Device.webSocket -> the same ingest core as HTTPS.
 *
 * Wherever a claim is "the same as HTTPS", the test sends the same traffic
 * both ways and compares, rather than restating the expected numbers.
 */
import { readFileSync } from "node:fs";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Device } from "../ingest/src/device-actor";
import { FakeWsHandoff } from "../local/fakes";
import { type IngestCall, type IngestReply } from "../shared/src/actor-contract";
import {
  MQTT_CONNECT_KEY_LABEL,
  authHeader,
  connectAuthHeader,
  deriveConnectKey,
  parseAuthHeader,
  verify,
} from "../shared/src/auth";
import { CONFIG_KEY, DEFAULT_CONFIG } from "../shared/src/config";
import {
  CLOSE_NOT_AUTHORIZED,
  CLOSE_PROTOCOL,
  CLOSE_REVOKED,
  CLOSE_TAKEN_OVER,
  CLOSE_TOO_LARGE,
  encodeConnect,
  encodeDisconnect,
  encodePingreq,
  telemetryTopic,
} from "../shared/src/mqtt";
import { CONNECT_DEADLINE_MS, MAX_PACKETS_PER_FRAME } from "../shared/src/mqtt-session";
import { CONNECT_WINDOW_S, connectLine, handleMqttUpgrade } from "../shared/src/mqtt-upgrade";
import { type Reading } from "../shared/src/protocol";
import { CONFIG_CACHE_TTL_MS, REGISTRY_CACHE_TTL_MS } from "../shared/src/registry";
import { T0, makeStack, reading } from "./helpers";
import { openMqtt, upgrade, upgradeRequest } from "./mqtt-helpers";

type Stack = ReturnType<typeof makeStack>;

// The actor reads the real clock (Date.now), the function reads the stack's.
// Both are driven together so "now" means one thing.
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(T0);
  vi.spyOn(console, "log").mockImplementation(() => {});
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});
const advance = (s: Stack, ms: number) => {
  s.clock.advance(ms);
  vi.setSystemTime(s.clock.now());
};

const handleUpgrade = (s: Stack, req: Request) => handleMqttUpgrade(req, s.mqttDeps) as Promise<Response | FakeWsHandoff>;
const nowS = (s: Stack) => Math.floor(s.clock.now() / 1000);
const snapshot = async (s: Stack, id: string) =>
  (await (await s.api("GET", `/v1/devices/${id}`)).json()) as {
    exists: boolean;
    summary: { counters: Record<string, number>; max_seq: number; gaps_open: number; latest: { seq: number } | null };
    window: { seq: number }[];
    commands: { id: string; acked_ms: number | null; deliveries: number }[];
  };
/** The HTTPS answer to the same envelope, for comparison. */
const viaHttps = async (s: Stack, id: string, secret: string, readings: Reading[], extra: Record<string, unknown> = {}) => {
  const res = await s.send(id, secret, readings, extra);
  return { status: res.status, body: (await res.json()) as Record<string, unknown> };
};
const ingestLogs = (s: Stack, transport: string) =>
  s.logs.filter((l) => l.evt === "ingest" && l.transport === transport);
// The actor logs through console.log (makeLogger); the function logs into stack.logs.
const actorLogs = () =>
  vi
    .mocked(console.log)
    .mock.calls.map((c) => JSON.parse(String(c[0])) as Record<string, unknown>)
    .filter((l) => l.component === "device-actor");
const actorIngestLogs = () => actorLogs().filter((l) => l.evt === "ingest");

describe("MQTT front door: GET /v1/mqtt", () => {
  it("hands a correctly signed upgrade to the device's actor, returning the handoff itself", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    const result = await upgrade(s, "dev-1", secret);
    expect(result).toBeInstanceOf(FakeWsHandoff);
    expect(result).not.toBeInstanceOf(Response);
    expect(s.logs.at(-1)).toMatchObject({ evt: "mqtt_upgrade", device_id: "dev-1", outcome: "handed_off" });
  });

  it("answers 426 to a request that is not an upgrade", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    const res = (await upgrade(s, "dev-1", secret, { upgrade: false })) as Response;
    expect(res.status).toBe(426);
    expect(res.headers.get("upgrade")).toBe("websocket");
    expect(await res.json()).toMatchObject({ ok: false, error: "upgrade_required" });
  });

  it("accepts a connect line up to 120 s from server time, either side, and no further", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    expect(CONNECT_WINDOW_S).toBe(120);
    for (const offset of [-120, 0, 120]) {
      expect(await upgrade(s, "dev-1", secret, { ts: nowS(s) + offset }), `offset ${offset}`).toBeInstanceOf(FakeWsHandoff);
    }
    for (const offset of [-121, 121, -3600, 86_400]) {
      const res = (await upgrade(s, "dev-1", secret, { ts: nowS(s) + offset })) as Response;
      expect(res.status, `offset ${offset}`).toBe(401);
      expect(s.logs.at(-1)).toMatchObject({ evt: "mqtt_upgrade", reason: "connect_line_outside_window", skew_s: offset });
    }
  });

  it("a captured handshake stops working once the window has passed", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    const captured = { ts: nowS(s) };
    expect(await upgrade(s, "dev-1", secret, captured)).toBeInstanceOf(FakeWsHandoff);
    advance(s, 120_000);
    expect(await upgrade(s, "dev-1", secret, captured)).toBeInstanceOf(FakeWsHandoff);
    advance(s, 1_000);
    expect(((await upgrade(s, "dev-1", secret, captured)) as Response).status).toBe(401);
  });

  it("refuses every authentication failure with the same 401 the HTTPS path gives", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    const line = connectLine(nowS(s));
    const https401 = await s.post("dev-1", "0".repeat(64), "{}");
    expect(https401.status).toBe(401);
    const { req_id: _r, ...uniform } = (await https401.json()) as Record<string, unknown>;

    const cases: [string, Parameters<typeof upgrade>[3], string][] = [
      ["no Authorization", { authorization: null }, "missing_or_malformed_authorization"],
      ["a bearer token", { authorization: "Bearer abc" }, "missing_or_malformed_authorization"],
      ["a wrong secret", { authorization: connectAuthHeader("0".repeat(64), "dev-1", "k1", line) }, "bad_signature"],
      ["a signature over another line", { authorization: connectAuthHeader(secret, "dev-1", "k1", connectLine(nowS(s) + 1)) }, "bad_signature"],
      ["a signature over an envelope instead of the line", { authorization: connectAuthHeader(secret, "dev-1", "k1", '{"v":1}') }, "bad_signature"],
      // The right line, signed the way an HTTPS body is: with the device secret itself.
      ["the line signed with the body key", { authorization: authHeader(secret, "dev-1", "k1", line) }, "bad_signature"],
      ["an unknown device", { authorization: connectAuthHeader(secret, "ghost", "k1", line) }, "unknown_device"],
      ["an unknown key id", { kid: "k9" }, "master_key_missing"],
      ["no connect line", { line: null }, "missing_or_malformed_connect_line"],
      ["a connect line with another verb", { line: `mqtt-hello ${nowS(s)}` }, "missing_or_malformed_connect_line"],
      ["a connect line in milliseconds", { line: `mqtt-connect ${s.clock.now()}` }, "missing_or_malformed_connect_line"],
      ["a connect line with trailing text", { line: `${line} x` }, "missing_or_malformed_connect_line"],
      ["a stale connect line, correctly signed", { line: connectLine(nowS(s) - 121) }, "connect_line_outside_window"],
    ];
    for (const [name, opts, reason] of cases) {
      const res = (await upgrade(s, "dev-1", secret, { line, ...opts })) as Response;
      expect(res.status, name).toBe(401);
      const { req_id, ...body } = (await res.json()) as Record<string, unknown>;
      expect(body, name).toEqual(uniform);
      expect(req_id, name).toMatch(/^[0-9a-f]{12}$/);
      expect(s.logs.at(-1), name).toMatchObject({ evt: "mqtt_upgrade", status: 401, reason });
    }
    // None of that touched an actor.
    for (const id of ["dev-1", "ghost"]) {
      expect((await s.actors.namespace().idFromName(id).snapshot(T0)).exists, id).toBe(false);
    }
  });

  it("a handshake credential is not an HTTPS credential: replayed as a body it gets the uniform 401 and writes nothing", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    const req = upgradeRequest(s, "dev-1", secret);
    const line = req.headers.get("x-fieldlink-connect") as string;
    const authorization = req.headers.get("authorization") as string;
    expect(await handleUpgrade(s, req)).toBeInstanceOf(FakeWsHandoff); // it is a good handshake

    const uniform = (await (await s.post("dev-1", "0".repeat(64), "{}")).json()) as Record<string, unknown>;
    // Posted as a body, at once and an hour later: the signed line is not JSON,
    // so if the signature verified this would be a 400 and a `rejected` count
    // on the device, for anyone who had captured one handshake.
    for (const wait of [0, 3_600_000]) {
      advance(s, wait);
      const res = await s.post("dev-1", secret, line, { authorization });
      expect(res.status).toBe(401);
      expect({ ...((await res.json()) as object), req_id: "" }).toEqual({ ...uniform, req_id: "" });
      expect(s.logs.at(-1)).toMatchObject({ evt: "ingest", status: 401, reason: "bad_signature" });
    }
    expect((await s.actors.namespace().idFromName("dev-1").snapshot(T0)).exists).toBe(false);
  });

  it("a body signature is not a handshake credential, even over a body that is a connect line", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    const line = connectLine(nowS(s));
    // What a device would have to be tricked into signing as a telemetry body.
    const res = (await upgrade(s, "dev-1", secret, { line, authorization: authHeader(secret, "dev-1", "k1", line) })) as Response;
    expect(res.status).toBe(401);
    expect(s.logs.at(-1)).toMatchObject({ evt: "mqtt_upgrade", status: 401, reason: "bad_signature" });
  });

  it("the handshake key matches the shared cross-language vectors", () => {
    const vec = JSON.parse(readFileSync(new URL("../../schema/vectors/mqtt-connect.json", import.meta.url), "utf8")) as {
      label: string;
      device_id: string;
      kid: string;
      connect_line: string;
      cases: { device_secret: string; connect_key: string; authorization: string; not_authorization: string }[];
    };
    expect(vec.label).toBe(MQTT_CONNECT_KEY_LABEL);
    expect(vec.cases.length).toBeGreaterThan(0);
    for (const c of vec.cases) {
      expect(deriveConnectKey(c.device_secret)).toBe(c.connect_key);
      expect(connectAuthHeader(c.device_secret, vec.device_id, vec.kid, vec.connect_line)).toBe(c.authorization);
      expect(authHeader(c.device_secret, vec.device_id, vec.kid, vec.connect_line)).toBe(c.not_authorization);
      // Neither key verifies the other's signature.
      const made = parseAuthHeader(c.authorization) as NonNullable<ReturnType<typeof parseAuthHeader>>;
      expect(verify(c.connect_key, made, vec.connect_line)).toBe(true);
      expect(verify(c.device_secret, made, vec.connect_line)).toBe(false);
    }
  });

  it("refuses a disabled device with 403, as HTTPS does", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    await s.api("PATCH", "/v1/devices/dev-1", { enabled: false });
    const res = (await upgrade(s, "dev-1", secret)) as Response;
    expect(res.status).toBe(403);
    expect(await res.json()).toMatchObject({ ok: false, error: "device_disabled" });
    expect((await s.send("dev-1", secret, [reading(1, T0)])).status).toBe(403);
  });

  it("refuses a rotated key once the registry cache has expired", async () => {
    const s = makeStack();
    const old = await s.provision("dev-1");
    expect(await upgrade(s, "dev-1", old)).toBeInstanceOf(FakeWsHandoff);
    await s.api("POST", "/v1/devices/dev-1/rotate");
    advance(s, REGISTRY_CACHE_TTL_MS + 1);
    expect(((await upgrade(s, "dev-1", old)) as Response).status).toBe(401);
  });

  it("answers 503, not 401, when the registry cannot be read for a device it has not seen", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    s.kv.failReads = true;
    const res = (await upgrade(s, "dev-1", secret)) as Response;
    expect(res.status).toBe(503);
    expect(res.headers.get("retry-after")).toBe("10");
  });

  it("forwards only what it established: no credential, and nothing a client put under its prefix", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    let forwarded: Request | undefined;
    const real = s.mqttDeps.devices;
    s.mqttDeps.devices = {
      idFromName: (name) => {
        const stub = real.idFromName(name);
        return new Proxy(stub, {
          get: (target, prop) =>
            prop === "fetch"
              ? (req: Request) => {
                  forwarded = req;
                  return target.fetch(req);
                }
              : Reflect.get(target, prop),
        });
      },
    };
    const req = upgradeRequest(s, "dev-1", secret, {
      headers: {
        "x-fieldlink-device": "dev-2",
        "x-fieldlink-key-gen": "99",
        "x-fieldlink-config": "e30",
        "x-fieldlink-anything": "1",
        "x-trace": "abc",
      },
    });
    const { handleMqttUpgrade } = await import("../shared/src/mqtt-upgrade");
    expect(await handleMqttUpgrade(req, s.mqttDeps)).toBeInstanceOf(FakeWsHandoff);
    const h = forwarded?.headers as Headers;
    expect(h.get("upgrade")).toBe("websocket");
    expect(h.get("authorization")).toBeNull();
    expect(h.get("x-fieldlink-connect")).toBeNull();
    expect(h.get("x-fieldlink-anything")).toBeNull();
    expect(h.get("x-fieldlink-device")).toBe("dev-1");
    expect(h.get("x-fieldlink-key-gen")).toBe("1");
    expect(h.get("x-fieldlink-kid")).toBe("k1");
    expect(h.get("x-trace")).toBe("abc");
    expect(JSON.parse(Buffer.from(h.get("x-fieldlink-config") as string, "base64url").toString())).toEqual(DEFAULT_CONFIG);
    for (const [, value] of h) expect(value).toMatch(/^[\x20-\x7e]*$/);
  });

  it("answers 503 when the handoff to the actor fails", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    s.mqttDeps.devices = {
      idFromName: () =>
        ({
          fetch: async () => {
            const err = new Error("no dialable address");
            err.name = "ActorWsEndpointUnavailableError";
            throw err;
          },
        }) as never,
    };
    const res = (await upgrade(s, "dev-1", secret)) as Response;
    expect(res.status).toBe(503);
    expect(res.headers.get("retry-after")).toBe("5");
    expect(s.logs.at(-1)).toMatchObject({ evt: "mqtt_upgrade", status: 503, error_name: "ActorWsEndpointUnavailableError" });
  });
});

describe("MQTT publish: the same ingest as HTTPS", () => {
  it("applies a publish once, acknowledges it, and replies with the HTTPS response body", async () => {
    const s = makeStack();
    const viaMqtt = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const httpsSecret = await s.provision("dev-h");

    const r = [reading(1, T0 - 1000, { temp_c: 22.5 })];
    const got = await viaMqtt.publish(viaMqtt.envelope(r, {}, T0));
    const want = await viaHttps(s, "dev-h", httpsSecret, r);

    expect(got.acked).toBe(true);
    expect(want.status).toBe(200);
    expect(got.reply).toEqual(want.body);
    expect(got.reply).toEqual({ ok: true, accepted: 1, duplicate: 0 });
    // Reply first, then the PUBACK it belongs to.
    expect(got.packets.map((p) => p.type)).toEqual(["publish", "puback"]);

    const [m, h] = [await snapshot(s, "dev-m"), await snapshot(s, "dev-h")];
    expect(m.summary.counters).toEqual(h.summary.counters);
    expect(m.summary.counters).toMatchObject({ accepted: 1, duplicate: 0, envelopes: 1 });
    expect(m.window.map((e) => e.seq)).toEqual([1]);
  });

  it("writes the same log line, naming the transport", async () => {
    const s = makeStack();
    const viaMqtt = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const httpsSecret = await s.provision("dev-h");
    const r = [reading(1, T0 - 1000)];
    await viaMqtt.publish(viaMqtt.envelope(r, {}, T0));
    await viaHttps(s, "dev-h", httpsSecret, r);

    const [https] = ingestLogs(s, "https");
    const [mqtt] = actorIngestLogs();
    expect(https).toMatchObject({ transport: "https", status: 200, outcome: "accepted", seq: 1, accepted: 1 });
    expect(mqtt).toMatchObject({ transport: "mqtt", status: 200, outcome: "accepted", seq: 1, accepted: 1, device_id: "dev-m" });
    // Same fields, apart from what only one transport has to say.
    const only = new Set(["ts", "level", "component", "config_src", "config_age_ms"]);
    const keys = (l: object) => Object.keys(l).filter((k) => !only.has(k)).sort();
    expect(keys(mqtt as object)).toEqual(keys(https as object));
  });

  it("acknowledges a duplicate publish and counts it as a duplicate", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const payload = c.envelope([reading(1, T0)], {}, T0);
    expect((await c.publish(payload)).reply).toEqual({ ok: true, accepted: 1, duplicate: 0 });
    for (let i = 0; i < 3; i++) {
      const again = await c.publish(payload);
      expect(again.acked).toBe(true);
      expect(again.reply).toEqual({ ok: true, accepted: 0, duplicate: 1 });
    }
    const snap = await snapshot(s, "dev-m");
    expect(snap.summary.counters).toMatchObject({ accepted: 1, duplicate: 3, envelopes: 4 });
    expect(snap.window).toHaveLength(1);
  });

  it("a reading sent over HTTPS and again over MQTT is one reading", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-1");
    const c = await openMqtt(s, "dev-1", secret);
    expect((await viaHttps(s, "dev-1", secret, [reading(5, T0)])).body).toMatchObject({ accepted: 1 });
    expect((await c.publish(c.envelope([reading(5, T0)], {}, T0))).reply).toEqual({ ok: true, accepted: 0, duplicate: 1 });
    expect((await c.publish(c.envelope([reading(6, T0)], {}, T0))).reply).toEqual({ ok: true, accepted: 1, duplicate: 0 });
    expect((await viaHttps(s, "dev-1", secret, [reading(6, T0)])).body).toMatchObject({ accepted: 0, duplicate: 1 });
    expect((await snapshot(s, "dev-1")).summary.counters).toMatchObject({ accepted: 2, duplicate: 2 });
  });

  it("treats out-of-order, gapped and bursty traffic exactly as HTTPS does", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const httpsSecret = await s.provision("dev-h");
    const backlog = Array.from({ length: 250 }, (_, i) => reading(100 + i, T0 - (250 - i) * 10_000));
    const script: Reading[][] = [
      [reading(0, T0 - 4000)],
      [reading(2, T0 - 2000)], // ahead of seq 1
      [reading(1, T0 - 3000)], // late
      [reading(5, T0), reading(3, T0), reading(4, T0)], // shuffled batch
      [reading(9, T0)], // seqs 6..8 never arrive
      [reading(2, T0 - 2000)], // duplicate
      backlog.slice(0, 100),
      backlog.slice(100, 200),
      backlog.slice(0, 100), // a retried batch
      backlog.slice(200),
      [reading(1, T0), { seq: 400, ts: T0, temp_c: 999 } as Reading, reading(401, T0)], // one invalid reading
    ];
    for (const [i, readings] of script.entries()) {
      const got = await c.publish(c.envelope(readings, {}, T0));
      const want = await viaHttps(s, "dev-h", httpsSecret, readings);
      expect(want.status, `step ${i}`).toBe(200);
      expect(got.acked, `step ${i}`).toBe(true);
      expect(got.reply, `step ${i}`).toEqual(want.body);
    }
    const [m, h] = [await snapshot(s, "dev-m"), await snapshot(s, "dev-h")];
    expect(m.summary.counters).toEqual(h.summary.counters);
    expect(m.summary.gaps_open).toBe(h.summary.gaps_open);
    expect(m.summary.max_seq).toBe(h.summary.max_seq);
    expect(m.window.map((e) => e.seq)).toEqual(h.window.map((e) => e.seq));
    // And the numbers themselves, so the comparison is not two wrongs agreeing.
    expect(m.summary.counters).toMatchObject({ accepted: 258, late: 1, duplicate: 102, rejected: 1 });
    expect(m.summary.max_seq).toBe(401);
  });

  it("applies a burst of publishes arriving in one frame, each exactly once", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const batches = [0, 1, 2, 1, 0, 2].map((b) => Array.from({ length: 50 }, (_, i) => reading(b * 50 + i, T0)));
    const packets = batches.map((b) => c.publishPacket(c.envelope(b, {}, T0)));
    const frame = Uint8Array.from(packets.flatMap((p) => [...p.bytes]));
    const got = await c.send(frame);
    expect(got.filter((p) => p.type === "puback").map((p) => (p as { packetId: number }).packetId)).toEqual(
      packets.map((p) => p.packetId),
    );
    const replies = got.flatMap((p) => (p.type === "publish" ? [JSON.parse(new TextDecoder().decode(p.payload))] : []));
    expect(replies.map((r) => [r.accepted, r.duplicate])).toEqual([[50, 0], [50, 0], [50, 0], [0, 50], [0, 50], [0, 50]]);
    expect((await snapshot(s, "dev-m")).summary.counters).toMatchObject({ accepted: 150, duplicate: 150, lost: 0 });
  });

  it("handles one publish split across frames, and several publishes in one frame", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const a = c.publishPacket(c.envelope([reading(1, T0)], {}, T0));
    const b = c.publishPacket(c.envelope([reading(2, T0)], {}, T0));
    // First frame: all of a and the first 7 bytes of b. Nothing of b is applied yet.
    const first = await c.send(Uint8Array.from([...a.bytes, ...b.bytes.subarray(0, 7)]));
    expect(first.map((p) => p.type)).toEqual(["publish", "puback"]);
    expect((await snapshot(s, "dev-m")).summary.max_seq).toBe(1);
    // The rest of b, a byte per frame.
    const rest = await c.send(...[...b.bytes.subarray(7)].map((byte) => Uint8Array.of(byte)));
    expect(rest).toEqual([
      expect.objectContaining({ type: "publish" }),
      { type: "puback", packetId: b.packetId },
    ]);
    expect((await snapshot(s, "dev-m")).summary.counters).toMatchObject({ accepted: 2, envelopes: 2 });
  });

  it("delivers the stale_epoch reply, so an MQTT device can recover as an HTTPS one does", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const httpsSecret = await s.provision("dev-h");
    for (const [readings, extra] of [
      [[reading(40, T0)], { epoch: 2000 }],
      [[reading(0, T0)], { epoch: 1000 }],
    ] as [Reading[], Record<string, unknown>][]) {
      const got = await c.publish(c.envelope(readings, extra, T0));
      const want = await viaHttps(s, "dev-h", httpsSecret, readings, extra);
      expect(got.reply).toEqual(want.body);
      expect(got.acked).toBe(true);
    }
    const last = await c.publish(c.envelope([reading(1, T0)], { epoch: 1000 }, T0));
    expect(last.reply).toEqual({ ok: true, accepted: 0, duplicate: 0, stale_epoch: 1, epoch: 2000 });
  });

  it("answers an envelope that can never be accepted with the HTTPS 400 body, acknowledged so it is not resent", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const httpsSecret = await s.provision("dev-h");
    const bodies: [string, (id: string) => string][] = [
      ["not JSON", () => "{not json"],
      ["unknown field", (id) => JSON.stringify({ v: 1, device_id: id, fw: "1.0", readings: [reading(1, T0)] })],
      ["another device's id", () => JSON.stringify({ v: 1, device_id: "someone-else", readings: [reading(1, T0)] })],
    ];
    for (const [name, body] of bodies) {
      const got = await c.publish(new TextEncoder().encode(body("dev-m")));
      const res = await s.post("dev-h", httpsSecret, body("dev-h"));
      expect(res.status, name).toBe(400);
      const { req_id: _a, ...want } = (await res.json()) as Record<string, unknown>;
      const { req_id, ...reply } = got.reply as Record<string, unknown>;
      expect(reply, name).toEqual(want);
      expect(req_id, name).toMatch(/^[0-9a-f]{12}$/);
      expect(got.acked, name).toBe(true);
    }
    const invalidUtf8 = await c.publish(Uint8Array.from([0x7b, 0xff, 0xfe, 0x7d]));
    expect(invalidUtf8.reply).toMatchObject({ ok: false, error: "malformed_json" });
    const [m, h] = [await snapshot(s, "dev-m"), await snapshot(s, "dev-h")];
    expect(m.summary.counters.rejected).toBe(4);
    expect(h.summary.counters.rejected).toBe(3);
    expect(m.summary.counters.accepted).toBe(0);
    expect(actorIngestLogs().map((l) => l.status)).toEqual([400, 400, 400, 400]);
  });

  it("delivers a queued command on the reply topic, and an ack in the next publish clears it", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const queued = (
      (await (await s.api("POST", "/v1/devices/dev-m/commands", { name: "set_interval", args: { seconds: 30 } })).json()) as {
        command: { id: string };
      }
    ).command;

    const first = await c.publish(c.envelope([reading(1, T0)], {}, T0));
    expect(first.reply).toEqual({
      ok: true,
      accepted: 1,
      duplicate: 0,
      cmds: [{ id: queued.id, name: "set_interval", args: { seconds: 30 } }],
    });
    const second = await c.publish(c.envelope([reading(2, T0)], {}, T0));
    expect(second.reply).not.toHaveProperty("cmds"); // not re-sent immediately
    expect((await snapshot(s, "dev-m")).commands[0]).toMatchObject({ id: queued.id, acked_ms: null, deliveries: 1 });

    const third = await c.publish(c.envelope([reading(3, T0)], { acks: [queued.id] }, T0));
    expect(third.reply).toEqual({ ok: true, accepted: 1, duplicate: 0 });
    expect((await snapshot(s, "dev-m")).commands[0]).toMatchObject({ id: queued.id, acked_ms: T0, deliveries: 1 });
  });

  it("answers a QoS 0 publish on the reply topic without a PUBACK", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const got = await c.send(c.publishPacket(c.envelope([reading(1, T0)], {}, T0), { qos: 0 }).bytes);
    expect(got.map((p) => p.type)).toEqual(["publish"]);
    expect((await snapshot(s, "dev-m")).summary.counters.accepted).toBe(1);
  });

  it("re-arms the silent-device watchdog on a publish, as an HTTPS request does", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const httpsSecret = await s.provision("dev-h");
    advance(s, 5_000);
    await c.publish(c.envelope([reading(1, s.clock.now())], {}, s.clock.now()));
    await viaHttps(s, "dev-h", httpsSecret, [reading(1, s.clock.now())]);
    expect(s.actors.alarmAt("dev-m")).not.toBeNull();
    expect(s.actors.alarmAt("dev-m")).toBe(s.actors.alarmAt("dev-h"));
  });
});

describe("MQTT session rules, through the actor", () => {
  it("closes on a publish to another device's topic and stores nothing for either device", async () => {
    const s = makeStack();
    await s.provision("dev-victim");
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const forged = new TextEncoder().encode(
      JSON.stringify({ v: 1, device_id: "dev-victim", sent_ts: T0, readings: [reading(1, T0)] }),
    );
    const got = await c.send(c.publishPacket(forged, { topic: telemetryTopic("dev-victim") }).bytes);
    expect(got).toEqual([]);
    expect(c.closed).toEqual({ code: CLOSE_NOT_AUTHORIZED, reason: "topic belongs to another device" });
    expect((await snapshot(s, "dev-victim")).exists).toBe(false);
    expect((await snapshot(s, "dev-m")).exists).toBe(false);
    expect(s.actors.socketCount("dev-m")).toBe(0);
  });

  it("closes when the MQTT client id names another device", async () => {
    const s = makeStack();
    await s.provision("dev-victim");
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"), { connect: false });
    const got = await c.send(encodeConnect({ clientId: "dev-victim" }));
    expect(got).toEqual([{ type: "connack", sessionPresent: false, returnCode: 2 }]);
    expect(c.closed?.code).toBe(CLOSE_NOT_AUTHORIZED);
  });

  it("closes on a publish before CONNECT, and stores nothing", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"), { connect: false });
    await c.send(c.publishPacket(c.envelope([reading(1, T0)], {}, T0)).bytes);
    expect(c.closed?.code).toBe(CLOSE_PROTOCOL);
    expect((await snapshot(s, "dev-m")).exists).toBe(false);
  });

  it("answers PINGREQ, and closes normally on DISCONNECT", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    expect(await c.send(encodePingreq())).toEqual([{ type: "pingresp" }]);
    await c.send(encodeDisconnect());
    expect(c.closed).toEqual({ code: 1000, reason: "client disconnect" });
    expect(s.actors.socketCount("dev-m")).toBe(0);
  });

  it("a new connection for the same device closes the old one", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-m");
    const first = await openMqtt(s, "dev-m", secret);
    await first.publish(first.envelope([reading(1, T0)], {}, T0));
    const second = await openMqtt(s, "dev-m", secret);
    await second.feed.idle();
    expect(first.closed?.code).toBe(CLOSE_TAKEN_OVER);
    expect(second.closed).toBeNull();
    expect(s.actors.socketCount("dev-m")).toBe(1);
    // State is the actor's, not the connection's: the new socket continues where the old one stopped.
    expect((await second.publish(second.envelope([reading(1, T0), reading(2, T0)], {}, T0))).reply).toEqual({
      ok: true,
      accepted: 1,
      duplicate: 1,
    });
  });

  it("a new connection takes over when it is accepted, before it has sent CONNECT", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-m");
    const first = await openMqtt(s, "dev-m", secret);
    const second = await openMqtt(s, "dev-m", secret, { connect: false });
    expect(first.closed).toEqual({ code: CLOSE_TAKEN_OVER, reason: "another connection opened for this device" });
    expect(second.closed).toBeNull();
    expect(s.actors.socketCount("dev-m")).toBe(1);
  });

  it("sockets that authenticate and never CONNECT do not pile up: there is one per device", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-m");
    const opened = [];
    for (let i = 0; i < 50; i++) opened.push(await openMqtt(s, "dev-m", secret, { connect: false }));
    expect(s.actors.socketCount("dev-m")).toBe(1);
    expect(opened.slice(0, -1).every((c) => c.closed?.code === CLOSE_TAKEN_OVER)).toBe(true);
    expect(opened.at(-1)?.closed).toBeNull();
  });

  it("closes a socket that has not sent CONNECT within the deadline", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"), { connect: false });
    expect(CONNECT_DEADLINE_MS).toBe(10_000);
    expect(s.actors.alarmAt("dev-m")).toBe(T0 + CONNECT_DEADLINE_MS);

    advance(s, CONNECT_DEADLINE_MS - 2000);
    expect(await s.actors.fireDueAlarms()).toBe(0);
    expect(c.closed).toBeNull();

    advance(s, 2000);
    expect(await s.actors.fireDueAlarms()).toBe(1);
    await c.feed.idle();
    expect(c.closed).toEqual({ code: CLOSE_PROTOCOL, reason: "no CONNECT within 10 s of the handshake" });
    expect(s.actors.socketCount("dev-m")).toBe(0);
    // Nothing left to wake up for, and no state was created for a socket that said nothing.
    expect(s.actors.alarmAt("dev-m")).toBeNull();
    expect((await snapshot(s, "dev-m")).exists).toBe(false);
  });

  it("a socket that connected in time is left alone when the deadline alarm fires", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    advance(s, CONNECT_DEADLINE_MS);
    expect(await s.actors.fireDueAlarms()).toBe(1);
    await c.feed.idle();
    expect(c.closed).toBeNull();
    expect(s.actors.alarmAt("dev-m")).toBeNull();
    const t = s.clock.now();
    expect((await c.publish(c.envelope([reading(1, t)], {}, t))).acked).toBe(true);
  });

  it("the CONNECT deadline borrows the watchdog's alarm and gives it back", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-m");
    // A device that has reported: its silent-device watchdog is armed.
    expect((await s.send("dev-m", secret, [reading(1, T0)])).status).toBe(200);
    const watchdogDue = s.actors.alarmAt("dev-m") as number;
    expect(watchdogDue).toBeGreaterThan(T0 + CONNECT_DEADLINE_MS);

    advance(s, 5000);
    const c = await openMqtt(s, "dev-m", secret, { connect: false });
    expect(s.actors.alarmAt("dev-m")).toBe(T0 + 5000 + CONNECT_DEADLINE_MS);

    // An HTTPS request in the meantime re-arms the watchdog; the deadline must survive that.
    advance(s, 1000);
    expect((await s.send("dev-m", secret, [reading(2, s.clock.now())])).status).toBe(200);
    expect(s.actors.alarmAt("dev-m")).toBe(T0 + 5000 + CONNECT_DEADLINE_MS);
    const newWatchdogDue = watchdogDue + 6000;

    advance(s, CONNECT_DEADLINE_MS - 1000);
    expect(await s.actors.fireDueAlarms()).toBe(1);
    await c.feed.idle();
    expect(c.closed?.code).toBe(CLOSE_PROTOCOL);
    // Fired early for the socket: the device is not offline, and the watchdog has its alarm back.
    expect(s.actors.alarmAt("dev-m")).toBe(newWatchdogDue);
    expect((await snapshot(s, "dev-m")).summary).toMatchObject({ online: true });

    // ...and it still does its own job at its own time.
    advance(s, newWatchdogDue - s.clock.now());
    expect(await s.actors.fireDueAlarms()).toBe(1);
    expect((await snapshot(s, "dev-m")).summary).toMatchObject({ online: false });
    expect(actorLogs().filter((l) => l.evt === "device_event" && l.type === "device_offline")).toHaveLength(1);
  });

  it("a later watchdog time is not pulled forward when no socket is waiting, nor an earlier one pushed back", async () => {
    const s = makeStack();
    const secret = await s.provision("dev-m");
    await s.send("dev-m", secret, [reading(1, T0)]);
    const watchdogDue = s.actors.alarmAt("dev-m") as number;
    // Nearly due: a socket accepted now has a deadline after the watchdog's.
    advance(s, watchdogDue - T0 - 3000);
    const c = await openMqtt(s, "dev-m", secret, { connect: false });
    expect(s.actors.alarmAt("dev-m")).toBe(watchdogDue);
    advance(s, 3000);
    expect(await s.actors.fireDueAlarms()).toBe(1);
    expect((await snapshot(s, "dev-m")).summary).toMatchObject({ online: false });
    // The socket's own deadline is next.
    expect(c.closed).toBeNull();
    expect(s.actors.alarmAt("dev-m")).toBe(watchdogDue - 3000 + CONNECT_DEADLINE_MS);
    advance(s, CONNECT_DEADLINE_MS - 3000);
    expect(await s.actors.fireDueAlarms()).toBe(1);
    await c.feed.idle();
    expect(c.closed?.code).toBe(CLOSE_PROTOCOL);
  });

  it("applies the deadline to the socket's next frame if the alarm never came", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"), { connect: false });
    advance(s, CONNECT_DEADLINE_MS + 1); // no alarm fired
    const got = await c.send(encodeConnect({ clientId: "dev-m" }));
    expect(got).toEqual([]);
    expect(c.closed).toEqual({ code: CLOSE_PROTOCOL, reason: "no CONNECT within 10 s of the handshake" });
  });

  it("closes on a frame carrying more than the per-frame packet limit, keeping what it handled", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const packets = Array.from({ length: MAX_PACKETS_PER_FRAME + 4 }, (_, i) => c.publishPacket(c.envelope([reading(i + 1, T0)], {}, T0)));
    const got = await c.send(Uint8Array.from(packets.flatMap((p) => [...p.bytes])));
    expect(got.filter((p) => p.type === "puback")).toHaveLength(MAX_PACKETS_PER_FRAME);
    expect(c.closed?.code).toBe(CLOSE_TOO_LARGE);
    expect((await snapshot(s, "dev-m")).summary.max_seq).toBe(MAX_PACKETS_PER_FRAME);
  });

  it("closes on a publish to a wildcard topic with the code for a topic that is not the device's", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    await c.send(c.publishPacket(c.envelope([reading(1, T0)], {}, T0), { topic: "fl/+/t" }).bytes);
    expect(c.closed).toEqual({ code: CLOSE_NOT_AUTHORIZED, reason: "a PUBLISH topic cannot contain a wildcard" });
    expect((await snapshot(s, "dev-m")).exists).toBe(false);
  });

  it("deleting a device closes its connection", async () => {
    const s = makeStack();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    await c.publish(c.envelope([reading(1, T0)], {}, T0));
    expect((await s.api("DELETE", "/v1/devices/dev-m")).status).toBe(200);
    await c.feed.idle();
    expect(c.closed).toEqual({ code: CLOSE_REVOKED, reason: "device deleted" });
    expect(s.actors.socketCount("dev-m")).toBe(0);
  });

  it("refuses a socket that did not come through the front door", async () => {
    const s = makeStack();
    const handoff = (await s.actors
      .namespace()
      .idFromName("dev-m")
      .fetch(new Request("https://ingest.test/v1/mqtt", { headers: { upgrade: "websocket" } }))) as unknown as FakeWsHandoff;
    let closed: number | null = null;
    const feed = handoff.accept({ send: () => {}, close: (code) => (closed = code) }, "mqtt");
    await feed.idle();
    expect(closed).toBe(CLOSE_NOT_AUTHORIZED);
  });
});

describe("MQTT publish: acknowledgement follows the write", () => {
  /** An actor whose storage write fails for any envelope containing seq 99. */
  class Flaky extends Device {
    override async ingest(call: IngestCall): Promise<IngestReply> {
      const reply = await super.ingest(call);
      if (call.input.readings.some((r) => r.seq === 99)) throw new Error("state store unavailable");
      return reply;
    }
  }

  it("when a publish cannot be stored, nothing in that frame is acknowledged or kept, and the socket closes 1011", async () => {
    const s = makeStack({ actorClass: Flaky });
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    expect((await c.publish(c.envelope([reading(1, T0)], {}, T0))).acked).toBe(true);

    const good = c.publishPacket(c.envelope([reading(2, T0)], {}, T0));
    const bad = c.publishPacket(c.envelope([reading(99, T0)], {}, T0));
    const got = await c.send(Uint8Array.from([...good.bytes, ...bad.bytes]));

    // No PUBACK for seq 2 either: its write shared the failed turn and did not commit.
    expect(got).toEqual([]);
    expect(c.closed?.code).toBe(1011);
    const snap = await snapshot(s, "dev-m");
    expect(snap.window.map((e) => e.seq)).toEqual([1]);
    expect(snap.summary.counters).toMatchObject({ accepted: 1, envelopes: 1 });
    expect(actorLogs().filter((l) => l.evt === "mqtt_frame_rolled_back")).toMatchObject([
      { level: "error", device_id: "dev-m", error: expect.stringContaining("state store unavailable") },
    ]);

    // The device reconnects and sends both again; this time the good one lands.
    const again = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    expect((await again.publish(again.envelope([reading(2, T0)], {}, T0))).reply).toEqual({ ok: true, accepted: 1, duplicate: 0 });
  });

  it("logs nothing a rolled-back frame did: no 'accepted', no device event, one line saying it was rolled back", async () => {
    const s = makeStack({ actorClass: Flaky });
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    vi.mocked(console.log).mockClear();

    // The device's very first reading (which would log device_online and
    // "accepted seq 1"), then one that cannot be stored, in the same frame.
    const good = c.publishPacket(c.envelope([reading(1, T0)], {}, T0));
    const bad = c.publishPacket(c.envelope([reading(99, T0)], {}, T0));
    expect(await c.send(Uint8Array.from([...good.bytes, ...bad.bytes]))).toEqual([]);
    expect(c.closed?.code).toBe(1011);
    expect((await snapshot(s, "dev-m")).exists).toBe(false);

    // Nothing was stored, so nothing may say that something was.
    const lines = actorLogs();
    expect(lines.filter((l) => l.evt === "ingest" || l.evt === "device_event" || l.evt === "envelope_rejected")).toEqual([]);
    const rolledBack = lines.filter((l) => l.evt === "mqtt_frame_rolled_back");
    expect(rolledBack).toHaveLength(1);
    // Withheld: device_online, the first publish's ingest line, the second's error line (at least).
    expect(rolledBack[0]?.log_lines_withheld).toBeGreaterThanOrEqual(3);

    // A frame that is applied logs as it always did, in order, once.
    const again = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    vi.mocked(console.log).mockClear();
    const a = again.publishPacket(again.envelope([reading(1, T0)], {}, T0));
    const b = again.publishPacket(again.envelope([reading(2, T0)], {}, T0));
    await again.send(Uint8Array.from([...a.bytes, ...b.bytes]));
    expect(
      actorLogs()
        .filter((l) => l.evt === "ingest" || l.evt === "device_event")
        .map((l) => [l.evt, l.evt === "ingest" ? l.seq : l.type]),
    ).toEqual([
      ["device_event", "device_online"],
      ["ingest", 1],
      ["ingest", 2],
    ]);
  });

  it("the acknowledgement is not sent until the storage write has resolved, however slow the store", async () => {
    // A store that takes 20 ms to accept a write. If ingest() did not wait for
    // it, the reply and the PUBACK would be on the wire before "written".
    const order: string[] = [];
    class SlowStore extends Device {
      override async ingest(call: IngestCall): Promise<IngestReply> {
        const put = this.ctx.storage.put.bind(this.ctx.storage);
        this.ctx.storage.put = async (key, value) => {
          await put(key, value);
          await new Promise((resolve) => setTimeout(resolve, 20));
          order.push("written");
        };
        try {
          return await super.ingest(call);
        } finally {
          this.ctx.storage.put = put;
        }
      }
    }
    const s = makeStack({ actorClass: SlowStore });
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    c.onFrame = () => order.push("frame");
    const got = await c.publish(c.envelope([reading(1, T0)], {}, T0));
    expect(got.acked).toBe(true);
    expect(order).toEqual(["written", "frame", "frame"]); // write, then reply, then PUBACK
  });
});

describe("MQTT: fleet config and the registry on an open connection", () => {
  const hot = (seq: number, t: number) => reading(seq, t, { temp_c: 30 });
  const setThreshold = (s: Stack, high: number) =>
    s.kv.put(CONFIG_KEY, JSON.stringify({ ...DEFAULT_CONFIG, temp_high_c: high, temp_clear_c: high - 2, consecutive: 1 }));

  it("with KV readable from the actor: a threshold changed in KV applies within the 15 s cache, no reconnect", async () => {
    const s = makeStack({ actorKv: true });
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    // 30 °C is under the default 35 °C threshold.
    expect((await c.publish(c.envelope([hot(1, T0)], {}, T0))).reply).not.toHaveProperty("alerts");
    expect(actorIngestLogs().at(-1)).toMatchObject({ config_src: "kv" });
    expect(actorIngestLogs().at(-1)).not.toHaveProperty("config_age_ms");

    await setThreshold(s, 25);
    advance(s, CONFIG_CACHE_TTL_MS - 1);
    const t1 = s.clock.now();
    expect((await c.publish(c.envelope([hot(2, t1)], {}, t1))).reply, "still cached").not.toHaveProperty("alerts");
    advance(s, 2);
    const t2 = s.clock.now();
    expect((await c.publish(c.envelope([hot(3, t2)], {}, t2))).reply).toMatchObject({ alerts: ["over_temp"] });
    expect(c.closed).toBeNull();
  });

  it("without KV in the actor: the handshake's config holds for the connection, and a reconnect picks up the change", async () => {
    const s = makeStack({ actorKv: false });
    const secret = await s.provision("dev-m");
    const c = await openMqtt(s, "dev-m", secret);
    await setThreshold(s, 25);
    advance(s, 10 * 60_000);
    const t1 = s.clock.now();
    expect((await c.publish(c.envelope([hot(1, t1)], {}, t1))).reply).not.toHaveProperty("alerts");
    // The log says so, with the age, so the stale case is visible rather than assumed away.
    expect(actorIngestLogs().at(-1)).toMatchObject({ config_src: "handshake", config_age_ms: 10 * 60_000 });

    const fresh = await openMqtt(s, "dev-m", secret);
    expect((await fresh.publish(fresh.envelope([hot(2, t1)], {}, t1))).reply).toMatchObject({ alerts: ["over_temp"] });
  });

  it("the handshake carries the config in force at that moment, not the defaults", async () => {
    const s = makeStack({ actorKv: false });
    await setThreshold(s, 25);
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    expect((await c.publish(c.envelope([hot(1, T0)], {}, T0))).reply).toMatchObject({ alerts: ["over_temp"] });
  });

  it("with KV readable but failing: keeps the last config it read, and says so", async () => {
    const s = makeStack({ actorKv: true });
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    await setThreshold(s, 25);
    advance(s, CONFIG_CACHE_TTL_MS + 1);
    const t1 = s.clock.now();
    expect((await c.publish(c.envelope([hot(1, t1)], {}, t1))).reply).toMatchObject({ alerts: ["over_temp"] });
    s.kv.failReads = true;
    advance(s, REGISTRY_CACHE_TTL_MS + 1);
    const t2 = s.clock.now();
    const got = await c.publish(c.envelope([hot(2, t2)], {}, t2));
    expect(got.acked).toBe(true);
    expect(got.reply).toMatchObject({ accepted: 1, alerts: ["over_temp"] });
    expect(actorIngestLogs().at(-1)).toMatchObject({ config_src: "kv_last_known", config_age_ms: REGISTRY_CACHE_TTL_MS + 1 });
  });

  it("with KV readable from the actor: disabling a device ends its connection on the next publish after the 30 s cache", async () => {
    const s = makeStack({ actorKv: true });
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    expect((await c.publish(c.envelope([reading(1, T0)], {}, T0))).acked).toBe(true);
    await s.api("PATCH", "/v1/devices/dev-m", { enabled: false });
    advance(s, REGISTRY_CACHE_TTL_MS + 1);
    const t = s.clock.now();
    const got = await c.publish(c.envelope([reading(2, t)], {}, t));
    expect(got.acked).toBe(false);
    expect(got.reply).toBeNull();
    expect(c.closed).toEqual({ code: CLOSE_REVOKED, reason: "device disabled" });
    expect((await snapshot(s, "dev-m")).summary.max_seq).toBe(1);
    expect(actorIngestLogs().at(-1)).toMatchObject({ transport: "mqtt", status: 403, reason: "device_disabled" });
  });

  it("with KV readable from the actor: rotating the key ends the connection that used the old one", async () => {
    const s = makeStack({ actorKv: true });
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    await c.publish(c.envelope([reading(1, T0)], {}, T0));
    await s.api("POST", "/v1/devices/dev-m/rotate");
    advance(s, REGISTRY_CACHE_TTL_MS + 1);
    const t = s.clock.now();
    expect((await c.publish(c.envelope([reading(2, t)], {}, t))).acked).toBe(false);
    expect(c.closed).toEqual({ code: CLOSE_REVOKED, reason: "key rotated" });
  });

  it.each([
    ["with KV readable from the actor", true],
    ["without KV in the actor", false],
  ])("%s: a deleted device that reconnects inside the function's cache gets no working socket", async (_name, actorKv) => {
    const s = makeStack({ actorKv });
    const secret = await s.provision("dev-m");
    const c1 = await openMqtt(s, "dev-m", secret);
    expect((await c1.publish(c1.envelope([reading(1, T0)], {}, T0))).acked).toBe(true);

    advance(s, 5000);
    expect((await s.api("DELETE", "/v1/devices/dev-m")).status).toBe(200);
    await c1.feed.idle();
    expect(c1.closed).toEqual({ code: CLOSE_REVOKED, reason: "device deleted" });

    // The same secret, one second later: the function still has the entry cached and
    // hands the upgrade over. The actor knows better and closes the socket as it arrives.
    advance(s, 1000);
    expect(await upgrade(s, "dev-m", secret)).toBeInstanceOf(FakeWsHandoff);
    const c2 = await openMqtt(s, "dev-m", secret, { connect: false });
    expect(c2.closed).toEqual({ code: CLOSE_REVOKED, reason: "device deleted" });
    expect(s.actors.socketCount("dev-m")).toBe(0);

    // Whatever it sends, now or once every cache has expired, goes nowhere.
    for (const wait of [0, REGISTRY_CACHE_TTL_MS + 1000, 30 * 60_000]) {
      advance(s, wait);
      const t = s.clock.now();
      const got = await c2.send(encodeConnect({ clientId: "dev-m" }), c2.publishPacket(c2.envelope([reading(2, t)], {}, t)).bytes);
      expect(got).toEqual([]);
    }
    expect(((await upgrade(s, "dev-m", secret)) as Response).status).toBe(401);
    // The delete stands: the wiped actor was not written to again.
    expect((await s.actors.namespace().idFromName("dev-m").snapshot(s.clock.now())).exists).toBe(false);
    expect(s.actors.alarmAt("dev-m")).toBeNull();
  });

  it("with KV readable from the actor: a retired registry entry ends a reconnected socket at its first publish past the cache window", async () => {
    // The delete's two steps are the registry (entry retired) and the actor
    // (wiped). Here the second never happened, so the actor itself knows
    // nothing of the delete; what it can find is that the entry is missing
    // from KV, and the record the delete left there.
    const s = makeStack({ actorKv: true });
    const secret = await s.provision("dev-m");
    const c1 = await openMqtt(s, "dev-m", secret);
    expect((await c1.publish(c1.envelope([reading(1, T0)], {}, T0))).acked).toBe(true);
    advance(s, 5000);
    const entry = await s.apiDeps.registry.readDevice("dev-m");
    await s.apiDeps.registry.retireDevice(entry as NonNullable<typeof entry>);

    advance(s, 1000);
    const c2 = await openMqtt(s, "dev-m", secret); // accepted from the function's cache
    expect(c2.closed).toBeNull();
    advance(s, REGISTRY_CACHE_TTL_MS + 1000);
    expect(((await upgrade(s, "dev-m", secret)) as Response).status).toBe(401);
    const t = s.clock.now();
    const got = await c2.publish(c2.envelope([reading(2, t)], {}, t));
    expect(got.acked).toBe(false);
    expect(got.reply).toBeNull();
    expect(c2.closed).toEqual({ code: CLOSE_REVOKED, reason: "device deleted" });
    expect(actorIngestLogs().at(-1)).toMatchObject({ transport: "mqtt", status: 401, reason: "device_deleted" });
    expect((await s.actors.namespace().idFromName("dev-m").snapshot(t)).summary.max_seq).toBe(1);
    expect(s.actors.socketCount("dev-m")).toBe(0);
  });

  it("the same, when the actor that revokes has never read the device's entry itself", async () => {
    // A runtime with no memory of the device at all: empty storage, empty cache.
    const s = makeStack();
    const secret = await s.provision("dev-m");
    await upgrade(s, "dev-m", secret); // fills the function's cache; never redeemed
    advance(s, 5000);
    expect((await s.api("DELETE", "/v1/devices/dev-m")).status).toBe(200);
    advance(s, 1000);
    const { FakeActorRuntime } = await import("../local/fakes");
    const actors = new FakeActorRuntime(Device, s.clock.now, { FLEET_KV: s.kv });
    s.mqttDeps.devices = actors.namespace();
    const c = await openMqtt(s, "dev-m", secret);
    const t = s.clock.now();
    expect((await c.publish(c.envelope([reading(1, t)], {}, t))).acked).toBe(false);
    expect(c.closed).toEqual({ code: CLOSE_REVOKED, reason: "device deleted" });
    expect((await actors.namespace().idFromName("dev-m").snapshot(t)).exists).toBe(false);
  });

  it("a re-registered device is not taken for its deleted predecessor", async () => {
    const s = makeStack({ actorKv: true });
    const old = await s.provision("dev-m");
    const c1 = await openMqtt(s, "dev-m", old);
    await c1.publish(c1.envelope([reading(1, T0)], {}, T0));
    await s.api("DELETE", "/v1/devices/dev-m");
    await c1.feed.idle();
    // Registered again at once: generation 2, while the delete's record says 1 was retired.
    const secret = await s.provision("dev-m");
    expect(secret).not.toBe(old);
    advance(s, REGISTRY_CACHE_TTL_MS + 1); // the function forgets the deleted entry
    const c2 = await openMqtt(s, "dev-m", secret);
    const t = s.clock.now();
    expect((await c2.publish(c2.envelope([reading(1, t)], {}, t))).reply).toEqual({ ok: true, accepted: 1, duplicate: 0 });
    expect(c2.closed).toBeNull();
    // ...while the predecessor's secret stays out, however it gets as far as the actor.
    await s.api("DELETE", "/v1/devices/dev-m");
    const third = await s.provision("dev-m");
    advance(s, 1000);
    const stale = await openMqtt(s, "dev-m", secret, { connect: false }); // generation 2, from the function's cache
    expect(stale.closed).toEqual({ code: CLOSE_REVOKED, reason: "device deleted" });
    advance(s, REGISTRY_CACHE_TTL_MS);
    expect((await openMqtt(s, "dev-m", third)).closed).toBeNull(); // generation 3
  });

  it("a stale entry in the actor's cache does not end a connection made with the new key", async () => {
    const s = makeStack({ actorKv: true });
    const c1 = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    // t=20 s: a publish refills the actor's cache with generation 1, good until t=50 s.
    advance(s, 20_000);
    let t = s.clock.now();
    expect((await c1.publish(c1.envelope([reading(1, t)], {}, t))).acked).toBe(true);
    // t=25 s: the key is rotated. t=35 s: the device is back with the new secret; the
    // function's cache (filled at t=0) has expired, so it reads generation 2 and accepts.
    advance(s, 5000);
    const { secret } = (await (await s.api("POST", "/v1/devices/dev-m/rotate")).json()) as { secret: string };
    advance(s, 10_000);
    const c2 = await openMqtt(s, "dev-m", secret);
    t = s.clock.now();
    const got = await c2.publish(c2.envelope([reading(2, t)], {}, t));
    expect(c2.closed).toBeNull();
    expect(got.acked).toBe(true);
    expect(got.reply).toEqual({ ok: true, accepted: 1, duplicate: 0 });
    expect((await snapshot(s, "dev-m")).summary.max_seq).toBe(2);
  });

  it("a stale 'disabled' in the actor's cache does not end a connection made after the device was re-enabled", async () => {
    const s = makeStack({ actorKv: true });
    const secret = await s.provision("dev-m");
    const c1 = await openMqtt(s, "dev-m", secret);
    let t = s.clock.now();
    await c1.publish(c1.envelope([reading(1, t)], {}, t));
    await s.api("PATCH", "/v1/devices/dev-m", { enabled: false });
    advance(s, REGISTRY_CACHE_TTL_MS + 1);
    t = s.clock.now();
    await c1.publish(c1.envelope([reading(2, t)], {}, t));
    expect(c1.closed).toEqual({ code: CLOSE_REVOKED, reason: "device disabled" }); // the actor's cache now says "disabled"

    await s.api("PATCH", "/v1/devices/dev-m", { enabled: true });
    advance(s, 5000);
    const c2 = await openMqtt(s, "dev-m", secret);
    t = s.clock.now();
    const got = await c2.publish(c2.envelope([reading(2, t)], {}, t));
    expect(c2.closed).toBeNull();
    expect(got.reply).toEqual({ ok: true, accepted: 1, duplicate: 0 });
  });

  it("a mismatch the fresh read confirms still ends the connection: the old key after a rotation, inside the cache window", async () => {
    // The reverse of the two above: here the function's cache is the stale one
    // (it accepts the old secret), and the registry really has moved on.
    const s = makeStack({ actorKv: true });
    const old = await s.provision("dev-m");
    await upgrade(s, "dev-m", old); // fills the function's cache with generation 1
    await s.api("POST", "/v1/devices/dev-m/rotate");
    const c = await openMqtt(s, "dev-m", old);
    const t = s.clock.now();
    expect((await c.publish(c.envelope([reading(1, t)], {}, t))).acked).toBe(false);
    expect(c.closed).toEqual({ code: CLOSE_REVOKED, reason: "key rotated" });
  });

  it("does not revoke on a cached entry it could not re-read", async () => {
    const s = makeStack({ actorKv: true });
    const c1 = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    advance(s, 20_000);
    let t = s.clock.now();
    await c1.publish(c1.envelope([reading(1, t)], {}, t));
    advance(s, 5000);
    const { secret } = (await (await s.api("POST", "/v1/devices/dev-m/rotate")).json()) as { secret: string };
    advance(s, 10_000);
    const c2 = await openMqtt(s, "dev-m", secret);
    s.kv.failReads = true; // the actor's cache says generation 1 and KV cannot be asked
    t = s.clock.now();
    const got = await c2.publish(c2.envelope([reading(2, t)], {}, t));
    expect(c2.closed).toBeNull();
    expect(got.acked).toBe(true);
    expect(actorIngestLogs().at(-1)).toMatchObject({ status: 200, config_src: "handshake" });
  });

  it("without KV in the actor: a disabled device keeps its open connection (the documented bound is the connection's life)", async () => {
    const s = makeStack({ actorKv: false });
    const secret = await s.provision("dev-m");
    const c = await openMqtt(s, "dev-m", secret);
    await s.api("PATCH", "/v1/devices/dev-m", { enabled: false });
    advance(s, REGISTRY_CACHE_TTL_MS + 1);
    const t = s.clock.now();
    expect((await c.publish(c.envelope([reading(1, t)], {}, t))).acked).toBe(true);
    // ...but it cannot open another.
    expect(((await upgrade(s, "dev-m", secret)) as Response).status).toBe(403);
  });

  it("a KV binding that cannot see the registry revokes nothing and is not used for config", async () => {
    // An actor runtime could resolve FLEET_KV to something that is not the
    // function's namespace. A missing entry there must not read as "deleted".
    const s = makeStack();
    const { FakeActorRuntime, FakeKv } = await import("../local/fakes");
    const wrongKv = new FakeKv(s.clock.now);
    await wrongKv.put(CONFIG_KEY, JSON.stringify({ ...DEFAULT_CONFIG, temp_high_c: 25, temp_clear_c: 23, consecutive: 1 }));
    const actors = new FakeActorRuntime(Device, s.clock.now, { FLEET_KV: wrongKv });
    s.mqttDeps.devices = actors.namespace();
    const c = await openMqtt(s, "dev-m", await s.provision("dev-m"));
    const got = await c.publish(c.envelope([hot(1, T0)], {}, T0));
    expect(got.acked).toBe(true);
    expect(got.reply).toEqual({ ok: true, accepted: 1, duplicate: 0 }); // the real config: 35 °C
    expect(c.closed).toBeNull();
    expect(actorIngestLogs().at(-1)).toMatchObject({ config_src: "handshake" });

    // ...and it is not asked again on every publish: once per cache lifetime.
    const asked = wrongKv.reads;
    for (let i = 2; i <= 6; i++) {
      advance(s, 5000);
      const t = s.clock.now();
      expect((await c.publish(c.envelope([hot(i, t)], {}, t))).acked).toBe(true);
    }
    expect(wrongKv.reads).toBe(asked);
    advance(s, REGISTRY_CACHE_TTL_MS);
    const t = s.clock.now();
    expect((await c.publish(c.envelope([hot(7, t)], {}, t))).acked).toBe(true);
    expect(wrongKv.reads).toBeGreaterThan(asked);
    expect(c.closed).toBeNull();
  });
});
