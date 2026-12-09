"""The MQTT-over-WebSocket client against a scripted WebSocket server on loopback.

The server here is written separately from the client (its own frame reader
and writer, its own MQTT bytes) so a mistake in the client's framing cannot be
mirrored by the thing that checks it. Expected MQTT packets are spelled out as
bytes from the 3.1.1 specification.
"""

import base64
import contextlib
import hashlib
import hmac
import json
import socket
import ssl
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest

from fieldlink import mqttws, protocol
from fieldlink.mqttws import (
    ConnectionClosed,
    ConnectRefused,
    HandshakeRefused,
    MqttWsClient,
    MqttWsError,
    UplinkStopped,
)

VECTORS = Path(__file__).resolve().parents[2] / "schema" / "vectors"

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CONT, TEXT, BINARY, CLOSE, PING, PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA

CONNACK_OK = bytes.fromhex("20020000")
PINGRESP = bytes.fromhex("d000")


def varint(n):
    out = bytearray()
    while True:
        n, digit = divmod(n, 128)
        out.append(digit | 0x80 if n else digit)
        if not n:
            return bytes(out)


def server_publish(topic, payload, qos=0, packet_id=None):
    body = struct.pack("!H", len(topic)) + topic.encode()
    if qos:
        body += struct.pack("!H", packet_id)
    body += payload
    return bytes([0x30 | (qos << 1)]) + varint(len(body)) + body


def puback(packet_id):
    return b"\x40\x02" + struct.pack("!H", packet_id)


def suback(packet_id, code=0):
    return b"\x90\x03" + struct.pack("!H", packet_id) + bytes([code])


class ClientClosed(Exception):
    """The client sent a close frame; the server has echoed it."""


class Hangup(Exception):
    """Raised by a script to drop the connection on the spot, with no close frame."""


class Frame:
    def __init__(self, fin, opcode, payload, masked, key, length_form):
        self.fin, self.opcode, self.payload = fin, opcode, payload
        self.masked, self.key, self.length_form = masked, key, length_form


class Peer:
    """The server's end of one connection."""

    def __init__(self, conn):
        self.conn = conn
        self.buf = b""
        self.request_line = ""
        self.headers = {}
        self.frames = []  # every frame the client sent, in order

    def read(self, n):
        while len(self.buf) < n:
            data = self.conn.recv(65536)
            if not data:
                raise EOFError("client closed the connection")
            self.buf += data
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def read_head(self):
        while b"\r\n\r\n" not in self.buf:
            data = self.conn.recv(65536)
            if not data:
                raise EOFError("client closed before sending a request")
            self.buf += data
        head, _, self.buf = self.buf.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        self.request_line = lines[0]
        self.headers = {k.strip().lower(): v.strip() for k, v in (line.split(":", 1) for line in lines[1:])}

    def recv_frame(self):
        b0, b1 = self.read(2)
        n, form = b1 & 0x7F, 7
        if n == 126:
            n, form = struct.unpack("!H", self.read(2))[0], 16
        elif n == 127:
            n, form = struct.unpack("!Q", self.read(8))[0], 64
        masked = bool(b1 & 0x80)
        key = self.read(4) if masked else b""
        payload = self.read(n)
        if masked:
            payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        frame = Frame(bool(b0 & 0x80), b0 & 0x0F, payload, masked, key, form)
        self.frames.append(frame)
        return frame

    def recv_message(self):
        """The next data message, reassembled; control frames are recorded and skipped."""
        data = b""
        while True:
            f = self.recv_frame()
            if f.opcode == CLOSE:
                self.send(CLOSE, f.payload)
                raise ClientClosed
            if f.opcode >= 0x8:
                continue
            data += f.payload
            if f.fin:
                return data

    def packets(self):
        """MQTT packets from the client, as raw bytes, whatever the framing."""
        stream = b""
        while True:
            while True:
                size = None
                for i in range(1, min(len(stream), 5)):
                    if not stream[i] & 0x80:
                        remaining = sum((stream[j] & 0x7F) << (7 * (j - 1)) for j in range(1, i + 1))
                        size = i + 1 + remaining
                        break
                if size is None or len(stream) < size:
                    break
                packet, stream = stream[:size], stream[size:]
                yield packet
            stream += self.recv_message()

    def send(self, opcode, payload=b"", fin=True, *, length_form=None, masked=False, rsv=0):
        n = len(payload)
        form = length_form or (7 if n < 126 else 16 if n < 65536 else 64)
        head = bytes([(0x80 if fin else 0) | rsv | opcode])
        mask_bit = 0x80 if masked else 0
        if form == 7:
            head += bytes([mask_bit | n])
        elif form == 16:
            head += bytes([mask_bit | 126]) + struct.pack("!H", n)
        else:
            head += bytes([mask_bit | 127]) + struct.pack("!Q", n)
        if masked:
            key = b"\x01\x02\x03\x04"
            payload = key + bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        self.conn.sendall(head + payload)

    def close(self, code=None, reason=""):
        self.send(CLOSE, b"" if code is None else struct.pack("!H", code) + reason.encode())


class WsServer:
    """Accepts connections, answers the opening handshake as told, then runs ``script(peer)``."""

    def __init__(self, script=None, *, handshake="ok", tls_context=None):
        self.script = script or (lambda peer: None)
        self.handshake = handshake
        self.tls_context = tls_context
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.url = f"ws://127.0.0.1:{self.port}/v1/mqtt"
        self.peers = []
        self.errors = []
        self.done = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, raw):
        conn = raw
        try:
            if self.tls_context:
                try:
                    conn = self.tls_context.wrap_socket(raw, server_side=True)
                except (ssl.SSLError, OSError):
                    return  # the client refused the certificate
            conn.settimeout(10)
            peer = Peer(conn)
            peer.index = len(self.peers)  # 0 for the first connection, 1 for the second, ...
            self.peers.append(peer)
            peer.read_head()
            if self._answer(peer):
                self.script(peer)
        except (ClientClosed, Hangup, EOFError):
            pass  # the client went away, which is how most scripts end
        except Exception as e:  # reported by the test through server.errors
            self.errors.append(e)
        finally:
            with contextlib.suppress(OSError):
                conn.close()
            self.done.set()

    def _answer(self, peer):
        key = peer.headers.get("sec-websocket-key", "")
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        mode = self.handshake
        if mode == "garbage":
            peer.conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n\r\n")
            return False
        if mode == "hangup":
            return False
        if mode.startswith("flood-"):
            # A refusal whose body never ends, in each framing HTTP has. Sent
            # until the client hangs up; how much it took is the test's business.
            head = b"HTTP/1.1 401 Unauthorized\r\ncontent-type: text/plain\r\n"
            head += {
                "flood-one-chunk": b"transfer-encoding: chunked\r\n\r\n7fffffff\r\n",
                "flood-chunks": b"transfer-encoding: chunked\r\n\r\n",
                "flood-length": b"content-length: 2147483647\r\n\r\n",
                "flood-unframed": b"connection: close\r\n\r\n",
            }[mode]
            piece = b"1000\r\n" + b"x" * 4096 + b"\r\n" if mode == "flood-chunks" else b"x" * 65536
            self.flooded = 0
            try:
                peer.conn.sendall(head)
                peer.conn.settimeout(5)
                while self.flooded < 64 * 1024 * 1024:
                    peer.conn.sendall(piece)
                    self.flooded += len(piece)
            except OSError:
                pass  # the client stopped reading and closed, which is the point
            return False
        if mode.startswith("refuse"):
            body = json.dumps({"ok": False, "error": "unauthorized", "req_id": "abc123abc123"}).encode()
            head = "HTTP/1.1 401 Unauthorized\r\ncontent-type: application/json\r\n"
            if mode == "refuse-chunked":
                half = len(body) // 2
                chunks = b"".join(b"%x\r\n%s\r\n" % (len(c), c) for c in (body[:half], body[half:]))
                peer.conn.sendall(
                    head.encode() + b"transfer-encoding: chunked\r\n\r\n" + chunks + b"0\r\n\r\n"
                )
            elif mode == "refuse-unframed":
                peer.conn.sendall(head.encode() + b"connection: close\r\n\r\n" + body)
            else:
                peer.conn.sendall(head.encode() + b"content-length: %d\r\n\r\n" % len(body) + body)
            return False
        lines = ["HTTP/1.1 101 Switching Protocols", "Upgrade: websocket", "Connection: keep-alive, Upgrade"]
        lines.append(
            f"Sec-WebSocket-Accept: {'AAAAAAAAAAAAAAAAAAAAAAAAAAA=' if mode == 'bad-accept' else accept}"
        )
        if mode == "other-protocol":
            lines.append("Sec-WebSocket-Protocol: mqttv3.1")
        elif mode != "no-protocol":
            lines.append("Sec-WebSocket-Protocol: mqtt")
        if mode == "extension":
            lines.append("Sec-WebSocket-Extensions: permessage-deflate")
        peer.conn.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        return mode in ("ok", "no-protocol")

    def stop(self):
        self.sock.close()


@pytest.fixture
def serve():
    """Start servers that are stopped, and whose script errors fail the test, at teardown."""
    servers = []

    def start(script=None, **kwargs):
        server = WsServer(script, **kwargs)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.stop()
        assert server.errors == [], f"server script failed: {server.errors!r}"


def opened(server, **kwargs):
    client = MqttWsClient(server.url, timeout=5, **kwargs)
    client.open()
    return client


def body_of(packet):
    """An MQTT packet without its fixed header (type byte and remaining length)."""
    i = 1
    while packet[i] & 0x80:
        i += 1
    return packet[i + 1 :]


def publish_id(packet):
    """The packet identifier of a QoS 1 PUBLISH."""
    body = body_of(packet)
    return struct.unpack_from("!H", body, 2 + struct.unpack_from("!H", body)[0])[0]


def publish_payload(packet):
    """The application payload of a PUBLISH."""
    body = body_of(packet)
    start = 2 + struct.unpack_from("!H", body)[0] + (2 if packet[0] & 0x06 else 0)
    return body[start:]


def published(peer):
    """Payloads of the PUBLISH packets a connection carried, in order."""
    return [publish_payload(p) for p in getattr(peer, "seen", []) if p[0] >> 4 == 3]


def broker(peer, on_packet=None):
    """Enough of a broker for the MQTT-level tests: CONNACK, SUBACK, PUBACK, PINGRESP, close on DISCONNECT."""
    peer.seen = []
    for packet in peer.packets():
        peer.seen.append(packet)
        if on_packet and on_packet(peer, packet):
            continue
        kind = packet[0] >> 4
        if kind == 1:
            peer.send(BINARY, CONNACK_OK)
        elif kind == 8:
            peer.send(BINARY, suback(struct.unpack_from("!H", body_of(packet))[0]))
        elif kind == 3 and packet[0] & 0x06:
            peer.send(BINARY, puback(publish_id(packet)))
        elif kind == 12:
            peer.send(BINARY, PINGRESP)
        elif kind == 14:
            peer.close(1000, "client disconnect")
            return


# ---------------------------------------------------------------------------
# Opening handshake
# ---------------------------------------------------------------------------


def test_upgrade_request_is_a_websocket_handshake_offering_mqtt_and_carrying_the_callers_headers(serve):
    server = serve()
    client = MqttWsClient(server.url, timeout=5)
    client.open({"Authorization": "TLM1 dev-1:k1:sig", "X-FieldLink-Connect": "mqtt-connect 1765152000"})
    server.done.wait(5)
    peer = server.peers[0]
    assert peer.request_line == "GET /v1/mqtt HTTP/1.1"
    h = peer.headers
    assert h["host"] == f"127.0.0.1:{server.port}"
    assert h["upgrade"].lower() == "websocket"
    assert h["connection"].lower() == "upgrade"
    assert h["sec-websocket-version"] == "13"
    assert h["sec-websocket-protocol"] == "mqtt"
    assert len(base64.b64decode(h["sec-websocket-key"], validate=True)) == 16
    assert h["authorization"] == "TLM1 dev-1:k1:sig"
    assert h["x-fieldlink-connect"] == "mqtt-connect 1765152000"
    assert client.subprotocol == "mqtt"


def test_each_connection_uses_a_new_websocket_key(serve):
    server = serve()
    for _ in range(3):
        opened(server).close()
    keys = {p.headers["sec-websocket-key"] for p in server.peers}
    assert len(keys) == 3


def test_a_wrong_sec_websocket_accept_is_refused(serve):
    server = serve(handshake="bad-accept")
    with pytest.raises(MqttWsError) as err:
        opened(server)
    assert err.value.stage == "handshake"
    assert "Sec-WebSocket-Accept" in err.value.message


@pytest.mark.parametrize("mode", ["refuse", "refuse-chunked", "refuse-unframed"])
def test_an_http_refusal_surfaces_the_status_and_body(serve, mode):
    server = serve(handshake=mode)
    client = MqttWsClient(server.url, timeout=5)
    with pytest.raises(HandshakeRefused) as err:
        client.open()
    assert err.value.status == 401
    assert err.value.json() == {"ok": False, "error": "unauthorized", "req_id": "abc123abc123"}
    assert err.value.headers["content-type"] == "application/json"
    client.close()  # harmless after a refusal
    with pytest.raises(MqttWsError):
        client.connect("dev-1")


def test_a_different_subprotocol_from_the_server_is_refused(serve):
    server = serve(handshake="other-protocol")
    with pytest.raises(MqttWsError) as err:
        opened(server)
    assert err.value.stage == "handshake" and "mqttv3.1" in err.value.message


def test_a_server_that_names_no_subprotocol_is_reported_not_refused(serve):
    server = serve(handshake="no-protocol")
    assert opened(server).subprotocol is None


def test_an_extension_that_was_not_offered_is_refused(serve):
    server = serve(handshake="extension")
    with pytest.raises(MqttWsError) as err:
        opened(server)
    assert err.value.stage == "handshake"


@pytest.mark.parametrize("mode", ["flood-one-chunk", "flood-chunks", "flood-length", "flood-unframed"])
def test_a_refusal_body_is_read_up_to_64_kib_and_no_further_whatever_its_framing(serve, mode):
    # One chunk declared as 2 GiB used to be buffered whole before the limit
    # was looked at. The server here keeps sending for as long as it is read.
    server = serve(handshake=mode)
    client = MqttWsClient(server.url, timeout=5)
    started = time.monotonic()
    with pytest.raises(HandshakeRefused) as err:
        client.open()
    assert time.monotonic() - started < 4.5, "gave up on the deadline (5 s), not on the limit"
    assert err.value.status == 401
    assert 0 < len(err.value.body) <= mqttws.REFUSAL_BODY_LIMIT
    assert set(err.value.body) == {ord("x")}
    assert len(client._buf) <= mqttws.REFUSAL_BODY_LIMIT
    # The connection was dropped, so the server could not go on sending either.
    assert server.done.wait(5)
    assert server.flooded < 16 * 1024 * 1024


def test_a_refusal_body_just_under_the_limit_is_returned_whole(serve):
    body = b"y" * (mqttws.REFUSAL_BODY_LIMIT - 4096)

    def answer(peer):
        chunks = b"".join(b"%x\r\n%s\r\n" % (len(c), c) for c in (body[:1000], body[1000:]))
        peer.conn.sendall(b"HTTP/1.1 503 Busy\r\ntransfer-encoding: chunked\r\n\r\n" + chunks + b"0\r\n\r\n")
        return False

    server = serve()
    server._answer = answer
    with pytest.raises(HandshakeRefused) as err:
        MqttWsClient(server.url, timeout=5).open()
    assert err.value.status == 503
    assert err.value.body == body


def test_name_lookup_tcp_and_tls_share_one_deadline(serve, monkeypatch):
    # A resolver that takes most of the time allowed, then a server that
    # accepts the TCP connection and never answers the TLS hello. One deadline
    # means the whole attempt takes `timeout`, not lookup time plus `timeout`.
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(1)
    real = socket.getaddrinfo

    def slow(*args, **kwargs):
        time.sleep(0.8)
        return real(*args, **kwargs)

    monkeypatch.setattr(mqttws.socket, "getaddrinfo", slow)
    client = MqttWsClient(f"wss://127.0.0.1:{silent.getsockname()[1]}/v1/mqtt", timeout=1.0)
    started = time.monotonic()
    with pytest.raises(MqttWsError) as err:
        client.open()
    elapsed = time.monotonic() - started
    silent.close()
    assert err.value.stage == "timeout"
    assert 0.9 < elapsed < 1.7  # 1.8 s or more if the lookup's 0.8 s were not counted against the deadline


def test_each_address_tried_gets_what_is_left_of_the_deadline_not_a_fresh_timeout(monkeypatch):
    tried = []

    class Unreachable:
        def __init__(self, *args):
            self.timeout = None

        def settimeout(self, value):
            self.timeout = value

        def connect(self, address):
            tried.append((address, self.timeout))
            time.sleep(0.2)
            raise TimeoutError("timed out")

        def close(self):
            pass

    def lookup(*args, **kwargs):
        time.sleep(0.3)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"192.0.2.{n}", 80)) for n in (1, 2, 3)]

    monkeypatch.setattr(mqttws.socket, "getaddrinfo", lookup)
    monkeypatch.setattr(mqttws.socket, "socket", Unreachable)
    with pytest.raises(MqttWsError) as err:
        MqttWsClient("ws://broker.invalid/v1/mqtt", timeout=1.0).open()
    assert err.value.stage == "timeout"
    assert [address[0] for address, _ in tried] == ["192.0.2.1", "192.0.2.2", "192.0.2.3"]
    allowed = [timeout for _, timeout in tried]
    assert allowed[0] <= 0.7 and allowed == sorted(allowed, reverse=True) and allowed[2] <= 0.3


def test_a_name_lookup_that_never_answers_is_given_up_on(monkeypatch):
    monkeypatch.setattr(mqttws.socket, "getaddrinfo", lambda *a, **k: time.sleep(3))
    started = time.monotonic()
    with pytest.raises(MqttWsError) as err:
        MqttWsClient("ws://broker.invalid/v1/mqtt", timeout=0.3).open()
    assert err.value.stage == "timeout"
    assert time.monotonic() - started < 2.5  # 3 s if the lookup were waited for


def test_a_name_that_does_not_resolve_is_a_dns_error(monkeypatch):
    def fail(*args, **kwargs):
        raise socket.gaierror(8, "nodename nor servname provided, or not known")

    monkeypatch.setattr(mqttws.socket, "getaddrinfo", fail)
    with pytest.raises(MqttWsError) as err:
        MqttWsClient("ws://broker.invalid/v1/mqtt", timeout=2).open()
    assert err.value.stage == "dns"


@pytest.mark.parametrize("mode", ["garbage", "hangup"])
def test_a_server_that_does_not_speak_http_is_a_handshake_error(serve, mode):
    server = serve(handshake=mode)
    with pytest.raises(MqttWsError) as err:
        opened(server)
    assert err.value.stage == "handshake"


def test_nothing_listening_is_a_tcp_error():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    with pytest.raises(MqttWsError) as err:
        MqttWsClient(f"ws://127.0.0.1:{port}/v1/mqtt", timeout=2).open()
    assert err.value.stage == "tcp"


@pytest.mark.parametrize("headers", [{"X-A": "1\r\nX-B: 2"}, {"X-A\r\nX-B": "1"}, {"X:A": "1"}, {"": "1"}])
def test_a_header_that_would_split_the_request_is_not_sent(serve, headers):
    server = serve()
    with pytest.raises(ValueError):
        MqttWsClient(server.url, timeout=5).open(headers)


def test_a_client_is_used_once(serve):
    server = serve()
    client = opened(server)
    with pytest.raises(MqttWsError):
        client.open()


@pytest.mark.parametrize("url", ["http://h/v1/mqtt", "wss:///v1/mqtt", "h:1883", ""])
def test_only_ws_urls_are_accepted(url):
    with pytest.raises(ValueError):
        MqttWsClient(url)


def test_default_ports_and_host_header():
    assert MqttWsClient("ws://example.test/v1/mqtt").port == 80
    assert MqttWsClient("wss://example.test/v1/mqtt").port == 443
    assert MqttWsClient("wss://example.test/v1/mqtt")._host_header == "example.test"
    assert MqttWsClient("wss://example.test:8443/v1/mqtt")._host_header == "example.test:8443"
    assert MqttWsClient("ws://example.test/a?b=1").path == "/a?b=1"


# ---------------------------------------------------------------------------
# FieldLink's handshake, topics and URL
# ---------------------------------------------------------------------------


def connect_key(secret):
    """The handshake key, computed here from the definition rather than by calling the client."""
    return hmac.new(bytes.fromhex(secret), b"fieldlink-mqtt-connect-v1", hashlib.sha256).hexdigest()


def test_handshake_headers_sign_the_connect_line_with_a_key_derived_for_the_handshake():
    secret = "ab" * 32
    line = "mqtt-connect 1765152000"
    headers = mqttws.handshake_headers(secret, "dev-1", "k1", 1765152000)
    assert headers["X-FieldLink-Connect"] == line
    assert headers["Authorization"] == protocol.auth_header(connect_key(secret), "dev-1", "k1", line)
    # Not the device secret: that would make this header a valid credential for
    # POST /v1/telemetry with the line as the body, for as long as the key lives.
    assert headers["Authorization"] != protocol.auth_header(secret, "dev-1", "k1", line)
    # The signature covers the line: another second is another signature.
    assert (
        headers["Authorization"]
        != mqttws.handshake_headers(secret, "dev-1", "k1", 1765152001)["Authorization"]
    )


def test_the_handshake_key_matches_the_shared_cross_language_vectors():
    vec = json.loads((VECTORS / "mqtt-connect.json").read_text())
    assert vec["label"].encode() == mqttws.CONNECT_KEY_LABEL
    ts = int(vec["connect_line"].split(" ")[1])
    assert mqttws.connect_line(ts) == vec["connect_line"]
    assert vec["cases"]
    for case in vec["cases"]:
        assert mqttws.connect_key(case["device_secret"]) == case["connect_key"]
        headers = mqttws.handshake_headers(case["device_secret"], vec["device_id"], vec["kid"], ts)
        assert headers["Authorization"] == case["authorization"]
        assert headers["Authorization"] != case["not_authorization"]
        # The body key over the same line is the vector's counter-example.
        body_signed = protocol.auth_header(
            case["device_secret"], vec["device_id"], vec["kid"], vec["connect_line"]
        )
        assert body_signed == case["not_authorization"]


def test_handshake_headers_default_to_the_current_time(monkeypatch):
    monkeypatch.setattr(mqttws.time, "time", lambda: 1765152000.9)
    assert mqttws.handshake_headers("ab" * 32, "dev-1")["X-FieldLink-Connect"] == "mqtt-connect 1765152000"


def test_topics_and_url():
    assert mqttws.telemetry_topic("dev-1") == "fl/dev-1/t"
    assert mqttws.reply_topic("dev-1") == "fl/dev-1/r"
    assert mqttws.mqtt_url("https://ingest.example.test") == "wss://ingest.example.test/v1/mqtt"
    assert mqttws.mqtt_url("https://ingest.example.test/") == "wss://ingest.example.test/v1/mqtt"
    assert mqttws.mqtt_url("http://127.0.0.1:8787") == "ws://127.0.0.1:8787/v1/mqtt"
    assert mqttws.mqtt_url("https://host.test/base/") == "wss://host.test/base/v1/mqtt"
    with pytest.raises(ValueError):
        mqttws.mqtt_url("ftp://host.test")


# ---------------------------------------------------------------------------
# Frames the client sends
# ---------------------------------------------------------------------------


def test_encode_frame_matches_the_rfc_6455_masked_example():
    # RFC 6455 section 5.7: a single-frame masked text message "Hello".
    frame = mqttws.encode_frame(TEXT, b"Hello", mask_key=bytes.fromhex("37fa213d"))
    assert frame.hex() == "818537fa213d7f9f4d5158"


@pytest.mark.parametrize(
    ("size", "second_byte", "extended"),
    [
        (0, 0x80, b""),
        (125, 0x80 | 125, b""),
        (126, 0x80 | 126, struct.pack("!H", 126)),
        (65535, 0x80 | 126, struct.pack("!H", 65535)),
        (65536, 0x80 | 127, struct.pack("!Q", 65536)),
    ],
)
def test_encode_frame_uses_the_shortest_length_form_and_sets_the_mask_bit(size, second_byte, extended):
    key = b"\x00\x00\x00\x00"  # a zero key leaves the payload readable
    frame = mqttws.encode_frame(BINARY, b"x" * size, mask_key=key)
    assert frame[0] == 0x82
    assert frame[1] == second_byte
    assert frame[2 : 2 + len(extended)] == extended
    assert frame[2 + len(extended) :] == key + b"x" * size


def test_encode_frame_fragments_and_control_frames():
    assert mqttws.encode_frame(BINARY, b"a", fin=False, mask_key=b"\0\0\0\0")[0] == 0x02
    assert mqttws.encode_frame(CONT, b"a", fin=False, mask_key=b"\0\0\0\0")[0] == 0x00
    assert mqttws.encode_frame(CONT, b"a", mask_key=b"\0\0\0\0")[0] == 0x80
    assert mqttws.encode_frame(PONG, b"", mask_key=b"\0\0\0\0") == b"\x8a\x80\0\0\0\0"
    with pytest.raises(ValueError):
        mqttws.encode_frame(BINARY, b"a", mask_key=b"\0")


def test_every_client_frame_is_binary_and_masked_with_its_own_key(serve):
    server = serve(broker)
    client = opened(server)
    client.connect("dev-1")
    for i in range(6):
        client.publish("fl/dev-1/t", b"reading %d" % i)
    client.disconnect()
    server.done.wait(5)
    frames = server.peers[0].frames
    data = [f for f in frames if f.opcode == BINARY]
    assert len(data) == 8  # CONNECT, six PUBLISH, DISCONNECT
    assert all(f.masked for f in frames), "RFC 6455: a client must mask every frame, control frames included"
    assert len({f.key for f in data}) > 1, "the masking key must not be constant"
    assert (
        data[1].payload
        == bytes.fromhex("32") + bytes([2 + 10 + 2 + 9]) + b"\x00\x0afl/dev-1/t\x00\x01reading 0"
    )


@pytest.mark.parametrize(("total", "form"), [(125, 7), (126, 16), (65535, 16), (65536, 64), (200_000, 64)])
def test_client_frames_of_every_length_form_arrive_intact(serve, total, form):
    server = serve(broker)
    client = opened(server)
    client.connect("dev-1")
    # A QoS 1 PUBLISH to topic "t": 1 type byte, the remaining length, 3 topic bytes, 2 id bytes, payload.
    overhead = 1 + (1 if total < 128 + 2 else 3) + 3 + 2
    payload = bytes(i % 251 for i in range(total - overhead))
    client.publish("t", payload)
    client.disconnect()
    server.done.wait(5)
    frame = next(f for f in server.peers[0].frames if f.opcode == BINARY and f.payload[0] == 0x32)
    assert len(frame.payload) == total
    assert frame.length_form == form
    assert frame.payload.endswith(payload)


def test_outgoing_messages_can_be_fragmented(serve):
    server = serve(broker)
    client = opened(server, max_frame_bytes=10)
    client.connect("dev-1")  # a 19-byte CONNECT: two frames
    client.publish("fl/dev-1/t", b"x" * 23)  # 39 bytes: four frames
    client.disconnect()
    server.done.wait(5)
    peer = server.peers[0]
    shape = [(f.opcode, f.fin, len(f.payload)) for f in peer.frames if f.opcode in (BINARY, CONT)]
    assert shape == [
        (BINARY, False, 10),
        (CONT, True, 9),
        (BINARY, False, 10),
        (CONT, False, 10),
        (CONT, False, 10),
        (CONT, True, 9),
        (BINARY, True, 2),
    ]
    assert peer.seen[1] == bytes.fromhex("3225") + b"\x00\x0afl/dev-1/t\x00\x01" + b"x" * 23


# ---------------------------------------------------------------------------
# Frames the client receives
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", [0, 100, 125, 126, 200, 65535, 65536, 300_000])
def test_server_frames_of_every_length_form_are_read(serve, size):
    payload = bytes(i % 253 for i in range(size))

    def script(peer):
        peer.send(BINARY, server_publish("fl/dev-1/r", payload))

    client = opened(serve(script))
    message = client.next_message()
    assert message.topic == "fl/dev-1/r"
    assert message.payload == payload


def test_a_fragmented_server_message_is_reassembled_and_a_ping_in_the_middle_is_answered(serve):
    packet = server_publish("fl/dev-1/r", b'{"ok":true,"accepted":1,"duplicate":0}')

    def script(peer):
        peer.send(BINARY, packet[:5], fin=False)
        peer.send(PING, b"are you there")
        peer.send(CONT, packet[5:20], fin=False)
        peer.send(CONT, b"", fin=False)
        peer.send(CONT, packet[20:], fin=True)
        peer.pong = peer.recv_frame()

    server = serve(script)
    client = opened(server)
    assert client.next_message().json() == {"ok": True, "accepted": 1, "duplicate": 0}
    server.done.wait(5)
    pong = server.peers[0].pong
    assert (pong.opcode, pong.payload, pong.masked, pong.fin) == (PONG, b"are you there", True, True)


def test_mqtt_packets_need_not_line_up_with_websocket_messages(serve):
    a, b, c = (server_publish("fl/dev-1/r", bytes([65 + i]) * (10 + i)) for i in range(3))

    def script(peer):
        peer.send(BINARY, a + b + c[:4])  # two packets and the start of a third in one message
        peer.send(BINARY, b"")  # an empty message carries nothing and breaks nothing
        for byte in c[4:]:  # the rest, a byte per message
            peer.send(BINARY, bytes([byte]))

    client = opened(serve(script))
    assert [client.next_message().payload for _ in range(3)] == [b"A" * 10, b"B" * 11, b"C" * 12]


def test_a_read_that_times_out_mid_frame_loses_nothing(serve):
    packet = server_publish("fl/dev-1/r", b"x" * 300)  # a 16-bit length frame
    first, second = threading.Event(), threading.Event()

    def script(peer):
        whole = bytes([0x82, 126]) + struct.pack("!H", len(packet)) + packet
        peer.conn.sendall(whole[:3])  # stops inside the frame header
        first.wait(5)
        peer.conn.sendall(whole[3:150])  # stops inside the payload
        second.wait(5)
        peer.conn.sendall(whole[150:])

    client = opened(serve(script))
    assert client.next_message(timeout=0.15) is None
    first.set()
    assert client.next_message(timeout=0.15) is None
    second.set()
    assert client.next_message(timeout=5).payload == b"x" * 300


def test_a_close_frame_surfaces_its_code_and_reason_and_is_echoed(serve):
    def script(peer):
        peer.close(4003, "topic belongs to another device")
        peer.echo = peer.recv_frame()

    server = serve(script)
    client = opened(server)
    with pytest.raises(ConnectionClosed) as err:
        client.next_message()
    assert (err.value.code, err.value.reason) == (4003, "topic belongs to another device")
    assert client.closed == (4003, "topic belongs to another device")
    server.done.wait(5)
    echo = server.peers[0].echo
    assert (echo.opcode, echo.payload, echo.masked) == (CLOSE, struct.pack("!H", 4003), True)
    # The connection stays closed, with the same explanation.
    with pytest.raises(ConnectionClosed) as again:
        client.publish("fl/dev-1/t", b"{}")
    assert again.value.code == 4003
    assert client.wait_closed() == (4003, "topic belongs to another device")


def test_a_close_frame_without_a_code_reads_as_1005(serve):
    client = opened(serve(lambda peer: peer.close()))
    assert client.wait_closed() == (1005, "")


def test_a_connection_that_ends_without_a_close_frame_reads_as_1006(serve):
    client = opened(serve(lambda peer: None))
    with pytest.raises(ConnectionClosed) as err:
        client.next_message()
    assert err.value.code == 1006
    assert client.closed is not None and client.closed[0] == 1006


def test_a_publish_into_a_connection_the_server_closed_reports_the_servers_code(serve):
    ready = threading.Event()

    def script(peer):
        peer.close(4004, "replaced by a newer connection")
        ready.set()

    server = serve(script)
    client = opened(server)
    ready.wait(5)
    server.done.wait(5)
    with pytest.raises(ConnectionClosed) as err:
        for _ in range(50):  # until the write fails or the close frame is read, whichever the OS gives first
            client.publish("fl/dev-1/t", b"x" * 4096, timeout=2)
    assert (err.value.code, err.value.reason) == (4004, "replaced by a newer connection")


def violation(serve, script, **kwargs):
    """Run a script that breaks the protocol; return the error and the close frame the client sent back."""

    def wrapped(peer):
        script(peer)
        try:
            while True:
                frame = peer.recv_frame()
                if frame.opcode == CLOSE:
                    peer.got_close = frame
                    return
        except EOFError:
            peer.got_close = None

    server = serve(wrapped)
    client = opened(server, **kwargs)
    with pytest.raises(MqttWsError) as err:
        client.next_message()
    server.done.wait(5)
    sent = server.peers[0].got_close
    code = struct.unpack("!H", sent.payload[:2])[0] if sent else None
    return err.value, code, client


@pytest.mark.parametrize(
    ("name", "script", "code", "says"),
    [
        ("a masked frame", lambda p: p.send(BINARY, b"\xd0\x00", masked=True), 1002, "masked"),
        ("reserved bits", lambda p: p.send(BINARY, b"\xd0\x00", rsv=0x40), 1002, "reserved bits"),
        ("an unknown opcode", lambda p: p.send(0x3, b""), 1002, "unknown opcode"),
        (
            "a continuation with nothing to continue",
            lambda p: p.send(CONT, b"\xd0\x00"),
            1002,
            "no message in progress",
        ),
        (
            "a new message inside a fragmented one",
            lambda p: (p.send(BINARY, b"\xd0", fin=False), p.send(BINARY, b"\x00")),
            1002,
            "inside a fragmented message",
        ),
        ("a fragmented control frame", lambda p: p.send(PING, b"", fin=False), 1002, "control frame"),
        ("a control frame over 125 bytes", lambda p: p.send(PING, b"x" * 126), 1002, "control frame"),
        (
            "a 16-bit length for a short payload",
            lambda p: p.send(BINARY, b"\xd0\x00", length_form=16),
            1002,
            "minimally",
        ),
        (
            "a 64-bit length for a short payload",
            lambda p: p.send(BINARY, b"\xd0\x00", length_form=64),
            1002,
            "minimally",
        ),
        ("a one-byte close payload", lambda p: p.send(CLOSE, b"\x03"), 1002, "one-byte"),
        ("a text message", lambda p: p.send(TEXT, b"hello"), 1003, "binary"),
    ],
)
def test_a_server_that_breaks_the_websocket_protocol_is_dropped_with_the_matching_close_code(
    serve, name, script, code, says
):
    error, sent_code, client = violation(serve, script)
    assert error.stage == "websocket", name
    assert says in error.message, name
    assert not isinstance(error, ConnectionClosed)
    assert sent_code == code, name
    assert client.closed is not None and client.closed[0] == code


def test_a_message_over_the_limit_is_refused_from_its_header(serve):
    def script(peer):
        # Only the header of a 5,000-byte frame: the client must not wait for the body.
        peer.conn.sendall(bytes([0x82, 126]) + struct.pack("!H", 5000))

    error, sent_code, _ = violation(serve, script, max_message_bytes=1000)
    assert error.stage == "websocket"
    assert sent_code == 1009


def test_fragments_that_add_up_past_the_limit_are_refused(serve):
    def script(peer):
        peer.send(BINARY, b"x" * 400, fin=False)
        peer.send(CONT, b"x" * 400, fin=False)
        peer.send(CONT, b"x" * 400, fin=False)

    error, sent_code, _ = violation(serve, script, max_message_bytes=1000)
    assert sent_code == 1009 and error.stage == "websocket"


@pytest.mark.parametrize(
    ("name", "packet"),
    [
        ("PUBREC", bytes.fromhex("50020001")),
        ("a packet only a client sends (SUBSCRIBE)", bytes.fromhex("82060001000161") + b"\x00"),
        ("CONNACK of the wrong length", bytes.fromhex("200100")),
        ("PUBLISH at QoS 2", bytes.fromhex("3405000161") + b"\x00\x01"),
        ("PUBLISH whose topic overruns the packet", bytes.fromhex("3003000961")),
        ("PUBLISH whose topic is not UTF-8", bytes.fromhex("30030001ff")),
        ("a five-byte remaining length", bytes.fromhex("30ffffffff01")),
    ],
)
def test_a_server_that_breaks_mqtt_is_dropped(serve, name, packet):
    error, sent_code, _ = violation(serve, lambda p: p.send(BINARY, packet))
    assert error.stage == "mqtt", name
    assert sent_code == 1002, name


# ---------------------------------------------------------------------------
# MQTT
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("n", "encoded"),
    [
        (0, "00"),
        (127, "7f"),
        (128, "8001"),
        (16383, "ff7f"),
        (16384, "808001"),
        (2097151, "ffff7f"),
        (2097152, "80808001"),
        (268435455, "ffffff7f"),
    ],
)
def test_remaining_length_encoding_matches_the_specification_table(n, encoded):
    assert mqttws.encode_remaining_length(n).hex() == encoded


@pytest.mark.parametrize("n", [-1, 268435456])
def test_remaining_length_out_of_range_is_an_error(n):
    with pytest.raises(ValueError):
        mqttws.encode_remaining_length(n)


def test_packets_are_the_bytes_the_specification_describes():
    # CONNECT: "MQTT", level 4, clean session, keep-alive 60, client id "dev-1".
    assert mqttws.encode_connect("dev-1", 60).hex() == "101100044d5154540402003c00056465762d31"
    assert mqttws.encode_connect("dev-1", 0)[10:12] == b"\x00\x00"
    # SUBSCRIBE: flags 0010, packet id 1, "fl/d/r", requested QoS 0.
    assert mqttws.encode_subscribe(1, "fl/d/r").hex() == "820b00010006666c2f642f7200"
    # PUBLISH QoS 1: packet id 2 after the topic. QoS 0: no packet id. DUP sets bit 3.
    assert mqttws.encode_publish("fl/d/t", b"{}", qos=1, packet_id=2).hex() == "320c0006666c2f642f7400027b7d"
    assert mqttws.encode_publish("fl/d/t", b"{}", qos=0).hex() == "300a0006666c2f642f747b7d"
    assert mqttws.encode_publish("fl/d/t", b"{}", qos=1, packet_id=2, dup=True)[0] == 0x3A
    assert mqttws.encode_puback(0x1234).hex() == "40021234"
    assert mqttws.PINGREQ.hex() == "c000"
    assert mqttws.DISCONNECT.hex() == "e000"
    # A 200-byte payload needs a two-byte remaining length.
    assert mqttws.encode_publish("t", b"x" * 200, qos=0)[:3].hex() == "30cb01"


@pytest.mark.parametrize(
    "call",
    [
        lambda: mqttws.encode_publish("fl/d/t", b"", qos=2, packet_id=1),
        lambda: mqttws.encode_publish("fl/d/t", b"", qos=1),
        lambda: mqttws.encode_publish("fl/d/t", b"", qos=1, packet_id=0),
        lambda: mqttws.encode_publish("fl/d/t", b"", qos=1, packet_id=65536),
        lambda: mqttws.encode_publish("fl/+/t", b"", qos=0),
        lambda: mqttws.encode_publish("fl/#", b"", qos=0),
        lambda: mqttws.encode_publish("", b"", qos=0),
        lambda: mqttws.encode_connect("dev-1", 65536),
        lambda: mqttws.encode_connect("x" * 65536),
        lambda: mqttws.encode_subscribe(0, "fl/d/r"),
        lambda: mqttws.encode_subscribe(1, "fl/d/r", qos=2),
    ],
)
def test_packets_this_client_does_not_send_are_refused_before_the_wire(call):
    with pytest.raises(ValueError):
        call()


def test_connect_subscribe_publish_ping_disconnect_against_a_broker(serve):
    def reply_then_ack(peer, packet):
        if packet[0] == 0x32:
            packet_id = publish_id(packet)
            peer.send(BINARY, server_publish("fl/dev-1/r", b'{"ok":true,"accepted":1,"duplicate":0}'))
            peer.send(BINARY, puback(packet_id))
            return True
        return False

    server = serve(lambda peer: broker(peer, reply_then_ack))
    client = opened(server)
    client.connect("dev-1", keep_alive=45)
    assert client.session_present is False
    assert client.subscribe("fl/dev-1/r") == 0
    assert client.publish("fl/dev-1/t", '{"v":1}') == 2
    # The reply was sent before the PUBACK, so it is already here.
    assert [m.json() for m in client.inbox] == [{"ok": True, "accepted": 1, "duplicate": 0}]
    assert client.next_message(timeout=0).topic == "fl/dev-1/r"
    assert client.next_message(timeout=0.05) is None
    client.ping()
    assert client.disconnect() == (1000, "client disconnect")
    server.done.wait(5)
    assert [p.hex() for p in server.peers[0].seen] == [
        "1011" + "00044d515454" + "04" + "02" + "002d" + "0005" + b"dev-1".hex(),
        "820f" + "0001" + "000a" + b"fl/dev-1/r".hex() + "00",
        "3215" + "000a" + b"fl/dev-1/t".hex() + "0002" + b'{"v":1}'.hex(),
        "c000",
        "e000",
    ]


def test_a_refused_connect_raises_with_the_return_code(serve):
    def script(peer):
        next(peer.packets())
        peer.send(BINARY, bytes.fromhex("20020002"))
        peer.close(4003, "client id is not this device")

    client = opened(serve(script))
    with pytest.raises(ConnectRefused) as err:
        client.connect("someone-else")
    assert err.value.return_code == 2
    assert client.wait_closed() == (4003, "client id is not this device")


def test_a_refused_subscription_raises(serve):
    def refuse(peer, packet):
        if packet[0] >> 4 == 8:
            peer.send(BINARY, suback(struct.unpack_from("!H", body_of(packet))[0], 0x80))
            return True
        return False

    client = opened(serve(lambda peer: broker(peer, refuse)))
    client.connect("dev-1")
    with pytest.raises(MqttWsError) as err:
        client.subscribe("fl/other/r")
    assert err.value.stage == "mqtt" and "refused" in err.value.message


def test_publish_does_not_return_until_its_own_puback_arrives(serve):
    release = threading.Event()

    def hold(peer, packet):
        if packet[0] == 0x32:
            packet_id = publish_id(packet)
            peer.send(BINARY, puback(packet_id + 100))  # an acknowledgement for some other packet
            release.wait(5)
            peer.send(BINARY, puback(packet_id))
            return True
        return False

    client = opened(serve(lambda peer: broker(peer, hold)))
    client.connect("dev-1")
    packet_id = client.send_publish("fl/dev-1/t", b"{}")
    with pytest.raises(MqttWsError) as err:
        client.wait_puback(packet_id, timeout=0.2)
    assert err.value.stage == "timeout" and "PUBACK" in err.value.message
    release.set()
    client.wait_puback(packet_id, timeout=5)


def test_qos_0_publish_has_no_packet_id_and_waits_for_nothing(serve):
    server = serve(broker)
    client = opened(server)
    client.connect("dev-1")
    assert client.send_publish("fl/dev-1/t", b"{}", qos=0) is None
    client.disconnect()
    server.done.wait(5)
    assert server.peers[0].seen[1].hex() == "300e000a" + b"fl/dev-1/t".hex() + b"{}".hex()


def test_a_qos_1_publish_from_the_server_is_acknowledged(serve):
    def script(peer):
        peer.send(BINARY, server_publish("fl/dev-1/r", b"hi", qos=1, packet_id=7))
        peer.ack = next(peer.packets())

    server = serve(script)
    client = opened(server)
    message = client.next_message()
    assert (message.payload, message.qos) == (b"hi", 1)
    server.done.wait(5)
    assert server.peers[0].ack.hex() == "40020007"


def test_packet_identifiers_count_up_and_wrap_past_65535_without_using_zero():
    client = MqttWsClient("ws://127.0.0.1:1/v1/mqtt")
    assert [client._take_packet_id() for _ in range(3)] == [1, 2, 3]
    client._next_packet_id = 65535
    assert [client._take_packet_id() for _ in range(3)] == [65535, 1, 2]


def test_nothing_can_be_sent_before_open_or_after_close(serve):
    client = MqttWsClient("ws://127.0.0.1:1/v1/mqtt")
    with pytest.raises(MqttWsError):
        client.connect("dev-1")
    server = serve(broker)
    client = opened(server)
    client.connect("dev-1")
    client.close()
    client.close()  # idempotent
    assert client.closed is not None
    with pytest.raises(ConnectionClosed):
        client.publish("fl/dev-1/t", b"{}")


def test_close_from_the_client_sends_a_masked_1000_and_completes_the_handshake(serve):
    def script(peer):
        frame = peer.recv_frame()
        peer.first = frame
        peer.send(CLOSE, frame.payload)

    server = serve(script)
    client = opened(server)
    client.close()
    server.done.wait(5)
    first = server.peers[0].first
    assert (first.opcode, first.payload, first.masked) == (CLOSE, struct.pack("!H", 1000), True)
    assert client.closed == (1000, "")


def test_context_manager_closes(serve):
    server = serve(broker)
    with MqttWsClient(server.url, timeout=5) as client:
        client.open()
        client.connect("dev-1")
    assert client.closed is not None


# ---------------------------------------------------------------------------
# The delivery rule across reconnects (MqttUplink)
# ---------------------------------------------------------------------------


def uplink(server, **kwargs):
    return mqttws.MqttUplink(server.url, "dev-1", "ab" * 32, timeout=5, **kwargs)


def flaky(*, drop_after_ack=(), drop_before_ack=()):
    """A broker that hangs up, with no close frame, on the connections named (by index):
    right after sending a PUBACK, or on receiving a PUBLISH without acknowledging it."""

    def on_packet(peer, packet):
        if packet[0] == 0x32:
            if peer.index in drop_before_ack:
                raise Hangup
            peer.send(BINARY, server_publish("fl/dev-1/r", b'{"ok":true,"n":%d}' % len(published(peer))))
            peer.send(BINARY, puback(publish_id(packet)))
            if peer.index in drop_after_ack:
                raise Hangup
            return True
        return False

    return lambda peer: broker(peer, on_packet)


def test_after_a_connection_dropped_right_after_a_puback_the_acknowledged_batch_is_sent_again_first(serve):
    server = serve(flaky(drop_after_ack={0}))
    link = uplink(server)
    link.publish(b"batch-A")  # acknowledged, and then the server is gone
    assert (link.last_acked, link.in_doubt) == (b"batch-A", False)

    with pytest.raises(ConnectionClosed) as err:
        link.publish(b"batch-B")
    assert err.value.code == 1006
    # B was never acknowledged: it is the caller's to resend, and A is still the batch in doubt.
    assert (link.last_acked, link.in_doubt, link.connected) == (b"batch-A", True, False)

    link.publish(b"batch-B")
    assert (link.republished, link.connections) == (1, 2)
    assert (link.last_acked, link.in_doubt) == (b"batch-B", False)
    link.publish(b"batch-C")
    assert link.close() == (1000, "client disconnect")

    assert published(server.peers[0]) == [b"batch-A"]
    # On the new connection: the batch in doubt first, then the new ones, and A only once.
    assert published(server.peers[1]) == [b"batch-A", b"batch-B", b"batch-C"]
    assert link.republished == 1


def test_a_clean_close_leaves_nothing_in_doubt_and_nothing_is_sent_twice(serve):
    server = serve(flaky())
    link = uplink(server)
    link.publish(b"batch-A")
    assert link.close() == (1000, "client disconnect")
    assert link.in_doubt is False
    link.publish(b"batch-B")
    link.close()
    assert [published(p) for p in server.peers] == [[b"batch-A"], [b"batch-B"]]
    assert (link.republished, link.connections) == (0, 2)


def test_a_dropped_connection_is_treated_as_unclean_even_if_nothing_failed_to_send(serve):
    server = serve(flaky())
    link = uplink(server)
    link.publish(b"batch-A")
    link.abort()  # the link died: no DISCONNECT, no close frame
    assert (link.in_doubt, link.connected, link.last_close[0]) == (True, False, 1006)
    assert link.connect() is True
    assert [m.json() for m in link.recovered] == [{"ok": True, "n": 1}]
    assert link.connect() is False  # already connected, nothing left in doubt
    link.close()
    assert [published(p) for p in server.peers] == [[b"batch-A"], [b"batch-A"]]


def test_a_re_publish_that_is_not_acknowledged_settles_nothing(serve):
    # Connection 0 dies after acknowledging A; connection 1 dies on receiving the repeat of A.
    server = serve(flaky(drop_after_ack={0}, drop_before_ack={1}))
    link = uplink(server)
    link.publish(b"batch-A")
    with pytest.raises(ConnectionClosed):
        link.publish(b"batch-B")
    with pytest.raises(ConnectionClosed):
        link.publish(b"batch-B")  # reconnects, repeats A, and the connection dies again
    assert (link.last_acked, link.in_doubt, link.republished) == (b"batch-A", True, 0)
    link.publish(b"batch-B")
    link.close()
    assert published(server.peers[1]) == [b"batch-A"]
    assert published(server.peers[2]) == [b"batch-A", b"batch-B"]
    assert link.republished == 1


def test_a_server_close_that_is_not_1000_also_leaves_the_last_batch_in_doubt(serve):
    def script(peer):
        def on_packet(peer, packet):
            if packet[0] == 0x32 and peer.index == 0 and publish_payload(packet) == b"batch-B":
                peer.close(1011, "internal error")
                raise Hangup
            return False

        broker(peer, on_packet)

    server = serve(script)
    link = uplink(server)
    link.publish(b"batch-A")
    with pytest.raises(ConnectionClosed) as err:
        link.publish(b"batch-B")
    assert err.value.code == 1011
    assert link.in_doubt is True
    link.publish(b"batch-B")
    link.close()
    assert published(server.peers[1]) == [b"batch-A", b"batch-B"]


def closing(code, *, when="publish-B"):
    """A broker whose first connection ends with a server close frame carrying ``code``:
    on receiving batch-B (unacknowledged), right after the SUBACK, or in answer to CONNECT."""

    def script(peer):
        if peer.index == 0 and when == "connect":
            next(peer.packets())
            peer.close(code, "bye")
            raise Hangup

        def on_packet(peer, packet):
            if peer.index != 0:
                return False
            if when == "idle" and packet[0] == 0x82:
                peer.send(BINARY, suback(struct.unpack("!H", body_of(packet)[:2])[0]))
                peer.close(code, "bye")
                raise Hangup
            if when == "publish-B" and packet[0] == 0x32 and publish_payload(packet) == b"batch-B":
                peer.close(code, "bye")
                raise Hangup
            return False

        broker(peer, on_packet)

    return script


@pytest.mark.parametrize("code", sorted(mqttws.STOP_CODES))
def test_a_close_code_that_says_stop_is_not_answered_by_reconnecting(serve, code):
    assert sorted(mqttws.STOP_CODES) == [4000, 4001, 4002, 4003, 4004, 4005]
    server = serve(closing(code))
    link = uplink(server)
    link.publish(b"batch-A")
    with pytest.raises(UplinkStopped) as err:
        link.publish(b"batch-B")
    assert (err.value.code, err.value.reason) == (code, "bye")
    assert isinstance(err.value, ConnectionClosed)  # callers that catch the general error still do
    assert link.stopped == (code, "bye") and link.connected is False

    # The caller's retry loop gets the same answer, and no connection is opened for it.
    for call in (lambda: link.publish(b"batch-B"), link.connect, link.ping):
        with pytest.raises(UplinkStopped) as again:
            call()
        assert again.value.code == code
    assert len(server.peers) == 1 and link.connections == 1

    # Once whoever is responsible has dealt with it, the uplink can be told to go on;
    # the connection did not end cleanly, so the acknowledged batch goes first.
    link.resume()
    link.publish(b"batch-B")
    link.close()
    assert published(server.peers[1]) == [b"batch-A", b"batch-B"]


@pytest.mark.parametrize("code", [1001, 1011, 1013])
def test_the_platforms_own_close_codes_leave_reconnecting_to_the_caller(serve, code):
    server = serve(closing(code))
    link = uplink(server)
    link.publish(b"batch-A")
    with pytest.raises(ConnectionClosed) as err:
        link.publish(b"batch-B")
    assert not isinstance(err.value, UplinkStopped)
    assert link.stopped is None
    link.publish(b"batch-B")
    link.close()
    assert len(server.peers) == 2


def test_taken_over_while_idle_stops_the_uplink_on_its_next_use(serve):
    # Another connection became this device while this one sat idle. Coming
    # back would take the connection away from it again, and so on in turns.
    server = serve(closing(4004, when="idle"))
    link = uplink(server)
    assert link.connect() is False
    with pytest.raises(UplinkStopped) as err:
        link.publish(b"batch-A")
    assert err.value.code == 4004
    with pytest.raises(UplinkStopped):
        link.publish(b"batch-A")
    assert len(server.peers) == 1


def test_a_stop_code_in_answer_to_connect_stops_the_uplink_too(serve):
    server = serve(closing(4003, when="connect"))
    link = uplink(server)
    with pytest.raises(UplinkStopped) as err:
        link.publish(b"batch-A")
    assert err.value.code == 4003 and link.stopped == (4003, "bye")
    with pytest.raises(UplinkStopped):
        link.connect()
    assert len(server.peers) == 1 and link.connections == 0 and link.last_acked is None


def test_a_batch_recorded_before_a_restart_is_published_first(serve):
    server = serve(flaky())
    link = uplink(server, last_acked='{"v":1,"from":"before the restart"}')
    assert link.in_doubt is True
    link.publish(b"batch-new")
    link.close()
    assert published(server.peers[0]) == [b'{"v":1,"from":"before the restart"}', b"batch-new"]


def test_with_nothing_acknowledged_yet_there_is_nothing_to_repeat(serve):
    server = serve(flaky(drop_before_ack={0}))
    link = uplink(server)
    with pytest.raises(ConnectionClosed):
        link.publish(b"batch-A")
    assert (link.last_acked, link.in_doubt) == (None, True)
    link.publish(b"batch-A")
    link.close()
    assert published(server.peers[1]) == [b"batch-A"]
    assert link.republished == 0


def test_every_connection_is_signed_afresh_and_set_up_the_same_way(serve):
    server = serve(flaky(drop_after_ack={0}))
    link = uplink(server)
    link.publish(b"batch-A")
    with pytest.raises(ConnectionClosed):
        link.publish(b"batch-B")
    link.publish(b"batch-B")
    link.close()
    for peer in server.peers:
        line = peer.headers["x-fieldlink-connect"]
        assert line.startswith("mqtt-connect ") and line.split(" ")[1].isdigit()
        assert peer.headers["authorization"] == protocol.auth_header(
            connect_key("ab" * 32), "dev-1", "k1", line
        )
        assert peer.seen[0] == mqttws.encode_connect("dev-1", 60)
        assert peer.seen[1] == mqttws.encode_subscribe(1, "fl/dev-1/r")


def test_publish_returns_the_replies_to_that_publish(serve):
    server = serve(flaky())
    with uplink(server) as link:
        assert [m.json() for m in link.publish(b"batch-A")] == [{"ok": True, "n": 1}]
        assert [m.json() for m in link.publish(b"batch-B")] == [{"ok": True, "n": 2}]
        link.ping()
    assert link.connected is False and link.last_close == (1000, "client disconnect")


def test_a_refused_handshake_is_raised_and_changes_nothing(serve):
    server = serve(handshake="refuse")
    link = uplink(server, last_acked=b"batch-A")
    with pytest.raises(HandshakeRefused):
        link.publish(b"batch-B")
    assert (link.last_acked, link.in_doubt, link.connected, link.connections) == (b"batch-A", True, False, 0)


def test_abort_drops_the_socket_without_a_close_frame(serve):
    def script(peer):
        try:
            peer.recv_frame()
            peer.ended = "frame"
        except EOFError:
            peer.ended = "eof"

    server = serve(script)
    client = opened(server)
    client.abort()
    server.done.wait(5)
    assert server.peers[0].ended == "eof"
    assert server.peers[0].frames == []
    assert client.closed is not None and client.closed[0] == 1006
    with pytest.raises(ConnectionClosed):
        client.publish("fl/dev-1/t", b"{}")


# ---------------------------------------------------------------------------
# TLS
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def tls_material(tmp_path_factory):
    folder = tmp_path_factory.mktemp("mqttws-tls")
    cert, key = folder / "cert.pem", folder / "key.pem"
    command = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-nodes",
    ]
    command += ["-keyout", str(key), "-out", str(cert), "-days", "1", "-subj", "/CN=localhost"]
    command += ["-addext", "subjectAltName=DNS:localhost"]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("openssl is not available to make a test certificate")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx, str(cert)


def test_wss_works_end_to_end_with_a_trusted_certificate(serve, tls_material):
    ctx, cafile = tls_material
    server = serve(broker, tls_context=ctx)
    client = MqttWsClient(f"wss://localhost:{server.port}/v1/mqtt", timeout=5, cafile=cafile)
    client.open()
    assert client.tls_version in ("TLSv1.2", "TLSv1.3")
    client.connect("dev-1")
    client.publish("fl/dev-1/t", b"x" * 70_000)
    assert client.disconnect() == (1000, "client disconnect")


def test_wss_refuses_a_certificate_it_cannot_verify(serve, tls_material):
    ctx, _cafile = tls_material
    server = serve(broker, tls_context=ctx)
    with pytest.raises(MqttWsError) as err:
        MqttWsClient(f"wss://localhost:{server.port}/v1/mqtt", timeout=5).open()  # system trust store
    assert err.value.stage == "tls"
    assert "certificate" in err.value.message.lower()


def test_wss_refuses_a_certificate_for_another_host_name(serve, tls_material):
    ctx, cafile = tls_material
    server = serve(broker, tls_context=ctx)
    with pytest.raises(MqttWsError) as err:
        MqttWsClient(f"wss://127.0.0.1:{server.port}/v1/mqtt", timeout=5, cafile=cafile).open()
    assert err.value.stage == "tls"


def test_there_is_no_way_to_turn_verification_off():
    client = MqttWsClient("wss://example.test/v1/mqtt")
    assert client._ctx is not None
    assert client._ctx.verify_mode == ssl.CERT_REQUIRED
    assert client._ctx.check_hostname is True
