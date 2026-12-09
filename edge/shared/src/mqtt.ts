/**
 * MQTT 3.1.1, the part a telemetry endpoint needs, and nothing else.
 *
 * Pure: bytes in, packets out, no platform imports. The Device actor feeds
 * WebSocket frames through `MqttDecoder` (see mqtt-session.ts); the tests use
 * the encoders for the client's half of the conversation.
 *
 *   understood   CONNECT CONNACK PUBLISH(QoS 0/1) PUBACK SUBSCRIBE SUBACK
 *                PINGREQ PINGRESP DISCONNECT
 *   refused      everything else, by name, with a close code:
 *                QoS 2, PUBREC/PUBREL/PUBCOMP, UNSUBSCRIBE, another protocol
 *                level                                    -> CLOSE_UNSUPPORTED
 *                anything that is not a well-formed packet -> CLOSE_PROTOCOL
 *                a packet larger than the limit            -> CLOSE_TOO_LARGE
 *
 * The decoder is strict in the same spirit as the JSON envelope ("unknown
 * fields are rejected, not ignored"): reserved bits must be zero, lengths must
 * add up exactly, strings must be valid UTF-8. A client that is slightly wrong
 * is told so on the first packet instead of being half-understood for a week.
 *
 * MQTT packets are a byte stream; WebSocket frames are only its transport.
 * One frame may carry several packets and one packet may be split across
 * frames, so the decoder buffers and never assumes a frame is a packet.
 */

/** Application close codes (RFC 6455 private-use range). The platform never sends these. */
export const CLOSE_PROTOCOL = 4000;
export const CLOSE_UNSUPPORTED = 4001;
export const CLOSE_TOO_LARGE = 4002;
export const CLOSE_NOT_AUTHORIZED = 4003;
export const CLOSE_TAKEN_OVER = 4004;
export const CLOSE_REVOKED = 4005;

/** CONNACK return codes (MQTT 3.1.1 table 3.1). */
export const CONNACK_ACCEPTED = 0;
export const CONNACK_BAD_PROTOCOL = 1;
export const CONNACK_ID_REJECTED = 2;

export const SUBACK_FAILURE = 0x80;

const TYPE = {
  CONNECT: 1,
  CONNACK: 2,
  PUBLISH: 3,
  PUBACK: 4,
  PUBREC: 5,
  PUBREL: 6,
  PUBCOMP: 7,
  SUBSCRIBE: 8,
  SUBACK: 9,
  UNSUBSCRIBE: 10,
  UNSUBACK: 11,
  PINGREQ: 12,
  PINGRESP: 13,
  DISCONNECT: 14,
} as const;

const TYPE_NAMES: Record<number, string> = {
  1: "CONNECT",
  2: "CONNACK",
  3: "PUBLISH",
  4: "PUBACK",
  5: "PUBREC",
  6: "PUBREL",
  7: "PUBCOMP",
  8: "SUBSCRIBE",
  9: "SUBACK",
  10: "UNSUBSCRIBE",
  11: "UNSUBACK",
  12: "PINGREQ",
  13: "PINGRESP",
  14: "DISCONNECT",
};

/** The largest value the four-byte remaining-length field can hold. */
export const MAX_REMAINING_LENGTH = 268_435_455;

export class MqttError extends Error {
  constructor(
    /** The WebSocket close code this error maps to. */
    readonly closeCode: number,
    message: string,
    /** Set when MQTT asks for a CONNACK refusal before the connection is dropped. */
    readonly connackCode?: number,
  ) {
    super(message);
    this.name = "MqttError";
  }
}

const malformed = (what: string) => new MqttError(CLOSE_PROTOCOL, `malformed packet: ${what}`);
const unsupported = (what: string, connackCode?: number) =>
  new MqttError(CLOSE_UNSUPPORTED, `not supported: ${what}`, connackCode);

export interface ConnectPacket {
  type: "connect";
  clientId: string;
  keepAlive: number;
  cleanSession: boolean;
  /** A will was supplied. Its topic and message are checked for shape and dropped. */
  will: boolean;
  username: boolean;
  password: boolean;
}
export interface ConnackPacket {
  type: "connack";
  sessionPresent: boolean;
  returnCode: number;
}
export interface PublishPacket {
  type: "publish";
  topic: string;
  payload: Uint8Array;
  qos: 0 | 1;
  dup: boolean;
  retain: boolean;
  /** Present exactly when qos is 1. */
  packetId?: number;
}
export interface PubackPacket {
  type: "puback";
  packetId: number;
}
export interface SubscribePacket {
  type: "subscribe";
  packetId: number;
  filters: { topic: string; qos: 0 | 1 | 2 }[];
}
export interface SubackPacket {
  type: "suback";
  packetId: number;
  returnCodes: number[];
}
export type MqttPacket =
  | ConnectPacket
  | ConnackPacket
  | PublishPacket
  | PubackPacket
  | SubscribePacket
  | SubackPacket
  | { type: "pingreq" }
  | { type: "pingresp" }
  | { type: "disconnect" };

// ---------------------------------------------------------------------------
// Topics
// ---------------------------------------------------------------------------

/** Where a device publishes its envelopes. The payload is the HTTPS body, byte for byte. */
export const telemetryTopic = (deviceId: string) => `fl/${deviceId}/t`;
/** Where the backend publishes the reply to each envelope (the HTTPS response body). */
export const replyTopic = (deviceId: string) => `fl/${deviceId}/r`;

// ---------------------------------------------------------------------------
// Decoding
// ---------------------------------------------------------------------------

// ignoreBOM: without it the decoder silently drops a leading U+FEFF, and a
// client id or topic that is not the device's own would compare equal to it.
const utf8 = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });

/** A cursor over one packet's variable header and payload. Every read is bounds-checked. */
class Reader {
  private pos = 0;
  constructor(
    private readonly bytes: Uint8Array,
    private readonly what: string,
  ) {}

  get remaining(): number {
    return this.bytes.length - this.pos;
  }

  u8(): number {
    if (this.remaining < 1) throw malformed(`${this.what} is truncated`);
    return this.bytes[this.pos++] as number;
  }

  u16(): number {
    if (this.remaining < 2) throw malformed(`${this.what} is truncated`);
    const v = ((this.bytes[this.pos] as number) << 8) | (this.bytes[this.pos + 1] as number);
    this.pos += 2;
    return v;
  }

  take(n: number): Uint8Array {
    if (this.remaining < n) throw malformed(`${this.what} is truncated`);
    const out = this.bytes.subarray(this.pos, this.pos + n);
    this.pos += n;
    return out;
  }

  /** Length-prefixed binary data. */
  binary(): Uint8Array {
    return this.take(this.u16());
  }

  /** Length-prefixed UTF-8 string (MQTT 1.5.3): well-formed, and no U+0000. */
  string(): string {
    const raw = this.binary();
    let s: string;
    try {
      s = utf8.decode(raw);
    } catch {
      throw malformed(`${this.what} has a string that is not valid UTF-8`);
    }
    if (s.includes("\u0000")) throw malformed(`${this.what} has a string containing U+0000`);
    return s;
  }

  rest(): Uint8Array {
    return this.take(this.remaining);
  }

  end(): void {
    if (this.remaining !== 0) throw malformed(`${this.what} has ${this.remaining} trailing byte(s)`);
  }
}

function decodeConnect(body: Uint8Array): ConnectPacket {
  const r = new Reader(body, "CONNECT");
  const name = r.string();
  const level = r.u8();
  if (name !== "MQTT" || level !== 4) {
    // 3.1.1 only. MQTT asks for CONNACK 0x01 before closing, so say which.
    throw unsupported(`protocol '${name.slice(0, 16)}' level ${level}; this endpoint speaks MQTT 3.1.1`, CONNACK_BAD_PROTOCOL);
  }
  const flags = r.u8();
  if (flags & 0x01) throw malformed("CONNECT reserved flag is set");
  const cleanSession = (flags & 0x02) !== 0;
  const will = (flags & 0x04) !== 0;
  const willQos = (flags >> 3) & 0x03;
  const willRetain = (flags & 0x20) !== 0;
  const password = (flags & 0x40) !== 0;
  const username = (flags & 0x80) !== 0;
  if (willQos === 3) throw malformed("CONNECT will QoS is 3");
  if (!will && (willQos !== 0 || willRetain)) throw malformed("CONNECT sets will QoS or retain without a will");
  if (password && !username) throw malformed("CONNECT has a password without a username");
  const keepAlive = r.u16();
  const clientId = r.string();
  if (will) {
    r.string(); // will topic
    r.binary(); // will message
  }
  if (username) r.string();
  if (password) r.binary();
  r.end();
  return { type: "connect", clientId, keepAlive, cleanSession, will, username, password };
}

function decodePublish(flags: number, body: Uint8Array): PublishPacket {
  const dup = (flags & 0x08) !== 0;
  const qos = (flags >> 1) & 0x03;
  const retain = (flags & 0x01) !== 0;
  if (qos === 3) throw malformed("PUBLISH QoS is 3");
  if (qos === 2) throw unsupported("QoS 2 (publish with QoS 0 or 1)");
  if (qos === 0 && dup) throw malformed("PUBLISH sets DUP with QoS 0");
  const r = new Reader(body, "PUBLISH");
  const topic = r.string();
  if (topic.length === 0) throw malformed("PUBLISH topic is empty");
  // A wildcard in a topic name is refused by the session with every other
  // topic a device may not publish to (one close code for "topic not allowed").
  if (qos === 1) {
    const packetId = r.u16();
    if (packetId === 0) throw malformed("PUBLISH packet identifier is 0");
    return { type: "publish", topic, payload: r.rest(), qos: 1, dup, retain, packetId };
  }
  return { type: "publish", topic, payload: r.rest(), qos: 0, dup, retain };
}

function decodeSubscribe(body: Uint8Array): SubscribePacket {
  const r = new Reader(body, "SUBSCRIBE");
  const packetId = r.u16();
  if (packetId === 0) throw malformed("SUBSCRIBE packet identifier is 0");
  const filters: SubscribePacket["filters"] = [];
  while (r.remaining > 0) {
    const topic = r.string();
    if (topic.length === 0) throw malformed("SUBSCRIBE topic filter is empty");
    const qos = r.u8();
    if (qos > 2) throw malformed("SUBSCRIBE requested QoS is not 0, 1 or 2");
    filters.push({ topic, qos: qos as 0 | 1 | 2 });
  }
  if (filters.length === 0) throw malformed("SUBSCRIBE has no topic filter");
  return { type: "subscribe", packetId, filters };
}

function decodeSuback(body: Uint8Array): SubackPacket {
  const r = new Reader(body, "SUBACK");
  const packetId = r.u16();
  const returnCodes = [...r.rest()];
  if (returnCodes.length === 0) throw malformed("SUBACK has no return code");
  for (const code of returnCodes) {
    if (code > 2 && code !== SUBACK_FAILURE) throw malformed(`SUBACK return code ${code}`);
  }
  return { type: "suback", packetId, returnCodes };
}

function decodeBody(type: number, flags: number, body: Uint8Array): MqttPacket {
  switch (type) {
    case TYPE.CONNECT:
      return decodeConnect(body);
    case TYPE.CONNACK: {
      const r = new Reader(body, "CONNACK");
      const ack = r.u8();
      const returnCode = r.u8();
      r.end();
      if (ack > 1) throw malformed("CONNACK reserved bits are set");
      if (returnCode > 5) throw malformed(`CONNACK return code ${returnCode}`);
      return { type: "connack", sessionPresent: ack === 1, returnCode };
    }
    case TYPE.PUBLISH:
      return decodePublish(flags, body);
    case TYPE.PUBACK: {
      const r = new Reader(body, "PUBACK");
      const packetId = r.u16();
      r.end();
      if (packetId === 0) throw malformed("PUBACK packet identifier is 0");
      return { type: "puback", packetId };
    }
    case TYPE.SUBSCRIBE:
      return decodeSubscribe(body);
    case TYPE.SUBACK:
      return decodeSuback(body);
    case TYPE.PINGREQ:
    case TYPE.PINGRESP:
    case TYPE.DISCONNECT: {
      const name = TYPE_NAMES[type] as string;
      if (body.length !== 0) throw malformed(`${name} has a body`);
      return { type: name.toLowerCase() as "pingreq" | "pingresp" | "disconnect" };
    }
    default:
      // Unreachable: checkFirstByte has already refused every other type.
      throw malformed(`packet type ${type}`);
  }
}

/** Fixed-header flags each type must carry (MQTT 3.1.1 table 2.2). PUBLISH's are its own. */
function checkFirstByte(first: number): void {
  const type = first >> 4;
  const flags = first & 0x0f;
  if (type === 0 || type === 15) throw malformed(`packet type ${type} is reserved`);
  if (
    type === TYPE.PUBREC ||
    type === TYPE.PUBREL ||
    type === TYPE.PUBCOMP ||
    type === TYPE.UNSUBSCRIBE ||
    type === TYPE.UNSUBACK
  ) {
    throw unsupported(`${TYPE_NAMES[type]}`);
  }
  if (type === TYPE.PUBLISH) return;
  const required = type === TYPE.SUBSCRIBE ? 0x02 : 0x00;
  if (flags !== required) throw malformed(`${TYPE_NAMES[type]} has fixed-header flags ${flags}`);
}

export class MqttDecoder {
  private buf: Uint8Array = new Uint8Array(0);

  /**
   * @param maxRemainingLength the largest variable header + payload accepted.
   *   A packet declaring more is refused from its header alone, before its
   *   body is buffered.
   */
  constructor(private readonly maxRemainingLength: number) {}

  /** Bytes held while waiting for the rest of a packet. */
  get buffered(): number {
    return this.buf.length;
  }

  push(chunk: Uint8Array): void {
    if (chunk.length === 0) return;
    if (this.buf.length === 0) {
      // Copy: the caller's buffer may be reused once the frame handler returns.
      this.buf = chunk.slice();
      return;
    }
    const joined = new Uint8Array(this.buf.length + chunk.length);
    joined.set(this.buf, 0);
    joined.set(chunk, this.buf.length);
    this.buf = joined;
  }

  /** The next complete packet, or null when more bytes are needed. Throws MqttError. */
  next(): MqttPacket | null {
    const buf = this.buf;
    if (buf.length === 0) return null;
    const first = buf[0] as number;
    // Garbage is refused on its first byte, not after waiting for a length that never completes.
    checkFirstByte(first);

    let remaining = 0;
    let headerLen = 1;
    for (let i = 0; ; i++) {
      if (i === 4) throw malformed("remaining length runs past four bytes");
      if (headerLen >= buf.length) return null;
      const b = buf[headerLen++] as number;
      remaining += (b & 0x7f) * 128 ** i;
      if ((b & 0x80) === 0) {
        // The shortest encoding is the only valid one (MQTT 2.2.3).
        if (i > 0 && b === 0) throw malformed("remaining length is not minimally encoded");
        break;
      }
    }
    if (remaining > this.maxRemainingLength) {
      throw new MqttError(CLOSE_TOO_LARGE, `packet of ${remaining} bytes exceeds the ${this.maxRemainingLength}-byte limit`);
    }
    if (buf.length < headerLen + remaining) return null;

    const body = buf.slice(headerLen, headerLen + remaining);
    this.buf = buf.subarray(headerLen + remaining);
    return decodeBody(first >> 4, first & 0x0f, body);
  }
}

// ---------------------------------------------------------------------------
// Encoding
// ---------------------------------------------------------------------------

const encoder = new TextEncoder();

function str(s: string): Uint8Array {
  const raw = encoder.encode(s);
  if (raw.length > 0xffff) throw new RangeError("MQTT string longer than 65535 bytes");
  const out = new Uint8Array(2 + raw.length);
  out[0] = raw.length >> 8;
  out[1] = raw.length & 0xff;
  out.set(raw, 2);
  return out;
}

const u16 = (n: number) => Uint8Array.of((n >> 8) & 0xff, n & 0xff);

export function encodeRemainingLength(n: number): Uint8Array {
  if (!Number.isInteger(n) || n < 0 || n > MAX_REMAINING_LENGTH) {
    throw new RangeError(`MQTT remaining length out of range: ${n}`);
  }
  const out: number[] = [];
  do {
    let b = n % 128;
    n = Math.floor(n / 128);
    if (n > 0) b |= 0x80;
    out.push(b);
  } while (n > 0);
  return Uint8Array.from(out);
}

function packet(first: number, ...parts: Uint8Array[]): Uint8Array {
  const bodyLen = parts.reduce((n, p) => n + p.length, 0);
  const len = encodeRemainingLength(bodyLen);
  const out = new Uint8Array(1 + len.length + bodyLen);
  out[0] = first;
  out.set(len, 1);
  let at = 1 + len.length;
  for (const p of parts) {
    out.set(p, at);
    at += p.length;
  }
  return out;
}

function checkPacketId(id: number): void {
  if (!Number.isInteger(id) || id < 1 || id > 0xffff) throw new RangeError(`MQTT packet identifier out of range: ${id}`);
}

export function encodeConnect(p: { clientId: string; keepAlive?: number; cleanSession?: boolean }): Uint8Array {
  const flags = (p.cleanSession ?? true) ? 0x02 : 0x00;
  return packet(TYPE.CONNECT << 4, str("MQTT"), Uint8Array.of(4, flags), u16(p.keepAlive ?? 0), str(p.clientId));
}

export function encodeConnack(sessionPresent: boolean, returnCode: number): Uint8Array {
  return packet(TYPE.CONNACK << 4, Uint8Array.of(sessionPresent ? 1 : 0, returnCode));
}

export function encodePublish(p: {
  topic: string;
  payload: Uint8Array;
  qos?: 0 | 1;
  packetId?: number;
  dup?: boolean;
  retain?: boolean;
}): Uint8Array {
  const qos = p.qos ?? 0;
  const first = (TYPE.PUBLISH << 4) | (p.dup ? 0x08 : 0) | (qos << 1) | (p.retain ? 0x01 : 0);
  if (qos === 0) return packet(first, str(p.topic), p.payload);
  checkPacketId(p.packetId as number);
  return packet(first, str(p.topic), u16(p.packetId as number), p.payload);
}

export function encodePuback(packetId: number): Uint8Array {
  checkPacketId(packetId);
  return packet(TYPE.PUBACK << 4, u16(packetId));
}

export function encodeSubscribe(packetId: number, filters: { topic: string; qos: 0 | 1 | 2 }[]): Uint8Array {
  checkPacketId(packetId);
  const parts: Uint8Array[] = [u16(packetId)];
  for (const f of filters) parts.push(str(f.topic), Uint8Array.of(f.qos));
  return packet((TYPE.SUBSCRIBE << 4) | 0x02, ...parts);
}

export function encodeSuback(packetId: number, returnCodes: number[]): Uint8Array {
  checkPacketId(packetId);
  return packet(TYPE.SUBACK << 4, u16(packetId), Uint8Array.from(returnCodes));
}

export const encodePingreq = () => packet(TYPE.PINGREQ << 4);
export const encodePingresp = () => packet(TYPE.PINGRESP << 4);
export const encodeDisconnect = () => packet(TYPE.DISCONNECT << 4);
