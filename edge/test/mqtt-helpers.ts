import { FakeWsHandoff, type SocketFeed } from "../local/fakes";
import { connectAuthHeader } from "../shared/src/auth";
import {
  MAX_REMAINING_LENGTH,
  MqttDecoder,
  type MqttPacket,
  encodeConnect,
  encodePublish,
  encodeSubscribe,
  replyTopic,
  telemetryTopic,
} from "../shared/src/mqtt";
import { connectLine, handleMqttUpgrade } from "../shared/src/mqtt-upgrade";
import { type Reading } from "../shared/src/protocol";
import { type makeStack } from "./helpers";

type Stack = ReturnType<typeof makeStack>;

export interface UpgradeOptions {
  /** Unix seconds in the connect line; default: the stack clock's now. */
  ts?: number;
  /** The whole X-FieldLink-Connect value, or null to omit the header. */
  line?: string | null;
  /** The Authorization value, or null to omit it. Default: a correct signature over the line. */
  authorization?: string | null;
  upgrade?: boolean;
  method?: string;
  kid?: string;
  headers?: Record<string, string>;
}

/** The WebSocket handshake request a device sends, as the function receives it. */
export function upgradeRequest(stack: Stack, deviceId: string, secret: string, opts: UpgradeOptions = {}): Request {
  const line = opts.line === undefined ? connectLine(opts.ts ?? Math.floor(stack.clock.now() / 1000)) : opts.line;
  const authorization =
    opts.authorization === undefined ? connectAuthHeader(secret, deviceId, opts.kid ?? "k1", line ?? "") : opts.authorization;
  return new Request("https://ingest.test/v1/mqtt", {
    method: opts.method ?? "GET",
    headers: {
      ...(opts.upgrade === false ? {} : { upgrade: "websocket", connection: "Upgrade" }),
      "sec-websocket-key": "dGhlIHNhbXBsZSBub25jZQ==",
      "sec-websocket-version": "13",
      "sec-websocket-protocol": "mqtt",
      ...(line !== null ? { "x-fieldlink-connect": line } : {}),
      ...(authorization ? { authorization } : {}),
      ...opts.headers,
    },
  });
}

/** Run the front door. Resolves to a Response (refused) or the handoff (accepted). */
export function upgrade(stack: Stack, deviceId: string, secret: string, opts: UpgradeOptions = {}) {
  return handleMqttUpgrade(upgradeRequest(stack, deviceId, secret, opts), stack.mqttDeps) as Promise<
    Response | FakeWsHandoff
  >;
}

/** A device's end of an accepted connection, with everything the server sent recorded. */
export class TestClient {
  /** Every frame the server sent, as sent. */
  frames: Uint8Array[] = [];
  closed: { code: number; reason: string } | null = null;
  /** Called at the moment the server sends a frame, for tests about ordering. */
  onFrame: (() => void) | null = null;
  private decoder = new MqttDecoder(MAX_REMAINING_LENGTH);
  private nextId = 1;
  feed!: SocketFeed;

  constructor(readonly deviceId: string) {}

  /** Send frames (each one WebSocket frame) and wait until the server has handled them. */
  async send(...frames: Uint8Array[]): Promise<MqttPacket[]> {
    for (const frame of frames) this.feed.message(frame, true);
    await this.feed.idle();
    return this.take();
  }

  /** Packets received since the last call. */
  take(): MqttPacket[] {
    const out: MqttPacket[] = [];
    for (const frame of this.frames.splice(0)) this.decoder.push(frame);
    for (let p = this.decoder.next(); p !== null; p = this.decoder.next()) out.push(p);
    return out;
  }

  envelope(readings: Reading[], extra: Record<string, unknown> = {}, sentTs?: number): Uint8Array {
    return new TextEncoder().encode(
      JSON.stringify({ v: 1, device_id: this.deviceId, ...(sentTs !== undefined ? { sent_ts: sentTs } : {}), readings, ...extra }),
    );
  }

  publishPacket(payload: Uint8Array, opts: { qos?: 0 | 1; topic?: string; packetId?: number; dup?: boolean; retain?: boolean } = {}) {
    const qos = opts.qos ?? 1;
    const packetId = qos === 1 ? (opts.packetId ?? this.nextId++) : undefined;
    return {
      packetId,
      bytes: encodePublish({
        topic: opts.topic ?? telemetryTopic(this.deviceId),
        payload,
        qos,
        ...(packetId !== undefined ? { packetId } : {}),
        ...(opts.dup ? { dup: true } : {}),
        ...(opts.retain ? { retain: true } : {}),
      }),
    };
  }

  /**
   * Publish one envelope at QoS 1 and return what came back: the reply JSON
   * (null if none was published) and whether this packet was acknowledged.
   */
  async publish(payload: Uint8Array): Promise<{ reply: Record<string, unknown> | null; acked: boolean; packets: MqttPacket[] }> {
    const { packetId, bytes } = this.publishPacket(payload);
    const packets = await this.send(bytes);
    const replies = packets.filter((p) => p.type === "publish");
    const reply = replies[0]?.type === "publish" ? (JSON.parse(new TextDecoder().decode(replies[0].payload)) as Record<string, unknown>) : null;
    return { reply, acked: packets.some((p) => p.type === "puback" && p.packetId === packetId), packets };
  }

  /** Close from the device's side. */
  async close(code = 1000): Promise<void> {
    this.feed.closed(code, "");
    await this.feed.idle();
  }
}

/** Handshake, and by default CONNECT and SUBSCRIBE to the reply topic as well. */
export async function openMqtt(
  stack: Stack,
  deviceId: string,
  secret: string,
  opts: UpgradeOptions & { connect?: boolean; subscribe?: boolean } = {},
): Promise<TestClient> {
  const handoff = await upgrade(stack, deviceId, secret, opts);
  if (!(handoff instanceof FakeWsHandoff)) {
    throw new Error(`upgrade refused: ${handoff.status} ${await handoff.text()}`);
  }
  const client = new TestClient(deviceId);
  client.feed = handoff.accept(
    {
      send: (data) => {
        client.frames.push(typeof data === "string" ? new TextEncoder().encode(data) : data);
        client.onFrame?.();
      },
      close: (code, reason) => {
        client.closed ??= { code, reason };
      },
    },
    "mqtt",
  );
  await client.feed.idle();
  if (opts.connect !== false) {
    const frames = [encodeConnect({ clientId: deviceId, keepAlive: 60 })];
    if (opts.subscribe !== false) frames.push(encodeSubscribe(1, [{ topic: replyTopic(deviceId), qos: 0 }]));
    const got = await client.send(...frames);
    const expected = opts.subscribe !== false ? ["connack", "suback"] : ["connack"];
    if (got.map((p) => p.type).join() !== expected.join()) {
      throw new Error(`MQTT session did not open: ${JSON.stringify(got)} ${JSON.stringify(client.closed)}`);
    }
  }
  return client;
}
