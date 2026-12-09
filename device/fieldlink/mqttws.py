"""MQTT 3.1.1 over WebSocket: the small part FieldLink uses, on the standard library alone.

The ingest endpoint accepts telemetry over HTTPS (``transport.py``) and over
MQTT carried in a WebSocket (``GET /v1/mqtt``). This is the client for the
second: one connection, QoS 1 publishes to ``fl/<device_id>/t``, replies read
from ``fl/<device_id>/r``. It is not a general MQTT client. It has what that
exchange needs and refuses the rest loudly.

Three layers, top to bottom:

    MQTT      CONNECT, PUBLISH (QoS 0/1), SUBSCRIBE, PINGREQ, DISCONNECT out;
              CONNACK, PUBLISH, PUBACK, SUBACK, PINGRESP in.
    WebSocket RFC 6455 client: opening handshake with the Sec-WebSocket-Accept
              check, subprotocol "mqtt", binary frames, every client frame
              masked with a fresh key, 7/16/64-bit lengths, fragmented messages
              reassembled, ping answered, close handshake with code and reason.
    Bytes     plain TCP (ws://) or TLS (wss://). TLS verifies the certificate
              chain and the host name; there is no switch to turn that off.

MQTT packets and WebSocket frames are not aligned with each other: a packet
may span frames and a frame may hold several packets, in both directions. The
reader treats the binary messages as one byte stream for that reason.

The handshake is where the device proves who it is. It signs one line,
``mqtt-connect <unix seconds>``, in the TLM1 form of an HTTPS body signature,
and sends the line in ``X-FieldLink-Connect``::

    Authorization: TLM1 <device_id>:<kid>:<signature over the line>
    X-FieldLink-Connect: mqtt-connect 1765152000

The key is not the device secret itself but one derived from it for this
purpose, ``HMAC-SHA256(device_secret, "fieldlink-mqtt-connect-v1")``
(:func:`connect_key`), so a handshake signature is never a valid signature
for an HTTPS body, and a body signature never opens a connection.

The server refuses a line more than 120 s from its own clock, so a device
needs a set clock before it can use this path. Nothing after the handshake is
signed: on wss:// the TLS session carries it, and a captured handshake can be
replayed only inside that window, and only as a handshake.

A refused handshake is an HTTP response (401, 403, 426, 503) and raises
:class:`HandshakeRefused` with the status and body. Once the WebSocket is
open, the server ends a session it will not continue with a close code in
4000-4999 and a reason; that raises :class:`ConnectionClosed` carrying both.
A connection that dies without a close frame is reported as code 1006.

Delivery. ``publish`` returns when the PUBACK arrives, which the server sends
after it has applied the envelope. A connection that ended any other way than
a clean close leaves the last acknowledgement in doubt: publish that batch
again on the next connection. The backend deduplicates by sequence number, so
a repeat costs bytes and nothing else. :class:`MqttUplink` is that rule as
code: it owns the connection across reconnects, remembers the last batch that
was acknowledged, and sends it again first when the previous connection did
not end cleanly. It also knows which close codes mean "do not come back":
after one of those it raises :class:`UplinkStopped` instead of reconnecting.

The client is single-threaded and keeps no timer of its own. A caller that
holds a connection open between publishes sends ``ping()`` itself.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import socket
import ssl
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import urlsplit

from . import protocol

SUBPROTOCOL = "mqtt"
MQTT_PATH = "/v1/mqtt"
CONNECT_HEADER = "X-FieldLink-Connect"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONTINUATION, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA

# Close codes the ingest endpoint uses (edge/shared/src/mqtt.ts).
CLOSE_PROTOCOL = 4000
CLOSE_UNSUPPORTED = 4001
CLOSE_TOO_LARGE = 4002
CLOSE_NOT_AUTHORIZED = 4003
CLOSE_TAKEN_OVER = 4004
CLOSE_REVOKED = 4005

#: Close codes after which a device must not simply reconnect: every code the
#: application sends. 4000/4001/4003 are a client that needs fixing, 4002 a
#: batch that has to be made smaller, 4004 means another connection is now the
#: device (reconnecting would only take it back, and so on, for ever), 4005
#: that an operator disabled or deleted the device or changed its key. The
#: platform's own codes (1006, 1011, 1013, ...) are not here: after those a
#: device reconnects, with backoff.
STOP_CODES = frozenset(
    {
        CLOSE_PROTOCOL,
        CLOSE_UNSUPPORTED,
        CLOSE_TOO_LARGE,
        CLOSE_NOT_AUTHORIZED,
        CLOSE_TAKEN_OVER,
        CLOSE_REVOKED,
    }
)

#: Key-derivation label for the handshake signature. See ``connect_key``.
CONNECT_KEY_LABEL = b"fieldlink-mqtt-connect-v1"

#: The most that is ever read of the body of a refused handshake.
REFUSAL_BODY_LIMIT = 64 * 1024

MAX_REMAINING_LENGTH = 268_435_455
PINGREQ = b"\xc0\x00"
DISCONNECT = b"\xe0\x00"


class MqttWsError(Exception):
    """Something went wrong at ``stage``: url, tcp, tls, handshake, websocket, mqtt, timeout, closed."""

    def __init__(self, stage: str, message: str):
        super().__init__(f"{stage}: {message}")
        self.stage = stage
        self.message = message


class HandshakeRefused(MqttWsError):
    """The server answered the upgrade request with an ordinary HTTP response."""

    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        super().__init__("handshake", f"server answered HTTP {status} instead of upgrading")
        self.status = status
        self.headers = headers
        self.body = body

    def json(self) -> dict[str, Any]:
        try:
            parsed = json.loads(self.body)
        except ValueError:
            return {"_raw": self.body[:200].decode(errors="replace")}
        return parsed if isinstance(parsed, dict) else {"_raw": parsed}


class ConnectRefused(MqttWsError):
    """CONNACK carried a non-zero return code."""

    def __init__(self, return_code: int):
        super().__init__("mqtt", f"CONNECT refused with return code {return_code}")
        self.return_code = return_code


class ConnectionClosed(MqttWsError):
    """The WebSocket is closed. ``code`` 1006 means it ended without a close frame."""

    def __init__(self, code: int, reason: str):
        super().__init__("closed", f"connection closed with code {code}" + (f" ({reason})" if reason else ""))
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class Message:
    """A PUBLISH received from the server."""

    topic: str
    payload: bytes
    qos: int = 0
    retain: bool = False
    dup: bool = False

    def json(self) -> Any:
        return json.loads(self.payload)


# ---------------------------------------------------------------------------
# FieldLink's use of it: topics, URL and the signed handshake
# ---------------------------------------------------------------------------


class UplinkStopped(ConnectionClosed):
    """The server closed the connection with a code that means "do not reconnect"
    (``STOP_CODES``). Raised by :class:`MqttUplink` when that happens and on
    every call after it, until ``resume()``."""


def telemetry_topic(device_id: str) -> str:
    return f"fl/{device_id}/t"


def reply_topic(device_id: str) -> str:
    return f"fl/{device_id}/r"


def mqtt_url(ingest_url: str) -> str:
    """The MQTT endpoint that belongs to an ingest URL: https -> wss, http -> ws, path /v1/mqtt."""
    parts = urlsplit(ingest_url)
    scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}.get(parts.scheme)
    if scheme is None or not parts.netloc:
        raise ValueError(f"not an http(s) or ws(s) URL: {ingest_url!r}")
    return f"{scheme}://{parts.netloc}{parts.path.rstrip('/')}{MQTT_PATH}"


def connect_line(unix_seconds: int | None = None) -> str:
    return f"mqtt-connect {int(time.time()) if unix_seconds is None else int(unix_seconds)}"


def connect_key(device_secret_hex: str) -> str:
    """The key the handshake line is signed with: ``HMAC-SHA256(device_secret, label)``, as hex.

    Not the device secret: that signs HTTPS bodies, and a signature that is
    good for one purpose must not be good for the other."""
    return hmac.new(bytes.fromhex(device_secret_hex), CONNECT_KEY_LABEL, hashlib.sha256).hexdigest()


def handshake_headers(
    device_secret_hex: str, device_id: str, kid: str = "k1", unix_seconds: int | None = None
) -> dict[str, str]:
    """The two headers that authenticate the upgrade request."""
    line = connect_line(unix_seconds)
    return {
        "Authorization": protocol.auth_header(connect_key(device_secret_hex), device_id, kid, line),
        CONNECT_HEADER: line,
    }


def _resolve(host: str, port: int, deadline: float) -> list[tuple[Any, ...]]:
    """``getaddrinfo`` that gives up at ``deadline``. The resolver has no timeout
    of its own, so it runs in a thread that is abandoned if it is too slow."""
    box: dict[str, Any] = {}

    def lookup() -> None:
        try:
            box["found"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as e:
            box["error"] = e

    worker = threading.Thread(target=lookup, name="mqttws-resolve", daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if "found" in box:
        return list(box["found"])
    if "error" in box:
        raise MqttWsError("dns", f"cannot resolve {host}: {box['error']}") from box["error"]
    raise MqttWsError("timeout", f"no answer resolving {host} in time")


# ---------------------------------------------------------------------------
# MQTT packets (client to server)
# ---------------------------------------------------------------------------


def encode_remaining_length(n: int) -> bytes:
    if not 0 <= n <= MAX_REMAINING_LENGTH:
        raise ValueError(f"MQTT remaining length out of range: {n}")
    out = bytearray()
    while True:
        n, digit = divmod(n, 128)
        out.append(digit | 0x80 if n else digit)
        if not n:
            return bytes(out)


def _string(text: str) -> bytes:
    raw = text.encode()
    if len(raw) > 0xFFFF:
        raise ValueError("MQTT string longer than 65535 bytes")
    return struct.pack("!H", len(raw)) + raw


def _packet(first_byte: int, body: bytes) -> bytes:
    return bytes([first_byte]) + encode_remaining_length(len(body)) + body


def _packet_id(packet_id: int) -> bytes:
    if not 1 <= packet_id <= 0xFFFF:
        raise ValueError(f"MQTT packet identifier out of range: {packet_id}")
    return struct.pack("!H", packet_id)


def encode_connect(client_id: str, keep_alive: int = 60) -> bytes:
    """CONNECT, protocol level 4, clean session, no will, no username or password."""
    if not 0 <= keep_alive <= 0xFFFF:
        raise ValueError(f"keep-alive out of range: {keep_alive}")
    return _packet(
        0x10, _string("MQTT") + bytes([4, 0x02]) + struct.pack("!H", keep_alive) + _string(client_id)
    )


def encode_publish(
    topic: str, payload: bytes, *, qos: int = 1, packet_id: int | None = None, dup: bool = False
) -> bytes:
    if qos not in (0, 1):
        raise ValueError("only QoS 0 and 1 are supported")
    if qos == 1 and packet_id is None:
        raise ValueError("a QoS 1 PUBLISH needs a packet identifier")
    if not topic or "#" in topic or "+" in topic:
        raise ValueError(f"not a topic name: {topic!r}")
    first = 0x30 | (0x08 if dup and qos else 0) | (qos << 1)
    middle = _packet_id(packet_id) if qos == 1 and packet_id is not None else b""
    return _packet(first, _string(topic) + middle + bytes(payload))


def encode_puback(packet_id: int) -> bytes:
    return _packet(0x40, _packet_id(packet_id))


def encode_subscribe(packet_id: int, topic: str, qos: int = 0) -> bytes:
    if qos not in (0, 1):
        raise ValueError("only QoS 0 and 1 are supported")
    return _packet(0x82, _packet_id(packet_id) + _string(topic) + bytes([qos]))


# ---------------------------------------------------------------------------
# WebSocket frames (client to server)
# ---------------------------------------------------------------------------


def _mask(data: bytes, key: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return b""
    stream = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream, "big")).to_bytes(n, "big")


def encode_frame(
    opcode: int, payload: bytes = b"", *, fin: bool = True, mask_key: bytes | None = None
) -> bytes:
    """One client frame. A client masks every frame it sends (RFC 6455 section 5.3)."""
    key = os.urandom(4) if mask_key is None else mask_key
    if len(key) != 4:
        raise ValueError("a WebSocket masking key is 4 bytes")
    n = len(payload)
    head = bytearray([(0x80 if fin else 0) | opcode])
    if n < 126:
        head.append(0x80 | n)
    elif n < 65536:
        head.append(0x80 | 126)
        head += struct.pack("!H", n)
    else:
        head.append(0x80 | 127)
        head += struct.pack("!Q", n)
    return bytes(head) + key + _mask(payload, key)


def accept_key(key: str) -> str:
    """What the server must answer in Sec-WebSocket-Accept for this Sec-WebSocket-Key."""
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------


class MqttWsClient:
    """One MQTT-over-WebSocket connection. Not thread-safe; not reusable after close."""

    def __init__(
        self,
        url: str,
        *,
        timeout: float = 20.0,
        cafile: str | None = None,
        max_message_bytes: int = 1024 * 1024,
        max_frame_bytes: int | None = None,
    ):
        """``timeout`` bounds the opening handshake and, by default, each wait for
        an answer. ``cafile`` replaces the system trust store for wss://.
        ``max_frame_bytes`` splits outgoing messages into fragments of at most
        that many payload bytes; the default sends each MQTT packet in one frame."""
        parts = urlsplit(url)
        if parts.scheme not in ("ws", "wss") or not parts.hostname:
            raise ValueError(f"not a ws(s) URL: {url!r}")
        if max_frame_bytes is not None and max_frame_bytes < 1:
            raise ValueError("max_frame_bytes must be at least 1")
        self.url = url
        self.host = parts.hostname
        self.port = parts.port or (443 if parts.scheme == "wss" else 80)
        default_port = self.port == (443 if parts.scheme == "wss" else 80)
        host = f"[{self.host}]" if ":" in self.host else self.host
        self._host_header = host if default_port else f"{host}:{self.port}"
        self.path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        self.timeout = timeout
        self.max_message_bytes = max_message_bytes
        self.max_frame_bytes = max_frame_bytes
        self._ctx: ssl.SSLContext | None = None
        if parts.scheme == "wss":
            # create_default_context: CERT_REQUIRED and check_hostname on.
            self._ctx = ssl.create_default_context(cafile=cafile)
            self._ctx.set_alpn_protocols(["http/1.1"])

        self._sock: socket.socket | None = None
        self._buf = bytearray()  # bytes from the socket not yet parsed into frames
        self._mqtt = bytearray()  # binary message bytes not yet parsed into packets
        self._frag_op: int | None = None
        self._frag = bytearray()
        self._opened = False
        self._ws_open = False
        self._close_sent = False
        self._next_packet_id = 1
        self._connack: tuple[bool, int] | None = None
        self._acked: set[int] = set()
        self._subacks: dict[int, list[int]] = {}

        self.tls_version: str | None = None
        self.subprotocol: str | None = None
        #: PINGRESP packets received so far.
        self.pingresps = 0
        self.session_present = False
        #: (code, reason) once the connection has ended, however it ended.
        self.closed: tuple[int, str] | None = None
        #: PUBLISH packets received and not yet taken with ``next_message``.
        self.inbox: deque[Message] = deque()

    def __enter__(self) -> MqttWsClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- opening ----------------------------------------------------------------

    def open(self, headers: dict[str, str] | None = None) -> None:
        """Connect and upgrade to a WebSocket. Raises :class:`HandshakeRefused`
        when the server answers with anything other than 101."""
        if self._opened:
            raise MqttWsError("websocket", "this client has already been opened")
        extra = []
        for name, value in (headers or {}).items():
            if not name or ":" in name or any(c in name + value for c in "\r\n\0"):
                raise ValueError(f"header {name!r} cannot be sent")
            extra.append(f"{name}: {value}")
        self._opened = True
        # One deadline for everything up to the 101: name lookup, TCP, TLS and
        # the HTTP exchange share ``timeout`` rather than getting one each.
        deadline = time.monotonic() + self.timeout
        sock = self._dial(deadline)
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self._ctx is not None:
            try:
                sock.settimeout(max(0.001, deadline - time.monotonic()))
                secure = self._ctx.wrap_socket(sock, server_hostname=self.host)
            except TimeoutError:
                with contextlib.suppress(OSError):
                    sock.close()
                raise MqttWsError("timeout", "TLS handshake not finished in time") from None
            except (ssl.SSLError, OSError) as e:
                with contextlib.suppress(OSError):
                    sock.close()
                raise MqttWsError("tls", str(e)) from e
            self.tls_version = secure.version()
            sock = secure
        self._sock = sock

        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            f"GET {self.path} HTTP/1.1",
            f"Host: {self._host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
            f"Sec-WebSocket-Protocol: {SUBPROTOCOL}",
        ]
        lines += extra
        try:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            status, response = self._read_head(deadline)
            if status != 101:
                body = self._read_body(response, deadline)
                raise HandshakeRefused(status, response, body)
            if response.get("upgrade", "").lower() != "websocket":
                raise MqttWsError("handshake", "101 response without 'Upgrade: websocket'")
            if "upgrade" not in [t.strip().lower() for t in response.get("connection", "").split(",")]:
                raise MqttWsError("handshake", "101 response without 'Connection: Upgrade'")
            if response.get("sec-websocket-accept", "") != accept_key(key):
                raise MqttWsError("handshake", "Sec-WebSocket-Accept does not match the key that was sent")
            if response.get("sec-websocket-extensions"):
                raise MqttWsError("handshake", "server selected an extension that was not offered")
            chosen = response.get("sec-websocket-protocol")
            if chosen is not None and chosen != SUBPROTOCOL:
                raise MqttWsError("handshake", f"server selected subprotocol {chosen!r}, not {SUBPROTOCOL!r}")
        except (OSError, UnicodeError) as e:
            self._shutdown()
            raise MqttWsError("handshake", str(e)) from e
        except MqttWsError:
            self._shutdown()
            raise
        self.subprotocol = chosen
        self._ws_open = True

    def _dial(self, deadline: float) -> socket.socket:
        """A TCP connection to the first address that answers before ``deadline``."""
        last: OSError | None = None
        for family, kind, proto, _name, address in _resolve(self.host, self.port, deadline):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(remaining)
                sock.connect(address)
                return sock
            except OSError as e:
                last = e
                sock.close()
        if last is None or isinstance(last, TimeoutError):
            raise MqttWsError("timeout", f"no TCP connection to {self.host}:{self.port} in time") from last
        raise MqttWsError("tcp", f"cannot connect to {self.host}:{self.port}: {last}") from last

    def _read_head(self, deadline: float) -> tuple[int, dict[str, str]]:
        while b"\r\n\r\n" not in self._buf:
            if len(self._buf) > 16 * 1024:
                raise MqttWsError("handshake", "response header larger than 16 KiB")
            self._fill(deadline)
        end = self._buf.index(b"\r\n\r\n")
        head = bytes(self._buf[:end]).decode("latin-1")
        del self._buf[: end + 4]
        status_line, *rest = head.split("\r\n")
        fields = status_line.split(" ", 2)
        if len(fields) < 2 or not fields[0].startswith("HTTP/1.") or not fields[1].isdigit():
            raise MqttWsError("handshake", f"not an HTTP response: {status_line[:60]!r}")
        response: dict[str, str] = {}
        for line in rest:
            name, sep, value = line.partition(":")
            if not sep:
                raise MqttWsError("handshake", f"malformed response header: {line[:60]!r}")
            name = name.strip().lower()
            response[name] = f"{response[name]}, {value.strip()}" if name in response else value.strip()
        return int(fields[1]), response

    def _read_body(self, response: dict[str, str], deadline: float) -> bytes:
        """The body of a refusal, as far as it can be had. Never raises: the status is what matters.

        At most ``REFUSAL_BODY_LIMIT`` bytes are read from the connection for
        it, however the body is framed and whatever length it claims: the
        peer is one that has just refused us, and it does not get to decide
        how much memory that costs."""
        limit = REFUSAL_BODY_LIMIT
        buf = self._buf
        del buf[limit:]  # whatever came with the header counts too
        budget = limit - len(buf)

        def more() -> bool:
            """Read more, within the budget. False when the budget or the connection is exhausted."""
            nonlocal budget
            if budget <= 0:
                return False
            before = len(buf)
            try:
                self._fill(deadline, budget)
            except MqttWsError:
                return False
            budget -= len(buf) - before
            return True

        if "chunked" in response.get("transfer-encoding", "").lower():
            out = bytearray()
            while True:
                while b"\r\n" not in buf:
                    if not more():
                        return bytes(out)
                line_end = buf.index(b"\r\n")
                try:
                    size = int(bytes(buf[:line_end]).split(b";")[0].strip(), 16)
                except ValueError:
                    return bytes(out)
                del buf[: line_end + 2]
                if size <= 0:
                    return bytes(out)
                while len(buf) < size and more():
                    pass
                out += buf[:size]
                if len(buf) < size + 2:  # the chunk was cut short, by the limit or by the peer
                    while len(buf) < size + 2 and more():
                        pass
                    if len(buf) < size + 2:
                        return bytes(out)
                del buf[: size + 2]
        try:
            length = min(int(response["content-length"]), limit) if "content-length" in response else limit
        except ValueError:
            length = limit
        # With no length given the body runs to the end of the connection, or to the limit.
        while len(buf) < length and more():
            pass
        return bytes(buf[:length])

    # -- MQTT -------------------------------------------------------------------

    def connect(self, client_id: str, *, keep_alive: int = 60, timeout: float | None = None) -> None:
        """Send CONNECT and wait for CONNACK. Raises :class:`ConnectRefused` on a non-zero return code."""
        self._send_packet(encode_connect(client_id, keep_alive))
        self._until(lambda: self._connack is not None, timeout, "CONNACK")
        assert self._connack is not None
        self.session_present, code = self._connack
        if code != 0:
            raise ConnectRefused(code)

    def subscribe(self, topic: str, *, qos: int = 0, timeout: float | None = None) -> int:
        """Subscribe to one topic filter and return the QoS the server granted."""
        packet_id = self._take_packet_id()
        self._send_packet(encode_subscribe(packet_id, topic, qos))
        self._until(lambda: packet_id in self._subacks, timeout, "SUBACK")
        codes = self._subacks.pop(packet_id)
        if len(codes) != 1:
            self._fail(1002, f"SUBACK carries {len(codes)} return codes for one topic filter", stage="mqtt")
        if codes[0] == 0x80:
            raise MqttWsError("mqtt", f"subscription to {topic!r} refused")
        if codes[0] > qos:
            self._fail(1002, f"SUBACK grants QoS {codes[0]}, more than was asked for", stage="mqtt")
        return codes[0]

    def send_publish(
        self,
        topic: str,
        payload: bytes | str,
        *,
        qos: int = 1,
        dup: bool = False,
        packet_id: int | None = None,
    ) -> int | None:
        """Send a PUBLISH without waiting. Returns the packet identifier (None for QoS 0)."""
        raw = payload.encode() if isinstance(payload, str) else bytes(payload)
        if qos == 1 and packet_id is None:
            packet_id = self._take_packet_id()
        self._send_packet(encode_publish(topic, raw, qos=qos, packet_id=packet_id, dup=dup))
        return packet_id if qos == 1 else None

    def wait_puback(self, packet_id: int, timeout: float | None = None) -> None:
        self._until(lambda: packet_id in self._acked, timeout, f"PUBACK for packet {packet_id}")
        self._acked.discard(packet_id)

    def publish(self, topic: str, payload: bytes | str, *, timeout: float | None = None) -> int:
        """Publish at QoS 1 and return once the server has acknowledged it.

        Anything the server published in the meantime (the reply to this
        publish arrives just before its PUBACK) is waiting in ``inbox``."""
        packet_id = self.send_publish(topic, payload, qos=1)
        assert packet_id is not None
        self.wait_puback(packet_id, timeout)
        return packet_id

    def next_message(self, timeout: float | None = None) -> Message | None:
        """The next PUBLISH from the server, or None if none arrives in time."""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while not self.inbox:
            try:
                self._pump(deadline)
            except MqttWsError as e:
                if e.stage == "timeout":
                    return None
                raise
        return self.inbox.popleft()

    def ping(self, timeout: float | None = None) -> None:
        """PINGREQ, and wait for the PINGRESP."""
        before = self.pingresps
        self._send_packet(PINGREQ)
        self._until(lambda: self.pingresps > before, timeout, "PINGRESP")

    def disconnect(self, timeout: float | None = None) -> tuple[int, str]:
        """DISCONNECT, then see the connection closed. Returns the close (code, reason).

        A server that has read DISCONNECT closes the connection; this waits for
        that, so the code returned is the server's. If it does not come in
        time, the client closes from its own side."""
        self._send_packet(DISCONNECT)
        try:
            return self.wait_closed(timeout)
        except MqttWsError as e:
            if e.stage != "timeout":
                raise
        self.close()
        assert self.closed is not None
        return self.closed

    def wait_closed(self, timeout: float | None = None) -> tuple[int, str]:
        """Block until the server closes the connection; return (code, reason)."""
        if self.closed is None:
            deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
            try:
                while True:
                    self._pump(deadline)
            except ConnectionClosed:
                pass
        assert self.closed is not None
        return self.closed

    def close(self) -> None:
        """Close from this side (code 1000) if still open, and release the socket. Idempotent."""
        if self._sock is None:
            return
        if self._ws_open and self.closed is None:
            with contextlib.suppress(MqttWsError):
                self._send_close(1000, "")
                deadline = time.monotonic() + min(self.timeout, 1.0)
                while True:
                    self._read_message(deadline)
        self._shutdown()
        if self.closed is None:
            self.closed = (1006, "closed locally before the server answered")

    def abort(self) -> None:
        """Drop the connection with no DISCONNECT and no close frame, as a dead link would."""
        self._shutdown()
        if self.closed is None:
            self.closed = (1006, "dropped locally without a close frame")

    # -- MQTT, inbound ------------------------------------------------------------

    def _until(self, done: Callable[[], bool], timeout: float | None, what: str) -> None:
        wait = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + wait
        while not done():
            try:
                self._pump(deadline)
            except MqttWsError as e:
                if e.stage == "timeout":
                    raise MqttWsError("timeout", f"no {what} within {wait:g} s") from None
                raise

    def _take_packet_id(self) -> int:
        packet_id = self._next_packet_id
        self._next_packet_id = packet_id % 0xFFFF + 1
        return packet_id

    def _pump(self, deadline: float) -> None:
        """Read one MQTT packet from the server and act on it."""
        ptype, flags, body = self._read_packet(deadline)
        if ptype == 3:  # PUBLISH
            qos = (flags >> 1) & 0x03
            if qos == 3 or len(body) < 2:
                self._fail(1002, "malformed PUBLISH from the server", stage="mqtt")
            end = 2 + struct.unpack_from("!H", body)[0]
            if end + (2 if qos else 0) > len(body):
                self._fail(1002, "malformed PUBLISH from the server", stage="mqtt")
            try:
                topic = body[2:end].decode()
            except UnicodeDecodeError:
                self._fail(1002, "PUBLISH topic from the server is not UTF-8", stage="mqtt")
            packet_id = struct.unpack_from("!H", body, end)[0] if qos else None
            payload = body[end + 2 :] if qos else body[end:]
            if qos == 2:
                self._fail(1002, "server published at QoS 2, which this client does not speak", stage="mqtt")
            self.inbox.append(Message(topic, payload, qos, bool(flags & 0x01), bool(flags & 0x08)))
            if packet_id is not None:
                self._send_packet(encode_puback(packet_id))
        elif ptype == 2 and flags == 0 and len(body) == 2:  # CONNACK
            self._connack = (bool(body[0] & 0x01), body[1])
        elif ptype == 4 and flags == 0 and len(body) == 2:  # PUBACK
            self._acked.add(struct.unpack("!H", body)[0])
        elif ptype == 9 and flags == 0 and len(body) >= 3:  # SUBACK
            self._subacks[struct.unpack_from("!H", body)[0]] = list(body[2:])
        elif ptype == 13 and flags == 0 and not body:  # PINGRESP
            self.pingresps += 1
        else:
            self._fail(
                1002, f"unexpected MQTT packet from the server (type {ptype}, flags {flags})", stage="mqtt"
            )

    def _read_packet(self, deadline: float) -> tuple[int, int, bytes]:
        while True:
            packet = self._parse_packet()
            if packet is not None:
                return packet
            self._mqtt += self._read_message(deadline)

    def _parse_packet(self) -> tuple[int, int, bytes] | None:
        """One whole packet from the stream, or None if it has not all arrived. Consumes nothing until it has."""
        buf = self._mqtt
        remaining = 0
        i = 1
        while True:
            if i > 4:
                self._fail(1002, "malformed MQTT remaining length from the server", stage="mqtt")
            if len(buf) <= i:
                return None
            digit = buf[i]
            remaining |= (digit & 0x7F) << (7 * (i - 1))
            i += 1
            if not digit & 0x80:
                break
        if remaining > self.max_message_bytes:
            self._fail(1009, f"MQTT packet of {remaining} bytes from the server is too large", stage="mqtt")
        if len(buf) < i + remaining:
            return None
        first = buf[0]
        body = bytes(buf[i : i + remaining])
        del buf[: i + remaining]
        return first >> 4, first & 0x0F, body

    def _send_packet(self, data: bytes) -> None:
        if not self._ws_open or self.closed is not None or self._sock is None:
            if self.closed is not None:
                raise ConnectionClosed(*self.closed)
            raise MqttWsError("websocket", "the connection is not open")
        if self._close_sent:
            raise MqttWsError("websocket", "the connection is closing")
        step = self.max_frame_bytes
        if step is None or len(data) <= step:
            self._send_frame(OP_BINARY, data)
            return
        for start in range(0, len(data), step):
            self._send_frame(
                OP_BINARY if start == 0 else OP_CONTINUATION,
                data[start : start + step],
                fin=start + step >= len(data),
            )

    # -- WebSocket ----------------------------------------------------------------

    def _send_frame(
        self, opcode: int, payload: bytes = b"", *, fin: bool = True, best_effort: bool = False
    ) -> None:
        if self._sock is None:
            return
        try:
            self._sock.settimeout(self.timeout)
            self._sock.sendall(encode_frame(opcode, payload, fin=fin))
        except OSError as e:
            if not best_effort:
                self._lost(e)

    def _send_close(self, code: int, reason: str, *, best_effort: bool = False) -> None:
        if self._close_sent or self._sock is None:
            return
        self._close_sent = True
        self._send_frame(OP_CLOSE, struct.pack("!H", code) + reason.encode()[:123], best_effort=best_effort)

    def _lost(self, error: BaseException) -> NoReturn:
        """A write failed. The server may have said why before it hung up: prefer that to 'broken pipe'."""
        self._close_sent = True
        if self.closed is None:
            try:
                deadline = time.monotonic() + 0.2
                while True:
                    self._read_message(deadline)
            except ConnectionClosed:
                raise
            except MqttWsError:
                pass
            self._shutdown()
            self.closed = (1006, str(error))
        raise ConnectionClosed(*self.closed)

    def _fail(self, code: int, reason: str, *, stage: str = "websocket") -> NoReturn:
        """The server broke the protocol: tell it, drop the connection, raise."""
        if self.closed is None:
            self.closed = (code, reason)
        self._send_close(code, reason, best_effort=True)
        self._shutdown()
        raise MqttWsError(stage, reason)

    def _read_message(self, deadline: float) -> bytes:
        """The next complete binary message. Control frames are handled on the way."""
        while True:
            fin, opcode, payload = self._read_frame(deadline)
            if opcode == OP_PING:
                if not self._close_sent:
                    self._send_frame(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                if len(payload) == 1:
                    self._fail(1002, "close frame with a one-byte payload")
                code = struct.unpack_from("!H", payload)[0] if payload else 1005
                reason = payload[2:].decode(errors="replace")
                if self.closed is None:
                    self.closed = (code, reason)
                if not self._close_sent:
                    # Echo the code, as the close handshake asks. The server may be gone already.
                    self._close_sent = True
                    self._send_frame(OP_CLOSE, payload[:2], best_effort=True)
                self._shutdown()
                raise ConnectionClosed(*self.closed)
            if opcode == OP_CONTINUATION:
                if self._frag_op is None:
                    self._fail(1002, "continuation frame with no message in progress")
                self._frag += payload
            else:
                if self._frag_op is not None:
                    self._fail(1002, "new data frame inside a fragmented message")
                self._frag_op = opcode
                self._frag = bytearray(payload)
            if len(self._frag) > self.max_message_bytes:
                self._fail(1009, "message from the server is too large")
            if fin:
                op, data = self._frag_op, bytes(self._frag)
                self._frag_op = None
                self._frag = bytearray()
                if op != OP_BINARY:
                    self._fail(1003, "MQTT travels in binary WebSocket frames; the server sent text")
                return data

    def _read_frame(self, deadline: float) -> tuple[bool, int, bytes]:
        while True:
            frame = self._parse_frame()
            if frame is not None:
                return frame
            self._fill(deadline)

    def _parse_frame(self) -> tuple[bool, int, bytes] | None:
        """One whole frame from the buffer, or None if it has not all arrived. Consumes nothing until it has."""
        buf = self._buf
        if len(buf) < 2:
            return None
        fin = bool(buf[0] & 0x80)
        opcode = buf[0] & 0x0F
        n = buf[1] & 0x7F
        if buf[0] & 0x70:
            self._fail(1002, "frame with reserved bits set (no extension was negotiated)")
        if opcode not in (OP_CONTINUATION, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG):
            self._fail(1002, f"frame with unknown opcode {opcode:#x}")
        if buf[1] & 0x80:
            self._fail(1002, "masked frame from the server")
        if opcode >= 0x8 and (not fin or n > 125):
            self._fail(1002, "control frame that is fragmented or longer than 125 bytes")
        pos = 2
        if n == 126:
            if len(buf) < 4:
                return None
            n = struct.unpack_from("!H", buf, 2)[0]
            pos = 4
            if n < 126:
                self._fail(1002, "frame length not minimally encoded")
        elif n == 127:
            if len(buf) < 10:
                return None
            n = struct.unpack_from("!Q", buf, 2)[0]
            pos = 10
            if n < 65536 or n >> 63:
                self._fail(1002, "frame length not minimally encoded")
        if n > self.max_message_bytes:
            self._fail(1009, f"frame of {n} bytes from the server is too large")
        if len(buf) < pos + n:
            return None
        payload = bytes(buf[pos : pos + n])
        del buf[: pos + n]
        return fin, opcode, payload

    # -- bytes --------------------------------------------------------------------

    def _fill(self, deadline: float, at_most: int = 65536) -> None:
        """Read more bytes from the socket into the buffer, or raise."""
        if self._sock is None:
            if self.closed is not None:
                raise ConnectionClosed(*self.closed)
            raise MqttWsError("websocket", "the connection is not open")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MqttWsError("timeout", "nothing from the server in time")
        try:
            self._sock.settimeout(remaining)
            data = self._sock.recv(min(at_most, 65536))
        except TimeoutError:
            raise MqttWsError("timeout", "nothing from the server in time") from None
        except OSError as e:
            data = b""
            cause = str(e)
        else:
            cause = "the connection ended without a close frame"
        if data:
            self._buf += data
            return
        if not self._ws_open:
            raise MqttWsError("handshake", "the connection ended before the server answered")
        self._shutdown()
        if self.closed is None:
            self.closed = (1006, cause)
        raise ConnectionClosed(*self.closed)

    def _shutdown(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()


# ---------------------------------------------------------------------------
# The delivery rule, across reconnects
# ---------------------------------------------------------------------------


class MqttUplink:
    """A device's MQTT connection to the ingest endpoint, across reconnects.

    The server sends a PUBACK after it has written the readings, but the
    platform it runs on does not hold a socket frame until that write is
    committed the way it holds an HTTP response. If the server fails in
    between, the device holds an acknowledgement for readings that were not
    stored. The device cannot see that happen; what it can see is how the
    connection ended. So:

        after a connection that did not end with a clean close (DISCONNECT
        answered by close code 1000), the last acknowledged batch is published
        again, first, on the next connection.

    The backend recognises the repeat by sequence number and counts a
    duplicate, so the rule costs one batch of bytes per unclean reconnect.

    ``publish`` raises if the batch was not acknowledged; the caller keeps the
    batch and calls ``publish`` again, which reconnects. A batch that was never
    acknowledged is never the one this class repeats: that is still the
    caller's to resend.

    Not every ending is one to reconnect after. When the server closes with
    one of ``STOP_CODES`` (the client is wrong, the batch is too large, another
    connection has taken over as this device, or the device was disabled,
    deleted or re-keyed), the call raises :class:`UplinkStopped` and so does
    every call after it, without opening a connection: retrying would get the
    same answer, or fight the connection that replaced this one. ``stopped``
    holds the code and reason. ``resume()`` clears it, for a caller that has
    changed what was wrong. Every other ending (a dropped link, the platform's
    1006/1011/1013, a refused handshake) is left to the caller's backoff.

    The memory is in this object. A process that restarts has, by definition,
    not closed cleanly: pass the last batch it recorded as acknowledged as
    ``last_acked`` and it is published first.
    """

    def __init__(
        self,
        url: str,
        device_id: str,
        device_secret_hex: str,
        kid: str = "k1",
        *,
        timeout: float = 20.0,
        cafile: str | None = None,
        keep_alive: int = 60,
        last_acked: bytes | str | None = None,
    ):
        """``url`` is the ws(s):// endpoint; ``mqtt_url(ingest_url)`` derives it."""
        self.url = url
        self.device_id = device_id
        self.kid = kid
        self.timeout = timeout
        self.cafile = cafile
        self.keep_alive = keep_alive
        self._secret = device_secret_hex
        self._topic = telemetry_topic(device_id)
        self._replies = reply_topic(device_id)
        self._client: MqttWsClient | None = None
        #: The payload of the most recent publish the server acknowledged.
        self.last_acked: bytes | None = last_acked.encode() if isinstance(last_acked, str) else last_acked
        #: True while the last acknowledgement cannot be relied on.
        self.in_doubt = self.last_acked is not None
        #: How many times the rule above has fired.
        self.republished = 0
        #: How many connections have been opened.
        self.connections = 0
        #: What the server answered to the most recent re-publish.
        self.recovered: list[Message] = []
        #: (code, reason) of the most recent connection that ended.
        self.last_close: tuple[int, str] | None = None
        #: (code, reason) of the close that stopped this uplink, or None while it may connect.
        self.stopped: tuple[int, str] | None = None

    def __enter__(self) -> MqttUplink:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.closed is None

    def connect(self) -> bool:
        """Make sure there is a connection, and settle any doubt about the last one.

        Returns True if the last acknowledged batch was published again; the
        server's answer to it is then in ``recovered``."""
        if self._client is not None:
            if self._client.closed is None:
                return False
            self._ended(self._client)  # it ended while nobody was looking
        if self.stopped is not None:
            raise UplinkStopped(*self.stopped)
        client = MqttWsClient(self.url, timeout=self.timeout, cafile=self.cafile)
        try:
            client.open(handshake_headers(self._secret, self.device_id, self.kid))
            client.connect(self.device_id, keep_alive=self.keep_alive)
            client.subscribe(self._replies)
        except MqttWsError as e:
            client.abort()
            if client.closed is not None and client.closed[0] in STOP_CODES:
                # Refused while setting up (a client id or subscription the server will not have).
                self.last_close = self.stopped = client.closed
                raise UplinkStopped(*client.closed) from e
            raise
        self._client = client
        self.connections += 1
        if not self.in_doubt or self.last_acked is None:
            self.in_doubt = False
            return False
        self.recovered = self._send(self.last_acked)
        self.republished += 1
        self.in_doubt = False  # only now: a re-publish that was not acknowledged settles nothing
        return True

    def publish(self, payload: bytes | str) -> list[Message]:
        """Publish one batch at QoS 1; return the server's replies to it once it is acknowledged."""
        raw = payload.encode() if isinstance(payload, str) else bytes(payload)
        self.connect()
        replies = self._send(raw)
        self.last_acked = raw
        return replies

    def ping(self) -> None:
        self.connect()
        assert self._client is not None
        try:
            self._client.ping()
        except MqttWsError as e:
            self.abort()
            self._raise_if_stopped(e)
            raise

    def close(self) -> tuple[int, str] | None:
        """DISCONNECT and close. Returns the close (code, reason), or None if there was no connection."""
        client = self._client
        if client is None:
            return None
        if client.closed is None:
            try:
                client.disconnect()
            except MqttWsError:
                client.abort()
        self._ended(client)
        return self.last_close

    def abort(self) -> None:
        """Drop the connection without closing it. What a dead link does; the next connection re-publishes."""
        client = self._client
        if client is not None:
            client.abort()
            self._ended(client)

    def resume(self) -> None:
        """Allow connecting again after a stop. For a caller that has dealt with the reason."""
        self.stopped = None

    def _ended(self, client: MqttWsClient) -> None:
        self._client = None
        self.last_close = client.closed
        if client.closed is None or client.closed[0] != 1000:
            self.in_doubt = True
        if client.closed is not None and client.closed[0] in STOP_CODES:
            self.stopped = client.closed

    def _raise_if_stopped(self, cause: BaseException) -> None:
        if self.stopped is not None:
            raise UplinkStopped(*self.stopped) from cause

    def _send(self, raw: bytes) -> list[Message]:
        client = self._client
        assert client is not None
        try:
            client.publish(self._topic, raw)
        except MqttWsError as e:
            # Whatever went wrong, this connection is finished and it did not end cleanly.
            client.abort()
            self._ended(client)
            self.in_doubt = True
            self._raise_if_stopped(e)
            raise
        replies = [m for m in client.inbox if m.topic == self._replies]
        client.inbox.clear()
        return replies
