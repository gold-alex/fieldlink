import { describe, expect, it } from "vitest";
import {
  CLOSE_NOT_AUTHORIZED,
  CLOSE_PROTOCOL,
  CLOSE_TOO_LARGE,
  CLOSE_UNSUPPORTED,
  CONNACK_BAD_PROTOCOL,
  CONNACK_ID_REJECTED,
  MAX_REMAINING_LENGTH,
  MqttDecoder,
  type MqttPacket,
  encodeConnack,
  encodeConnect,
  encodeDisconnect,
  encodePingreq,
  encodePuback,
  encodePublish,
  encodeRemainingLength,
  encodeSubscribe,
} from "../shared/src/mqtt";
import { type FrameOutput, MAX_PACKETS_PER_FRAME, MqttSession, type PublishOutcome } from "../shared/src/mqtt-session";

const text = (s: string) => new TextEncoder().encode(s);
const join = (...parts: Uint8Array[]) => Uint8Array.from(parts.flatMap((p) => [...p]));

function decode(out: FrameOutput): MqttPacket[] {
  const d = new MqttDecoder(MAX_REMAINING_LENGTH);
  for (const frame of out.send) d.push(frame);
  const packets: MqttPacket[] = [];
  for (let p = d.next(); p !== null; p = d.next()) packets.push(p);
  return packets;
}

function make(onPublish?: (payload: Uint8Array) => Promise<PublishOutcome>) {
  const published: string[] = [];
  const connects: number[] = [];
  const session = new MqttSession({
    deviceId: "dev-1",
    maxPayloadBytes: 1000,
    onPublish:
      onPublish ??
      (async (payload) => {
        const body = new TextDecoder().decode(payload);
        published.push(body);
        return { reply: text(`re:${body}`) };
      }),
    onConnect: ({ keepAlive }) => connects.push(keepAlive),
  });
  const frame = (...packets: Uint8Array[]) => session.handleFrame(join(...packets), true);
  return { session, published, connects, frame };
}

const CONNECT = encodeConnect({ clientId: "dev-1", keepAlive: 45 });
/** A 3.1.1 CONNECT with the given connect flags and payload bytes. */
const connectWith = (flags: number, payload: number[]) => {
  const body = [0, 4, ...text("MQTT"), 4, flags, 0, 0, ...payload];
  return Uint8Array.from([0x10, ...encodeRemainingLength(body.length), ...body]);
};
const SUBSCRIBE = encodeSubscribe(1, [{ topic: "fl/dev-1/r", qos: 1 }]);
const pub = (body: string, id: number | null = 1, topic = "fl/dev-1/t") =>
  id === null
    ? encodePublish({ topic, payload: text(body) })
    : encodePublish({ topic, payload: text(body), qos: 1, packetId: id });

describe("MQTT session: opening", () => {
  it("answers CONNECT with CONNACK 0 and no stored session", async () => {
    const { frame, session, connects } = make();
    const out = await frame(CONNECT);
    expect(decode(out)).toEqual([{ type: "connack", sessionPresent: false, returnCode: 0 }]);
    expect(out.close).toBeNull();
    expect(session.connected).toBe(true);
    expect(connects).toEqual([45]);
  });

  it.each([
    ["PUBLISH", pub("x")],
    ["SUBSCRIBE", SUBSCRIBE],
    ["PINGREQ", encodePingreq()],
    ["DISCONNECT", encodeDisconnect()],
  ])("closes when the first packet is %s, and applies nothing", async (_name, packet) => {
    const { frame, published } = make();
    const out = await frame(packet);
    expect(out.close).toEqual({ code: CLOSE_PROTOCOL, reason: "the first packet must be CONNECT" });
    expect(out.send).toEqual([]);
    expect(published).toEqual([]);
  });

  it("closes on a second CONNECT", async () => {
    const { frame } = make();
    await frame(CONNECT);
    expect((await frame(CONNECT)).close?.code).toBe(CLOSE_PROTOCOL);
  });

  it("refuses a client id that is not the authenticated device: CONNACK 2, then close", async () => {
    const { frame, session, connects } = make();
    const out = await frame(encodeConnect({ clientId: "dev-2" }));
    expect(decode(out)).toEqual([{ type: "connack", sessionPresent: false, returnCode: CONNACK_ID_REJECTED }]);
    expect(out.close?.code).toBe(CLOSE_NOT_AUTHORIZED);
    expect(session.connected).toBe(false);
    expect(connects).toEqual([]);
  });

  it("refuses the device's own id behind a U+FEFF: that is another client id", async () => {
    const { frame, session } = make();
    const out = await frame(encodeConnect({ clientId: "\uFEFFdev-1" }));
    expect(decode(out)).toEqual([{ type: "connack", sessionPresent: false, returnCode: CONNACK_ID_REJECTED }]);
    expect(out.close?.code).toBe(CLOSE_NOT_AUTHORIZED);
    expect(session.connected).toBe(false);
  });

  it("refuses an empty client id the same way", async () => {
    const out = await make().frame(encodeConnect({ clientId: "" }));
    expect(out.close?.code).toBe(CLOSE_NOT_AUTHORIZED);
  });

  it("refuses another protocol level with CONNACK 1, then close", async () => {
    const raw = Uint8Array.from([0x10, 14, 0, 4, ...text("MQTT"), 5, 2, 0, 0, 0, 0, 1, 99]); // MQTT 5
    const out = await make().session.handleFrame(raw, true);
    expect(decode(out)).toEqual([{ type: "connack", sessionPresent: false, returnCode: CONNACK_BAD_PROTOCOL }]);
    expect(out.close?.code).toBe(CLOSE_UNSUPPORTED);
  });

  it.each([
    ["a stored session (clean session off)", encodeConnect({ clientId: "dev-1", cleanSession: false })],
    // flags: clean session + will; payload: client id, will topic, will message
    ["a will", connectWith(0x06, [0, 5, ...text("dev-1"), 0, 1, 119, 0, 1, 109])],
    // flags: clean session + username; payload: client id, username
    ["a username", connectWith(0x82, [0, 5, ...text("dev-1"), 0, 1, 117])],
  ])("refuses %s as unsupported, without a CONNACK", async (_name, raw) => {
    const { session } = make();
    const out = await session.handleFrame(raw, true);
    expect(out.close?.code).toBe(CLOSE_UNSUPPORTED);
    expect(out.send).toEqual([]);
    expect(session.connected).toBe(false);
  });

  it("refuses a text frame", async () => {
    const out = await make().session.handleFrame(CONNECT, false);
    expect(out.close).toEqual({ code: CLOSE_PROTOCOL, reason: "MQTT travels in binary WebSocket frames" });
  });
});

describe("MQTT session: publishing", () => {
  it("QoS 1 is applied, then acknowledged with its packet id", async () => {
    const { frame, published } = make();
    await frame(CONNECT);
    const out = await frame(pub("a", 77));
    expect(published).toEqual(["a"]);
    expect(decode(out)).toEqual([{ type: "puback", packetId: 77 }]);
  });

  it("once subscribed, the reply is queued immediately before the PUBACK it belongs to", async () => {
    const { frame } = make();
    await frame(CONNECT, SUBSCRIBE);
    const out = await frame(pub("a", 5), pub("b", 6));
    expect(decode(out)).toEqual([
      { type: "publish", topic: "fl/dev-1/r", payload: text("re:a"), qos: 0, dup: false, retain: false },
      { type: "puback", packetId: 5 },
      { type: "publish", topic: "fl/dev-1/r", payload: text("re:b"), qos: 0, dup: false, retain: false },
      { type: "puback", packetId: 6 },
    ]);
  });

  it("QoS 0 is applied and answered on the reply topic, with no PUBACK", async () => {
    const { frame, published } = make();
    await frame(CONNECT, SUBSCRIBE);
    const out = await frame(pub("a", null));
    expect(published).toEqual(["a"]);
    expect(decode(out).map((p) => p.type)).toEqual(["publish"]);
  });

  it("a retransmission (DUP) is handed on like any other publish: dedupe is by seq, not by packet", async () => {
    const { frame, published } = make();
    await frame(CONNECT);
    const out = await frame(encodePublish({ topic: "fl/dev-1/t", payload: text("a"), qos: 1, packetId: 3, dup: true }));
    expect(published).toEqual(["a"]);
    expect(decode(out)).toEqual([{ type: "puback", packetId: 3 }]);
  });

  it.each([
    ["another device's telemetry topic", "fl/dev-2/t", "topic belongs to another device"],
    ["its own reply topic", "fl/dev-1/r", "publish only to fl/dev-1/t"],
    ["an arbitrary topic", "sensors/kitchen", "publish only to fl/dev-1/t"],
    ["a prefix of its own topic", "fl/dev-1/t/extra", "publish only to fl/dev-1/t"],
    // One close code for every topic a device may not publish to, wildcards included.
    ["a multi-level wildcard", "fl/#", "a PUBLISH topic cannot contain a wildcard"],
    ["a single-level wildcard where its id goes", "fl/+/t", "a PUBLISH topic cannot contain a wildcard"],
    ["its own topic behind a U+FEFF", "\uFEFFfl/dev-1/t", "publish only to fl/dev-1/t"],
  ])("closes on a publish to %s and applies nothing", async (_name, topic, reason) => {
    const { frame, published } = make();
    await frame(CONNECT);
    const out = await frame(pub("a", 1, topic));
    expect(out.close).toEqual({ code: CLOSE_NOT_AUTHORIZED, reason });
    expect(out.send).toEqual([]);
    expect(published).toEqual([]);
  });

  it("closes on a retained publish", async () => {
    const { frame, published } = make();
    await frame(CONNECT);
    const out = await frame(encodePublish({ topic: "fl/dev-1/t", payload: text("a"), retain: true }));
    expect(out.close?.code).toBe(CLOSE_UNSUPPORTED);
    expect(published).toEqual([]);
  });

  it("closes on QoS 2", async () => {
    const { frame, published, session } = make();
    await frame(CONNECT);
    // PUBLISH, QoS 2, topic fl/dev-1/t, packet id 1, payload "a"
    const out = await session.handleFrame(Uint8Array.from([0x34, 15, 0, 10, ...text("fl/dev-1/t"), 0, 1, 97]), true);
    expect(out.close?.code).toBe(CLOSE_UNSUPPORTED);
    expect(published).toEqual([]);
  });

  it("accepts a payload at the limit and closes on one byte more", async () => {
    const { frame, published } = make();
    await frame(CONNECT);
    expect((await frame(pub("x".repeat(1000)))).close).toBeNull();
    const out = await frame(pub("x".repeat(1001)));
    expect(out.close?.code).toBe(CLOSE_TOO_LARGE);
    expect(published).toHaveLength(1);
  });

  it("closes on a packet far over the limit from its header, before the body is sent", async () => {
    const { frame, session } = make();
    await frame(CONNECT);
    const header = Uint8Array.from([0x32, ...encodeRemainingLength(1_000_000)]);
    const out = await session.handleFrame(header, true);
    expect(out.close?.code).toBe(CLOSE_TOO_LARGE);
  });

  it("an outcome that asks to close is not acknowledged", async () => {
    const { frame } = make(async () => ({ close: { code: 4005, reason: "device disabled" } }));
    await frame(CONNECT, SUBSCRIBE);
    const out = await frame(pub("a", 9));
    expect(out.send).toEqual([]);
    expect(out.close).toEqual({ code: 4005, reason: "device disabled" });
  });
});

describe("MQTT session: subscribing", () => {
  it("grants the device's own reply topic at QoS 0, whatever QoS was asked", async () => {
    const { frame } = make();
    await frame(CONNECT);
    const out = await frame(encodeSubscribe(42, [{ topic: "fl/dev-1/r", qos: 2 }]));
    expect(decode(out)).toEqual([{ type: "suback", packetId: 42, returnCodes: [0] }]);
  });

  it("publishes no reply to a client that did not subscribe", async () => {
    const { frame } = make();
    await frame(CONNECT);
    expect(decode(await frame(pub("a", 1))).map((p) => p.type)).toEqual(["puback"]);
  });

  it.each([
    ["another device's reply topic", "fl/dev-2/r", "topic belongs to another device"],
    ["a multi-level wildcard", "fl/#", "wildcard subscriptions are not available"],
    ["a single-level wildcard", "fl/+/r", "wildcard subscriptions are not available"],
    ["its own telemetry topic", "fl/dev-1/t", "subscribe only to fl/dev-1/r"],
    ["its own reply topic behind a U+FEFF", "\uFEFFfl/dev-1/r", "subscribe only to fl/dev-1/r"],
  ])("closes on a subscription to %s", async (_name, topic, reason) => {
    const { frame } = make();
    await frame(CONNECT);
    const out = await frame(encodeSubscribe(1, [{ topic, qos: 0 }]));
    expect(out.close).toEqual({ code: CLOSE_NOT_AUTHORIZED, reason });
    expect(out.send).toEqual([]);
  });

  it("closes when one filter of several is not allowed, granting none", async () => {
    const { frame } = make();
    await frame(CONNECT);
    const out = await frame(encodeSubscribe(1, [{ topic: "fl/dev-1/r", qos: 0 }, { topic: "fl/dev-2/r", qos: 0 }]));
    expect(out.close?.code).toBe(CLOSE_NOT_AUTHORIZED);
    expect(out.send).toEqual([]);
    // ...and the first filter did not quietly take effect.
    const again = make();
    await again.frame(CONNECT);
    await again.frame(encodeSubscribe(1, [{ topic: "fl/dev-1/r", qos: 0 }, { topic: "fl/dev-2/r", qos: 0 }]));
    expect(again.session.connected).toBe(false);
  });
});

describe("MQTT session: framing and lifecycle", () => {
  it("handles up to MAX_PACKETS_PER_FRAME packets from one frame", async () => {
    expect(MAX_PACKETS_PER_FRAME).toBe(16);
    const { frame, published } = make();
    const publishes = Array.from({ length: MAX_PACKETS_PER_FRAME - 1 }, (_, i) => pub(`p${i}`, i + 1));
    const out = await frame(CONNECT, ...publishes);
    expect(out.close).toBeNull();
    expect(published).toHaveLength(MAX_PACKETS_PER_FRAME - 1);
    expect(decode(out).filter((p) => p.type === "puback")).toHaveLength(MAX_PACKETS_PER_FRAME - 1);
  });

  it("closes on a frame carrying more packets than that, after handling the ones up to the limit", async () => {
    const { frame, published } = make();
    await frame(CONNECT);
    const publishes = Array.from({ length: MAX_PACKETS_PER_FRAME + 5 }, (_, i) => pub(`p${i}`, i + 1));
    const out = await frame(...publishes);
    expect(out.close).toEqual({ code: CLOSE_TOO_LARGE, reason: "more than 16 MQTT packets in one WebSocket frame" });
    // Not one per packet in the frame: the work a frame can cause is bounded.
    expect(published).toHaveLength(MAX_PACKETS_PER_FRAME);
    expect(decode(out).filter((p) => p.type === "puback")).toHaveLength(MAX_PACKETS_PER_FRAME);
  });

  it("a megabyte of PINGREQs in one frame gets sixteen answers and a close, not half a million", async () => {
    const { session } = make();
    await session.handleFrame(CONNECT, true);
    const flood = new Uint8Array(1024 * 1024);
    for (let i = 0; i < flood.length; i += 2) flood[i] = 0xc0;
    const out = await session.handleFrame(flood, true);
    expect(out.send).toHaveLength(MAX_PACKETS_PER_FRAME);
    expect(out.close?.code).toBe(CLOSE_TOO_LARGE);
  });

  it("the limit is per frame: the same packets one frame each are all handled", async () => {
    const { frame, published } = make();
    await frame(CONNECT);
    for (let i = 0; i < MAX_PACKETS_PER_FRAME * 2; i++) expect((await frame(pub(`p${i}`, i + 1))).close).toBeNull();
    expect(published).toHaveLength(MAX_PACKETS_PER_FRAME * 2);
  });

  it("handles CONNECT, SUBSCRIBE and two PUBLISHes arriving in one frame", async () => {
    const { frame, published } = make();
    const out = await frame(CONNECT, SUBSCRIBE, pub("a", 1), pub("b", 2));
    expect(decode(out).map((p) => p.type)).toEqual(["connack", "suback", "publish", "puback", "publish", "puback"]);
    expect(published).toEqual(["a", "b"]);
  });

  it("handles one PUBLISH split across three frames, applying it once, when complete", async () => {
    const { frame, session, published } = make();
    await frame(CONNECT);
    const raw = pub("split-me", 8);
    expect((await session.handleFrame(raw.subarray(0, 1), true)).send).toEqual([]);
    expect((await session.handleFrame(raw.subarray(1, 9), true)).send).toEqual([]);
    expect(published).toEqual([]);
    const out = await session.handleFrame(raw.subarray(9), true);
    expect(published).toEqual(["split-me"]);
    expect(decode(out)).toEqual([{ type: "puback", packetId: 8 }]);
  });

  it("handles a frame that ends one packet and begins the next", async () => {
    const { frame, session, published } = make();
    await frame(CONNECT);
    const a = pub("a", 1);
    const b = pub("b", 2);
    const out1 = await session.handleFrame(join(a, b.subarray(0, 4)), true);
    expect(decode(out1)).toEqual([{ type: "puback", packetId: 1 }]);
    const out2 = await session.handleFrame(b.subarray(4), true);
    expect(decode(out2)).toEqual([{ type: "puback", packetId: 2 }]);
    expect(published).toEqual(["a", "b"]);
  });

  it("answers PINGREQ with PINGRESP", async () => {
    const { frame } = make();
    await frame(CONNECT);
    expect(decode(await frame(encodePingreq()))).toEqual([{ type: "pingresp" }]);
  });

  it("closes normally on DISCONNECT, and ignores whatever follows", async () => {
    const { frame, published, session } = make();
    await frame(CONNECT);
    const out = await frame(encodeDisconnect(), pub("after", 1));
    expect(out.close).toEqual({ code: 1000, reason: "client disconnect" });
    expect(published).toEqual([]);
    expect(await frame(pub("later", 2))).toEqual({ send: [], close: null });
    expect(published).toEqual([]);
    expect(session.connected).toBe(false);
  });

  it.each([
    ["PUBACK", encodePuback(1)],
    ["CONNACK", encodeConnack(false, 0)],
  ])("closes on a %s from the client", async (_name, packet) => {
    const { frame } = make();
    await frame(CONNECT);
    expect((await frame(packet)).close?.code).toBe(CLOSE_PROTOCOL);
  });

  it("acknowledges what was applied before a malformed packet in the same frame, then closes", async () => {
    const { frame, published } = make();
    await frame(CONNECT);
    const out = await frame(pub("good", 4), Uint8Array.from([0xf0, 0x00]));
    expect(published).toEqual(["good"]);
    expect(decode(out)).toEqual([{ type: "puback", packetId: 4 }]);
    expect(out.close?.code).toBe(CLOSE_PROTOCOL);
  });

  it("when applying a publish fails, the frame yields nothing: no PUBACK for an earlier publish in it", async () => {
    let calls = 0;
    const { frame } = make(async () => {
      calls += 1;
      if (calls === 2) throw new Error("storage unavailable");
      return { reply: text("ok") };
    });
    await frame(CONNECT, SUBSCRIBE);
    await expect(frame(pub("a", 1), pub("b", 2))).rejects.toThrow("storage unavailable");
    expect(calls).toBe(2);
  });

  it("does nothing once ended from outside", async () => {
    const { frame, session, published } = make();
    await frame(CONNECT);
    session.end();
    expect(await frame(pub("a", 1))).toEqual({ send: [], close: null });
    expect(published).toEqual([]);
  });
});
