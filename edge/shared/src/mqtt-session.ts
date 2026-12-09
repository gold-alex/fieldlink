/**
 * One MQTT connection's state machine, as a function from frames to frames.
 *
 * This is a telemetry endpoint that speaks MQTT, not a broker. A session
 * belongs to exactly one authenticated device and can do three things:
 *
 *   publish  to  fl/<device_id>/t   an envelope, the same bytes as an HTTPS body
 *   subscribe to fl/<device_id>/r   the reply to each envelope (QoS 0)
 *   ping
 *
 * There is no fan-out, no retained message, no wildcard, no will, no stored
 * session and no QoS 2. Asking for any of them closes the connection with a
 * code and a reason (see the CLOSE_* constants in mqtt.ts) rather than being
 * quietly ignored: a device that believes it has a retained message or a
 * stored subscription should find out on the bench.
 *
 * The session never touches a socket or storage. `handleFrame` returns what
 * to send and whether to close, and the caller (the Device actor) does both
 * only after the whole frame was handled. That ordering is the point:
 *
 *   - Nothing is sent for a frame whose handling threw. A frame may carry
 *     several PUBLISH packets, and an actor turn commits all of its writes or
 *     none, so a PUBACK for the first must not leave before the last has been
 *     applied.
 *   - The reply to a PUBLISH is queued immediately before its PUBACK, so a
 *     client that waits for PUBACK n has already received the reply to n.
 *
 * Keep-alive is the client's tool: PINGREQ is answered, but nothing here
 * times a silent client out once it has connected. An actor only runs when
 * something calls it, and the platform ends every connection after its
 * duration budget anyway. The one deadline, CONNECT_DEADLINE_MS for a socket
 * that has not yet sent CONNECT, is kept by the Device actor with its alarm.
 */
import {
  CLOSE_NOT_AUTHORIZED,
  CLOSE_PROTOCOL,
  CLOSE_TOO_LARGE,
  CLOSE_UNSUPPORTED,
  CONNACK_ACCEPTED,
  CONNACK_ID_REJECTED,
  MqttDecoder,
  MqttError,
  type MqttPacket,
  type PublishPacket,
  type SubscribePacket,
  encodeConnack,
  encodePingresp,
  encodePuback,
  encodePublish,
  encodeSuback,
  replyTopic,
  telemetryTopic,
} from "./mqtt";

/** Room for the fixed part of a PUBLISH around the largest allowed payload. */
const PACKET_OVERHEAD_BYTES = 512;

/**
 * Most MQTT packets handled from one WebSocket frame. A frame is one actor
 * turn under one 30 s budget, and the platform allows a frame of 1 MiB: room
 * for some 70,000 minimal publishes, each a storage round trip, or half a
 * million PINGREQs, each an answer to send. A device sends one packet per
 * frame, or CONNECT and SUBSCRIBE together; sixteen leaves room for a burst.
 * The packets up to the limit are handled normally, then the connection is
 * closed with CLOSE_TOO_LARGE.
 */
export const MAX_PACKETS_PER_FRAME = 16;

/**
 * How long an accepted socket may wait before sending CONNECT. Until then it
 * holds the device's one connection slot and keeps the actor in memory while
 * doing nothing, so it is not allowed to do that for the hour the platform
 * would let it.
 */
export const CONNECT_DEADLINE_MS = 10_000;

export interface CloseRequest {
  code: number;
  reason: string;
}

export interface FrameOutput {
  /** Packets to send, in order. */
  send: Uint8Array[];
  /** Close the connection after sending. */
  close: CloseRequest | null;
}

export type PublishOutcome =
  /** Processed (stored, duplicate, or refused for good): acknowledge it and publish `reply`. */
  | { reply: Uint8Array }
  /** Not processed, and the connection must end. Nothing is acknowledged. */
  | { close: CloseRequest };

export interface MqttSessionOptions {
  /** The device the front door authenticated. Client id and topics must name it. */
  deviceId: string;
  /** Largest PUBLISH payload accepted: the HTTPS body limit. */
  maxPayloadBytes: number;
  /**
   * Apply one envelope. Called once per PUBLISH, in order. A rejection
   * (anything thrown) aborts the frame: nothing queued for it is sent.
   */
  onPublish(payload: Uint8Array, packet: PublishPacket): Promise<PublishOutcome>;
  /** Called once, when CONNECT has been accepted. */
  onConnect?(info: { keepAlive: number }): void;
}

export class MqttSession {
  private readonly decoder: MqttDecoder;
  private state: "new" | "connected" | "closed" = "new";
  private subscribed = false;

  constructor(private readonly opts: MqttSessionOptions) {
    this.decoder = new MqttDecoder(opts.maxPayloadBytes + PACKET_OVERHEAD_BYTES);
  }

  get connected(): boolean {
    return this.state === "connected";
  }

  /** The connection is gone (closed by the peer, the platform, or another session). */
  end(): void {
    this.state = "closed";
  }

  async handleFrame(data: Uint8Array, isBinary: boolean): Promise<FrameOutput> {
    const out: FrameOutput = { send: [], close: null };
    if (this.state === "closed") return out;
    const close = (code: number, reason: string): FrameOutput => {
      this.state = "closed";
      out.close = { code, reason };
      return out;
    };
    if (!isBinary) return close(CLOSE_PROTOCOL, "MQTT travels in binary WebSocket frames");

    this.decoder.push(data);
    for (let handled = 0; ; handled++) {
      let packet: MqttPacket | null;
      try {
        packet = this.decoder.next();
      } catch (err) {
        if (!(err instanceof MqttError)) throw err;
        if (this.state === "new" && err.connackCode !== undefined) {
          out.send.push(encodeConnack(false, err.connackCode));
        }
        return close(err.closeCode, err.message);
      }
      if (packet === null) return out;
      if (handled >= MAX_PACKETS_PER_FRAME) {
        return close(CLOSE_TOO_LARGE, `more than ${MAX_PACKETS_PER_FRAME} MQTT packets in one WebSocket frame`);
      }

      if (this.state === "new" && packet.type !== "connect") {
        return close(CLOSE_PROTOCOL, "the first packet must be CONNECT");
      }
      switch (packet.type) {
        case "connect": {
          if (this.state !== "new") return close(CLOSE_PROTOCOL, "a second CONNECT on one connection");
          if (packet.will) return close(CLOSE_UNSUPPORTED, "not supported: will messages");
          if (packet.username || packet.password) {
            return close(CLOSE_UNSUPPORTED, "not supported: username/password; authenticate on the WebSocket handshake");
          }
          if (!packet.cleanSession) {
            return close(CLOSE_UNSUPPORTED, "not supported: stored sessions; set clean session");
          }
          if (packet.clientId !== this.opts.deviceId) {
            out.send.push(encodeConnack(false, CONNACK_ID_REJECTED));
            return close(CLOSE_NOT_AUTHORIZED, "client id must be the authenticated device id");
          }
          this.state = "connected";
          out.send.push(encodeConnack(false, CONNACK_ACCEPTED));
          this.opts.onConnect?.({ keepAlive: packet.keepAlive });
          break;
        }
        case "publish": {
          const refused = this.refusePublish(packet);
          if (refused) return close(refused.code, refused.reason);
          const outcome = await this.opts.onPublish(packet.payload, packet);
          if ("close" in outcome) return close(outcome.close.code, outcome.close.reason);
          if (this.subscribed) {
            out.send.push(encodePublish({ topic: replyTopic(this.opts.deviceId), payload: outcome.reply }));
          }
          if (packet.qos === 1) out.send.push(encodePuback(packet.packetId as number));
          break;
        }
        case "subscribe": {
          const refused = this.refuseSubscribe(packet);
          if (refused) return close(refused.code, refused.reason);
          this.subscribed = true;
          // Granted QoS 0 whatever was asked: replies are not stored for redelivery.
          out.send.push(encodeSuback(packet.packetId, packet.filters.map(() => 0)));
          break;
        }
        case "pingreq":
          out.send.push(encodePingresp());
          break;
        case "disconnect":
          return close(1000, "client disconnect");
        default:
          // CONNACK, PUBACK, SUBACK, PINGRESP: packets only a server sends, or an
          // acknowledgement of a QoS 1 delivery this endpoint never makes.
          return close(CLOSE_PROTOCOL, `unexpected ${packet.type.toUpperCase()} from a client`);
      }
    }
  }

  private refusePublish(packet: PublishPacket): CloseRequest | null {
    const own = telemetryTopic(this.opts.deviceId);
    if (packet.topic !== own) {
      // A wildcard is not a topic name at all (MQTT-3.3.2-2), but to a device
      // it is one more topic it may not publish to: same close code.
      const wildcard = packet.topic.includes("#") || packet.topic.includes("+");
      const other = /^fl\/[^/]+\/t$/.test(packet.topic) && !wildcard;
      return {
        code: CLOSE_NOT_AUTHORIZED,
        reason: wildcard
          ? "a PUBLISH topic cannot contain a wildcard"
          : other
            ? "topic belongs to another device"
            : `publish only to ${own}`,
      };
    }
    if (packet.retain) return { code: CLOSE_UNSUPPORTED, reason: "not supported: retained messages" };
    if (packet.payload.length > this.opts.maxPayloadBytes) {
      return {
        code: CLOSE_TOO_LARGE,
        reason: `payload of ${packet.payload.length} bytes exceeds the ${this.opts.maxPayloadBytes}-byte limit`,
      };
    }
    return null;
  }

  private refuseSubscribe(packet: SubscribePacket): CloseRequest | null {
    const own = replyTopic(this.opts.deviceId);
    for (const f of packet.filters) {
      if (f.topic === own) continue;
      const wildcard = f.topic.includes("#") || f.topic.includes("+");
      const other = /^fl\/[^/]+\/r$/.test(f.topic) && !wildcard;
      return {
        code: CLOSE_NOT_AUTHORIZED,
        reason: wildcard
          ? "wildcard subscriptions are not available"
          : other
            ? "topic belongs to another device"
            : `subscribe only to ${own}`,
      };
    }
    return null;
  }
}
