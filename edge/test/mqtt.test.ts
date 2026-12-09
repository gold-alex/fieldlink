import { describe, expect, it } from "vitest";
import {
  CLOSE_PROTOCOL,
  CLOSE_TOO_LARGE,
  CLOSE_UNSUPPORTED,
  CONNACK_BAD_PROTOCOL,
  MAX_REMAINING_LENGTH,
  MqttDecoder,
  MqttError,
  type MqttPacket,
  encodeConnack,
  encodeConnect,
  encodeDisconnect,
  encodePingreq,
  encodePingresp,
  encodePuback,
  encodePublish,
  encodeRemainingLength,
  encodeSuback,
  encodeSubscribe,
  replyTopic,
  telemetryTopic,
} from "../shared/src/mqtt";

const bytes = (...parts: (number | number[] | Uint8Array | string)[]): Uint8Array => {
  const out: number[] = [];
  for (const p of parts) {
    if (typeof p === "number") out.push(p);
    else if (typeof p === "string") out.push(...new TextEncoder().encode(p));
    else out.push(...p);
  }
  return Uint8Array.from(out);
};
/** A length-prefixed MQTT string. */
const s = (text: string) => {
  const raw = new TextEncoder().encode(text);
  return bytes(raw.length >> 8, raw.length & 0xff, raw);
};
/** A packet from a first byte and a body, with a correct remaining length. */
const pkt = (first: number, ...body: (number | number[] | Uint8Array | string)[]) => {
  const b = bytes(...body);
  return bytes(first, encodeRemainingLength(b.length), b);
};

function decodeAll(data: Uint8Array, max = MAX_REMAINING_LENGTH): MqttPacket[] {
  const d = new MqttDecoder(max);
  d.push(data);
  const out: MqttPacket[] = [];
  for (let p = d.next(); p !== null; p = d.next()) out.push(p);
  expect(d.buffered).toBe(0);
  return out;
}

function failure(data: Uint8Array, max = MAX_REMAINING_LENGTH): MqttError {
  const d = new MqttDecoder(max);
  d.push(data);
  try {
    for (let p = d.next(); p !== null; p = d.next()) {
      // keep decoding until the bad packet is reached
    }
  } catch (err) {
    if (err instanceof MqttError) return err;
    throw err;
  }
  throw new Error("decoded without error");
}

const payload = new TextEncoder().encode('{"v":1}');

describe("MQTT codec: round trips", () => {
  it("CONNECT", () => {
    expect(decodeAll(encodeConnect({ clientId: "dev-1", keepAlive: 60 }))).toEqual([
      { type: "connect", clientId: "dev-1", keepAlive: 60, cleanSession: true, will: false, username: false, password: false },
    ]);
    expect(decodeAll(encodeConnect({ clientId: "", cleanSession: false }))).toEqual([
      { type: "connect", clientId: "", keepAlive: 0, cleanSession: false, will: false, username: false, password: false },
    ]);
  });

  it("CONNECT with a will, a username and a password is parsed to its end", () => {
    const raw = pkt(0x10, s("MQTT"), 4, 0x02 | 0x04 | 0x08 | 0x20 | 0x40 | 0x80, 0, 30, s("c"), s("will/topic"), s("gone"), s("user"), s("pw"));
    expect(decodeAll(raw)).toEqual([
      { type: "connect", clientId: "c", keepAlive: 30, cleanSession: true, will: true, username: true, password: true },
    ]);
  });

  it("CONNACK", () => {
    expect(decodeAll(encodeConnack(false, 0))).toEqual([{ type: "connack", sessionPresent: false, returnCode: 0 }]);
    expect(decodeAll(encodeConnack(true, 5))).toEqual([{ type: "connack", sessionPresent: true, returnCode: 5 }]);
  });

  it("PUBLISH QoS 0 and QoS 1, with and without DUP", () => {
    expect(decodeAll(encodePublish({ topic: "fl/d/t", payload }))).toEqual([
      { type: "publish", topic: "fl/d/t", payload, qos: 0, dup: false, retain: false },
    ]);
    expect(decodeAll(encodePublish({ topic: "fl/d/t", payload, qos: 1, packetId: 0xbeef, dup: true }))).toEqual([
      { type: "publish", topic: "fl/d/t", payload, qos: 1, dup: true, retain: false, packetId: 0xbeef },
    ]);
    expect(decodeAll(encodePublish({ topic: "fl/d/t", payload: new Uint8Array(0), qos: 1, packetId: 1, retain: true }))).toEqual([
      { type: "publish", topic: "fl/d/t", payload: new Uint8Array(0), qos: 1, dup: false, retain: true, packetId: 1 },
    ]);
  });

  it("a payload is carried byte for byte, whatever it contains", () => {
    const binary = Uint8Array.from({ length: 256 }, (_, i) => i);
    const [p] = decodeAll(encodePublish({ topic: "t", payload: binary, qos: 1, packetId: 7 }));
    expect(p).toMatchObject({ type: "publish", payload: binary });
  });

  it("PUBACK, SUBSCRIBE, SUBACK, PINGREQ, PINGRESP, DISCONNECT", () => {
    expect(decodeAll(encodePuback(65535))).toEqual([{ type: "puback", packetId: 65535 }]);
    expect(decodeAll(encodeSubscribe(3, [{ topic: "a/b", qos: 0 }, { topic: "c", qos: 2 }]))).toEqual([
      { type: "subscribe", packetId: 3, filters: [{ topic: "a/b", qos: 0 }, { topic: "c", qos: 2 }] },
    ]);
    expect(decodeAll(encodeSuback(3, [0, 0x80]))).toEqual([{ type: "suback", packetId: 3, returnCodes: [0, 0x80] }]);
    expect(decodeAll(encodePingreq())).toEqual([{ type: "pingreq" }]);
    expect(decodeAll(encodePingresp())).toEqual([{ type: "pingresp" }]);
    expect(decodeAll(encodeDisconnect())).toEqual([{ type: "disconnect" }]);
  });

  it("multi-byte UTF-8 in a topic survives", () => {
    const [p] = decodeAll(encodePublish({ topic: "fl/températüre/t", payload }));
    expect(p).toMatchObject({ topic: "fl/températüre/t" });
  });

  it("keeps a leading U+FEFF in a string: it is part of the name, not a byte-order mark to drop", () => {
    // TextDecoder strips it unless told not to, and "\uFEFFfl/dev-1/t" would then
    // compare equal to the device's own topic.
    const bom = "\uFEFF";
    const [p] = decodeAll(encodePublish({ topic: bom + "fl/dev-1/t", payload }));
    expect(p).toMatchObject({ type: "publish", topic: bom + "fl/dev-1/t" });
    const [c] = decodeAll(encodeConnect({ clientId: bom + "dev-1" }));
    expect(c).toMatchObject({ type: "connect", clientId: bom + "dev-1" });
    const [sub] = decodeAll(encodeSubscribe(1, [{ topic: bom + "fl/dev-1/r", qos: 0 }]));
    expect(sub).toMatchObject({ filters: [{ topic: bom + "fl/dev-1/r", qos: 0 }] });
  });

  it("decodes a PUBLISH topic with a wildcard as it is; refusing the topic is the session's job", () => {
    for (const topic of ["fl/#", "fl/+/t"]) {
      expect(decodeAll(pkt(0x30, s(topic)))).toMatchObject([{ type: "publish", topic }]);
    }
  });

  it("topics are derived from the device id in one place", () => {
    expect(telemetryTopic("dev-1")).toBe("fl/dev-1/t");
    expect(replyTopic("dev-1")).toBe("fl/dev-1/r");
  });
});

describe("MQTT codec: remaining length", () => {
  it.each([
    [0, [0x00]],
    [127, [0x7f]],
    [128, [0x80, 0x01]],
    [16_383, [0xff, 0x7f]],
    [16_384, [0x80, 0x80, 0x01]],
    [2_097_151, [0xff, 0xff, 0x7f]],
    [2_097_152, [0x80, 0x80, 0x80, 0x01]],
    [268_435_455, [0xff, 0xff, 0xff, 0x7f]],
  ])("%d encodes as the spec's bytes", (n, expected) => {
    expect([...encodeRemainingLength(n)]).toEqual(expected);
  });

  it.each([0, 1, 126, 127, 128, 129, 16_383, 16_384, 70_000])("a PUBLISH with a %d-byte payload round-trips", (n) => {
    const big = Uint8Array.from({ length: n }, (_, i) => i % 251);
    const [p] = decodeAll(encodePublish({ topic: "t", payload: big, qos: 1, packetId: 2 }));
    expect(p).toMatchObject({ type: "publish", packetId: 2 });
    expect((p as { payload: Uint8Array }).payload).toEqual(big);
  });

  it("refuses to encode a length that does not fit", () => {
    expect(() => encodeRemainingLength(MAX_REMAINING_LENGTH + 1)).toThrow(RangeError);
    expect(() => encodeRemainingLength(-1)).toThrow(RangeError);
  });
});

describe("MQTT codec: framing", () => {
  const three = bytes(
    encodeConnect({ clientId: "d" }),
    encodePublish({ topic: "fl/d/t", payload, qos: 1, packetId: 9 }),
    encodePingreq(),
  );

  it("decodes several packets from one chunk", () => {
    expect(decodeAll(three).map((p) => p.type)).toEqual(["connect", "publish", "pingreq"]);
  });

  it("decodes one packet fed a byte at a time, and yields it only when its last byte arrives", () => {
    const raw = encodePublish({ topic: "fl/d/t", payload, qos: 1, packetId: 9 });
    const d = new MqttDecoder(1024);
    for (let i = 0; i < raw.length - 1; i++) {
      d.push(raw.subarray(i, i + 1));
      expect(d.next()).toBeNull();
    }
    d.push(raw.subarray(raw.length - 1));
    expect(d.next()).toEqual({ type: "publish", topic: "fl/d/t", payload, qos: 1, dup: false, retain: false, packetId: 9 });
    expect(d.next()).toBeNull();
    expect(d.buffered).toBe(0);
  });

  it("decodes the same stream whatever the chunk boundaries are", () => {
    const whole = decodeAll(three);
    for (let cut = 1; cut < three.length; cut++) {
      const d = new MqttDecoder(1024);
      const got: MqttPacket[] = [];
      for (const chunk of [three.subarray(0, cut), three.subarray(cut)]) {
        d.push(chunk);
        for (let p = d.next(); p !== null; p = d.next()) got.push(p);
      }
      expect(got, `cut at ${cut}`).toEqual(whole);
    }
  });

  it("does not alias the caller's buffer", () => {
    const raw = encodePublish({ topic: "t", payload: Uint8Array.of(1, 2, 3) });
    const d = new MqttDecoder(1024);
    d.push(raw);
    raw.fill(0xff); // the transport reuses its buffer
    expect(d.next()).toMatchObject({ topic: "t", payload: Uint8Array.of(1, 2, 3) });
  });

  it("refuses an oversized packet from its header alone, before the body arrives", () => {
    const d = new MqttDecoder(100);
    d.push(bytes(0x30, encodeRemainingLength(101))); // header only
    let err: unknown;
    try {
      d.next();
    } catch (e) {
      err = e;
    }
    expect(err).toBeInstanceOf(MqttError);
    expect((err as MqttError).closeCode).toBe(CLOSE_TOO_LARGE);
  });

  it("accepts a packet exactly at the limit", () => {
    const fits = encodePublish({ topic: "t", payload: new Uint8Array(97) }); // 2 + 1 + 97 = 100
    expect(decodeAll(fits, 100)).toHaveLength(1);
    expect(failure(encodePublish({ topic: "t", payload: new Uint8Array(98) }), 100).closeCode).toBe(CLOSE_TOO_LARGE);
  });
});

describe("MQTT codec: malformed input is refused with a protocol error", () => {
  const cases: [string, Uint8Array][] = [
    ["reserved packet type 0", bytes(0x00, 0x00)],
    ["reserved packet type 15", bytes(0xf0, 0x00)],
    ["CONNECT with fixed-header flags", pkt(0x11, s("MQTT"), 4, 2, 0, 0, s("c"))],
    ["SUBSCRIBE without its 0010 flags", pkt(0x80, 0, 1, s("a"), 0)],
    ["PUBACK with flags", pkt(0x41, 0, 1)],
    ["PINGREQ with flags", bytes(0xc1, 0x00)],
    ["a five-byte remaining length", bytes(0x30, 0x80, 0x80, 0x80, 0x80, 0x01)],
    ["a remaining length that is not minimal", bytes(0xc0, 0x80, 0x00)],
    ["PUBLISH QoS 3", pkt(0x36, s("t"), 0, 1)],
    ["PUBLISH DUP with QoS 0", pkt(0x38, s("t"))],
    ["PUBLISH with an empty topic", pkt(0x30, s(""))],
    ["PUBLISH QoS 1 with packet id 0", pkt(0x32, s("t"), 0, 0)],
    ["PUBLISH QoS 1 with no packet id", pkt(0x32, s("t"))],
    ["PUBLISH whose topic length runs past the packet", pkt(0x30, 0, 9, "abc")],
    ["PUBLISH with a one-byte body", pkt(0x30, 0)],
    ["PUBLISH whose topic is not UTF-8", pkt(0x30, 0, 2, 0xff, 0xfe)],
    ["PUBLISH whose topic contains U+0000", pkt(0x30, 0, 3, "a", 0, "b")],
    ["CONNECT with the reserved flag set", pkt(0x10, s("MQTT"), 4, 0x03, 0, 0, s("c"))],
    ["CONNECT with will QoS but no will", pkt(0x10, s("MQTT"), 4, 0x0a, 0, 0, s("c"))],
    ["CONNECT with will retain but no will", pkt(0x10, s("MQTT"), 4, 0x22, 0, 0, s("c"))],
    ["CONNECT with will QoS 3", pkt(0x10, s("MQTT"), 4, 0x1e, 0, 0, s("c"), s("w"), s("m"))],
    ["CONNECT with a password and no username", pkt(0x10, s("MQTT"), 4, 0x42, 0, 0, s("c"), s("pw"))],
    ["CONNECT with trailing bytes", pkt(0x10, s("MQTT"), 4, 0x02, 0, 0, s("c"), 0)],
    ["CONNECT that ends before its client id", pkt(0x10, s("MQTT"), 4, 0x02, 0, 0)],
    ["CONNECT that promises a will and has none", pkt(0x10, s("MQTT"), 4, 0x06, 0, 0, s("c"))],
    ["an empty CONNECT", bytes(0x10, 0x00)],
    ["CONNACK with reserved bits", pkt(0x20, 2, 0)],
    ["CONNACK with return code 6", pkt(0x20, 0, 6)],
    ["CONNACK of the wrong length", pkt(0x20, 0)],
    ["PUBACK of the wrong length", pkt(0x40, 0, 1, 0)],
    ["PUBACK with packet id 0", pkt(0x40, 0, 0)],
    ["SUBSCRIBE with no topic filter", pkt(0x82, 0, 1)],
    ["SUBSCRIBE with packet id 0", pkt(0x82, 0, 0, s("a"), 0)],
    ["SUBSCRIBE with an empty filter", pkt(0x82, 0, 1, s(""), 0)],
    ["SUBSCRIBE asking for QoS 3", pkt(0x82, 0, 1, s("a"), 3)],
    ["SUBSCRIBE with reserved QoS bits", pkt(0x82, 0, 1, s("a"), 0x80)],
    ["SUBSCRIBE with a filter and no QoS byte", pkt(0x82, 0, 1, s("a"))],
    ["SUBACK with no return code", pkt(0x90, 0, 1)],
    ["SUBACK with return code 3", pkt(0x90, 0, 1, 3)],
    ["PINGREQ with a body", pkt(0xc0, 0)],
    ["PINGRESP with a body", pkt(0xd0, 0)],
    ["DISCONNECT with a body", pkt(0xe0, 0)],
  ];
  it.each(cases)("%s", (_name, raw) => {
    const err = failure(raw);
    expect(err.closeCode).toBe(CLOSE_PROTOCOL);
    expect(err.message).toMatch(/^malformed packet: /);
  });

  it("refuses garbage on its first byte, without waiting for more", () => {
    const d = new MqttDecoder(1024);
    d.push(bytes(0xf0));
    expect(() => d.next()).toThrow(MqttError);
  });
});

describe("MQTT codec: valid MQTT this endpoint does not implement", () => {
  it.each([
    ["PUBLISH QoS 2", pkt(0x34, s("t"), 0, 1)],
    ["PUBREC", pkt(0x50, 0, 1)],
    ["PUBREL", pkt(0x62, 0, 1)],
    ["PUBCOMP", pkt(0x70, 0, 1)],
    ["UNSUBSCRIBE", pkt(0xa2, 0, 1, s("a"))],
    ["UNSUBACK", pkt(0xb0, 0, 1)],
  ])("%s is refused as unsupported, not as malformed", (_name, raw) => {
    const err = failure(raw);
    expect(err.closeCode).toBe(CLOSE_UNSUPPORTED);
    expect(err.connackCode).toBeUndefined();
  });

  it.each([
    ["MQTT 5", pkt(0x10, s("MQTT"), 5, 0x02, 0, 0, 0, s("c"))],
    ["MQTT 3.1 (MQIsdp, level 3)", pkt(0x10, s("MQIsdp"), 3, 0x02, 0, 0, s("c"))],
    ["another protocol name at level 4", pkt(0x10, s("MQTX"), 4, 0x02, 0, 0, s("c"))],
  ])("CONNECT for %s asks for CONNACK 0x01", (_name, raw) => {
    const err = failure(raw);
    expect(err.closeCode).toBe(CLOSE_UNSUPPORTED);
    expect(err.connackCode).toBe(CONNACK_BAD_PROTOCOL);
  });
});

describe("MQTT codec: encoder guards", () => {
  it("refuses packet identifiers outside 1..65535", () => {
    expect(() => encodePuback(0)).toThrow(RangeError);
    expect(() => encodePuback(65536)).toThrow(RangeError);
    expect(() => encodePublish({ topic: "t", payload, qos: 1 })).toThrow(RangeError);
    expect(() => encodeSubscribe(0, [{ topic: "a", qos: 0 }])).toThrow(RangeError);
  });
});
