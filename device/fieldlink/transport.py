"""A small HTTPS client that knows exactly how many bytes it put on the wire.

Why not ``urllib`` or ``requests``: on a metered SIM the interesting number is
not the size of the JSON body, it is everything around it (the TLS handshake,
certificates, record framing, HTTP headers). This client drives TLS through
``ssl.MemoryBIO`` so every byte handed to, or read from, the TCP socket passes
through one counter. It also lets the caller choose how connections are used,
which is the variable the benchmark in ``BENCHMARK.md`` studies:

    fresh      new TCP connection and full TLS handshake for every request
    resume     new TCP connection per request, TLS session resumption
    keepalive  one connection held open and reused

What the counters include: TLS records in both directions (handshake, HTTP
request and response, alerts). What they do not: TCP/IP headers, ACKs,
retransmissions and DNS lookups, none of which user space can see. The mobile
network bills those too, so SIM-side usage is expected to be higher than these
counters; measuring that gap is part of the benchmark, not an error in it.

HTTP support is the minimum the ingest API needs: HTTP/1.1, Content-Length or
chunked responses, no redirects, no proxies, no compression.
"""

from __future__ import annotations

import contextlib
import socket
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

MODES = ("fresh", "resume", "keepalive")
USER_AGENT = "fieldlink/1"


class TransportError(Exception):
    """The request did not produce an HTTP response (DNS, TCP, TLS or timeout)."""

    def __init__(self, stage: str, message: str):
        super().__init__(f"{stage}: {message}")
        self.stage = stage


@dataclass
class Result:
    status: int
    headers: dict[str, str]
    body: bytes
    wire_up: int  # bytes written to the TCP socket for this request (incl. any handshake)
    wire_down: int  # bytes read from the TCP socket
    body_up: int  # request body bytes, for comparison with wire_up
    t_dns_ms: float | None  # None when no new connection was opened
    t_connect_ms: float | None
    t_tls_ms: float | None
    t_ttfb_ms: float  # request written -> first response byte
    t_total_ms: float  # everything, including connection setup
    new_connection: bool
    session_reused: bool  # TLS session resumption took place on this connection
    tls_version: str | None
    retried: bool = False  # a kept-alive connection had gone away; the request was re-sent on a new one

    @property
    def wire_total(self) -> int:
        return self.wire_up + self.wire_down


@dataclass
class _Conn:
    sock: socket.socket
    tls: ssl.SSLObject | None
    incoming: ssl.MemoryBIO | None
    outgoing: ssl.MemoryBIO | None
    up: int = 0
    down: int = 0
    buffer: bytearray = field(default_factory=bytearray)
    requests: int = 0

    # -- raw socket, counted ------------------------------------------------
    def _send_raw(self, data: bytes) -> None:
        if data:
            self.sock.sendall(data)
            self.up += len(data)

    def _recv_raw(self) -> bytes:
        data = self.sock.recv(65536)
        self.down += len(data)
        return data

    def _flush_tls(self) -> None:
        assert self.outgoing is not None
        self._send_raw(self.outgoing.read())

    # -- TLS ------------------------------------------------------------------
    def handshake(self) -> None:
        assert self.tls is not None and self.incoming is not None
        while True:
            try:
                self.tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                self._flush_tls()
                data = self._recv_raw()
                if not data:
                    raise TransportError("tls", "connection closed during handshake") from None
                self.incoming.write(data)
        self._flush_tls()

    # -- application data -------------------------------------------------------
    def send(self, data: bytes) -> None:
        if self.tls is None:
            self._send_raw(data)
            return
        view = memoryview(data)
        while view:
            written = self.tls.write(view)
            view = view[written:]
            self._flush_tls()

    def recv(self) -> bytes:
        """Next chunk of plaintext; b"" at end of stream."""
        if self.tls is None:
            return self._recv_raw()
        assert self.incoming is not None
        while True:
            try:
                return self.tls.read(65536)
            except ssl.SSLWantReadError:
                self._flush_tls()  # e.g. a key update the peer asked for
                data = self._recv_raw()
                if not data:
                    return b""
                self.incoming.write(data)
            except ssl.SSLZeroReturnError:
                return b""

    def close(self) -> None:
        with contextlib.suppress(Exception):
            if self.tls is not None:
                with contextlib.suppress(ssl.SSLError):
                    self.tls.unwrap()
                self._flush_tls()  # our close_notify: it is on the wire, so it is counted
        with contextlib.suppress(OSError):
            self.sock.close()


class Uplink:
    """Send requests to one origin using one connection strategy."""

    def __init__(
        self,
        base_url: str,
        mode: str = "keepalive",
        *,
        timeout: float = 20.0,
        cafile: str | None = None,
        tls_max_version: str | None = None,
    ):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"not an http(s) URL: {base_url!r}")
        self.scheme = parts.scheme
        self.host = parts.hostname
        self.port = parts.port or (443 if parts.scheme == "https" else 80)
        self.base_path = parts.path.rstrip("/")
        self.mode = mode
        self.timeout = timeout
        self._conn: _Conn | None = None
        self._session: ssl.SSLSession | None = None
        self._ctx: ssl.SSLContext | None = None
        if self.scheme == "https":
            self._ctx = ssl.create_default_context(cafile=cafile)
            self._ctx.set_alpn_protocols(["http/1.1"])
            if tls_max_version == "1.2":
                self._ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        # Lifetime totals, including connection teardown.
        self.total_up = 0
        self.total_down = 0
        self.connections_opened = 0

    # -- connection management ---------------------------------------------------
    def _open(self) -> tuple[_Conn, float, float, float | None]:
        t0 = time.perf_counter()
        try:
            infos = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        except OSError as e:
            raise TransportError("dns", str(e)) from e
        t_dns = (time.perf_counter() - t0) * 1000

        t1 = time.perf_counter()
        sock: socket.socket | None = None
        last: OSError | None = None
        for family, kind, proto, _name, addr in infos:
            try:
                sock = socket.socket(family, kind, proto)
                sock.settimeout(self.timeout)
                sock.connect(addr)
                break
            except OSError as e:
                last = e
                if sock is not None:
                    sock.close()
                sock = None
        if sock is None:
            raise TransportError("connect", str(last))
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        t_connect = (time.perf_counter() - t1) * 1000
        self.connections_opened += 1

        if self._ctx is None:
            return _Conn(sock, None, None, None), t_dns, t_connect, None

        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        session = self._session if self.mode == "resume" else None
        tls = self._ctx.wrap_bio(incoming, outgoing, server_hostname=self.host, session=session)
        conn = _Conn(sock, tls, incoming, outgoing)
        t2 = time.perf_counter()
        try:
            conn.handshake()
        except (OSError, ssl.SSLError) as e:
            self._account(conn)
            conn.close()
            raise TransportError("tls", str(e)) from e
        return conn, t_dns, t_connect, (time.perf_counter() - t2) * 1000

    def _account(self, conn: _Conn) -> None:
        self.total_up += conn.up
        self.total_down += conn.down
        conn.up = conn.down = 0

    def close(self) -> None:
        """Close any held connection. Its close_notify is added to the lifetime totals."""
        if self._conn is not None:
            self._conn.close()
            self._account(self._conn)
            self._conn = None

    # -- request -------------------------------------------------------------------
    def request(
        self, method: str, path: str, headers: dict[str, str] | None = None, body: bytes = b""
    ) -> Result:
        """Send one request. Raises TransportError if no HTTP response came back."""
        reuse = self.mode == "keepalive" and self._conn is not None
        try:
            return self._request_once(method, path, headers or {}, body, reuse)
        except TransportError as e:
            # A kept-alive connection that the server or a NAT silently dropped
            # fails on first use. That is not a failed request: retry once on a
            # new connection. POSTs are safe to repeat here because the backend
            # deduplicates on (device_id, epoch, seq).
            if not reuse or e.stage not in ("send", "recv"):
                raise
            result = self._request_once(method, path, headers or {}, body, False)
            result.retried = True
            return result

    def post(self, path: str, body: bytes, headers: dict[str, str] | None = None) -> Result:
        return self.request("POST", path, {"content-type": "application/json", **(headers or {})}, body)

    def _request_once(
        self, method: str, path: str, headers: dict[str, str], body: bytes, reuse: bool
    ) -> Result:
        t_start = time.perf_counter()
        t_dns = t_connect = t_tls = None
        if reuse:
            conn = self._conn
            assert conn is not None
        else:
            if self._conn is not None:
                self.close()
            conn, t_dns, t_connect, t_tls = self._open()
        up0, down0 = conn.up, conn.down
        if not reuse:
            up0 = down0 = 0  # the handshake belongs to this request

        keep = self.mode == "keepalive"
        head = [
            f"{method} {self.base_path}{path} HTTP/1.1",
            f"host: {self.host}" + ("" if self.port in (80, 443) else f":{self.port}"),
            f"user-agent: {USER_AGENT}",
            f"connection: {'keep-alive' if keep else 'close'}",
        ]
        if body or method in ("POST", "PUT", "PATCH"):
            head.append(f"content-length: {len(body)}")
        head.extend(f"{k}: {v}" for k, v in headers.items())
        payload = ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body

        try:
            conn.send(payload)
        except (OSError, ssl.SSLError) as e:
            self._drop(conn)
            raise TransportError("send", str(e)) from e
        t_sent = time.perf_counter()

        try:
            status, resp_headers, resp_body, t_first, server_closes = self._read_response(conn, method)
        except (OSError, ssl.SSLError) as e:
            self._drop(conn)
            raise TransportError("recv", str(e)) from e

        session_reused = bool(conn.tls and conn.tls.session_reused)
        tls_version = conn.tls.version() if conn.tls else None
        if conn.tls is not None and self.mode == "resume":
            # TLS 1.3 tickets arrive after the handshake, with the first response.
            self._session = conn.tls.session or self._session
        conn.requests += 1

        if keep and not server_closes:
            wire_up, wire_down = conn.up - up0, conn.down - down0
            self._conn = conn
        else:
            conn.close()  # sends close_notify; counted below
            wire_up, wire_down = conn.up - up0, conn.down - down0
            self._account(conn)
            self._conn = None

        return Result(
            status=status,
            headers=resp_headers,
            body=resp_body,
            wire_up=wire_up,
            wire_down=wire_down,
            body_up=len(body),
            t_dns_ms=t_dns,
            t_connect_ms=t_connect,
            t_tls_ms=t_tls,
            t_ttfb_ms=(t_first - t_sent) * 1000,
            t_total_ms=(time.perf_counter() - t_start) * 1000,
            new_connection=not reuse,
            session_reused=session_reused,
            tls_version=tls_version,
        )

    def _drop(self, conn: _Conn) -> None:
        with contextlib.suppress(OSError):
            conn.sock.close()
        self._account(conn)
        if self._conn is conn:
            self._conn = None

    @staticmethod
    def _read_response(conn: _Conn, method: str) -> tuple[int, dict[str, str], bytes, float, bool]:
        buf = conn.buffer
        t_first: float | None = None

        def fill() -> bool:
            nonlocal t_first
            data = conn.recv()
            if t_first is None:
                t_first = time.perf_counter()
            if not data:
                return False
            buf.extend(data)
            return True

        while True:
            while b"\r\n\r\n" not in buf:
                if not fill():
                    raise OSError("connection closed before response headers")
                if len(buf) > 65536 and b"\r\n\r\n" not in buf:
                    raise OSError("response headers too large")
            head, _, rest = bytes(buf).partition(b"\r\n\r\n")
            buf[:] = rest
            lines = head.decode("latin-1").split("\r\n")
            parts = lines[0].split(" ", 2)
            if len(parts) < 2 or not parts[1].isdigit():
                raise OSError(f"malformed status line: {lines[0]!r}")
            status = int(parts[1])
            headers: dict[str, str] = {}
            for line in lines[1:]:
                name, sep, value = line.partition(":")
                if sep:
                    headers[name.strip().lower()] = value.strip()
            if 100 <= status < 200:
                continue  # interim response; the real one follows
            break

        closes = headers.get("connection", "").lower() == "close" or parts[0] == "HTTP/1.0"
        if method == "HEAD" or status in (204, 304):
            body = b""
        elif "chunked" in headers.get("transfer-encoding", "").lower():
            body = bytearray()
            while True:
                while b"\r\n" not in buf:
                    if not fill():
                        raise OSError("connection closed inside chunked body")
                line, _, rest = bytes(buf).partition(b"\r\n")
                buf[:] = rest
                size = int(line.split(b";")[0].strip() or b"0", 16)
                while len(buf) < size + 2:
                    if not fill():
                        raise OSError("connection closed inside chunk")
                body.extend(buf[:size])
                del buf[: size + 2]
                if size == 0:
                    break
            body = bytes(body)
        elif "content-length" in headers:
            length = int(headers["content-length"])
            while len(buf) < length:
                if not fill():
                    raise OSError("connection closed before end of body")
            body = bytes(buf[:length])
            del buf[:length]
        else:
            while fill():
                pass
            body = bytes(buf)
            buf.clear()
            closes = True
        return status, headers, body, t_first if t_first is not None else time.perf_counter(), closes
