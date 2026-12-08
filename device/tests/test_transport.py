"""Transport against real sockets on loopback (plain HTTP and TLS with a throwaway certificate)."""

import socket
import ssl
import subprocess
import threading

import pytest

from fieldlink.transport import TransportError, Uplink


class Server:
    """A tiny scripted HTTP/1.1 server. Counts the bytes it receives and sends."""

    def __init__(self, tls_context=None, close_after=None, chunked=False):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.tls_context = tls_context
        self.close_after = close_after  # close the connection after this many requests, without saying so
        self.chunked = chunked
        self.connections = 0
        self.requests = []
        self.raw_in = 0
        self.raw_out = 0
        self._stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, raw):
        conn = raw
        try:
            if self.tls_context:
                conn = self.tls_context.wrap_socket(raw, server_side=True)
            served = 0
            buf = b""
            while True:
                while b"\r\n\r\n" not in buf:
                    data = conn.recv(65536)
                    if not data:
                        return
                    buf += data
                    self.raw_in += len(data)
                head, _, buf = buf.partition(b"\r\n\r\n")
                lines = head.decode().split("\r\n")
                headers = {k.lower(): v.strip() for k, v in (line.split(":", 1) for line in lines[1:])}
                length = int(headers.get("content-length", 0))
                while len(buf) < length:
                    data = conn.recv(65536)
                    buf += data
                    self.raw_in += len(data)
                body, buf = buf[:length], buf[length:]
                self.requests.append({"line": lines[0], "headers": headers, "body": body})
                payload = b'{"ok":true,"echo":%d}' % len(body)
                if self.chunked:
                    out = b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n"
                    out += (
                        b"%x\r\n%s\r\n" % (5, payload[:5])
                        + b"%x\r\n%s\r\n" % (len(payload) - 5, payload[5:])
                        + b"0\r\n\r\n"
                    )
                else:
                    out = b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n" % len(payload) + payload
                conn.sendall(out)
                self.raw_out += len(out)
                served += 1
                if headers.get("connection") == "close" or served == self.close_after:
                    return
        except OSError:
            pass
        finally:
            conn.close()

    def stop(self):
        self._stop = True
        self.sock.close()


@pytest.fixture
def server():
    s = Server()
    yield s
    s.stop()


def test_plain_http_counts_exactly_the_bytes_on_the_socket(server):
    up = Uplink(f"http://127.0.0.1:{server.port}", "fresh")
    res = up.post("/v1/telemetry", b'{"hello":1}', {"authorization": "TLM1 x"})
    assert res.status == 200 and res.body == b'{"ok":true,"echo":11}'
    # With no TLS in the way, the client's counters must equal what the server saw.
    assert res.wire_up == server.raw_in
    assert res.wire_down == server.raw_out
    assert res.body_up == 11 and res.wire_up > res.body_up
    request = server.requests[0]
    assert request["line"] == "POST /v1/telemetry HTTP/1.1"
    assert request["headers"]["authorization"] == "TLM1 x"
    assert request["headers"]["connection"] == "close"
    assert request["body"] == b'{"hello":1}'


def test_fresh_opens_a_connection_per_request_and_keepalive_reuses_one(server):
    fresh = Uplink(f"http://127.0.0.1:{server.port}", "fresh")
    for _ in range(3):
        assert fresh.post("/x", b"{}").new_connection is True
    assert server.connections == 3 and fresh.connections_opened == 3

    keep = Uplink(f"http://127.0.0.1:{server.port}", "keepalive")
    results = [keep.post("/x", b"{}") for _ in range(3)]
    keep.close()
    assert [r.new_connection for r in results] == [True, False, False]
    assert server.connections == 4
    assert keep.total_up == sum(r.wire_up for r in results)


def test_keepalive_recovers_when_the_connection_was_dropped_silently():
    server = Server(close_after=1)
    try:
        up = Uplink(f"http://127.0.0.1:{server.port}", "keepalive")
        first = up.post("/x", b'{"n":1}')
        second = up.post("/x", b'{"n":2}')  # the server hung up after the first response
        assert first.status == second.status == 200
        assert second.retried is True and second.new_connection is True
        assert [r["body"] for r in server.requests][-1] == b'{"n":2}'
    finally:
        server.stop()


def test_chunked_responses_are_decoded():
    server = Server(chunked=True)
    try:
        up = Uplink(f"http://127.0.0.1:{server.port}", "keepalive")
        assert up.post("/x", b"abc").body == b'{"ok":true,"echo":3}'
        assert up.post("/x", b"abcd").body == b'{"ok":true,"echo":4}'  # framing left the connection usable
        up.close()
    finally:
        server.stop()


def test_failures_name_the_stage():
    with pytest.raises(TransportError) as dns:
        Uplink("http://does-not-exist.invalid", "fresh", timeout=3).post("/x", b"{}")
    assert dns.value.stage == "dns"

    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    with pytest.raises(TransportError) as conn:
        Uplink(f"http://127.0.0.1:{port}", "fresh", timeout=3).post("/x", b"{}")
    assert conn.value.stage == "connect"


def test_rejects_bad_configuration():
    with pytest.raises(ValueError):
        Uplink("ftp://example.com")
    with pytest.raises(ValueError):
        Uplink("https://example.com", mode="pipelined")


@pytest.fixture(scope="module")
def tls_material(tmp_path_factory):
    folder = tmp_path_factory.mktemp("tls")
    cert, key = folder / "cert.pem", folder / "key.pem"
    try:
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        pytest.skip("openssl is not available to make a test certificate")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx, str(cert)


def test_tls_modes_differ_in_bytes_the_way_the_benchmark_assumes(tls_material):
    ctx, cafile = tls_material
    server = Server(tls_context=ctx)
    try:

        def run(mode):
            up = Uplink(f"https://localhost:{server.port}", mode, cafile=cafile)
            out = [up.post("/v1/telemetry", b'{"v":1}') for _ in range(3)]
            up.close()
            return out

        fresh, resume, keep = run("fresh"), run("resume"), run("keepalive")
        assert all(r.status == 200 and r.tls_version == "TLSv1.3" for r in fresh + resume + keep)

        assert [r.session_reused for r in fresh] == [False, False, False]
        assert [r.session_reused for r in resume] == [False, True, True]
        assert [r.new_connection for r in keep] == [True, False, False]

        # A resumed handshake skips the certificate, so the server sends less.
        assert resume[1].wire_down < fresh[1].wire_down
        # A reused connection has no handshake at all.
        assert keep[1].wire_total < resume[1].wire_total
        # Every request costs more on the wire than its body, in every mode.
        assert all(r.wire_up > r.body_up for r in fresh + resume + keep)
        assert fresh[0].t_tls_ms is not None and keep[1].t_tls_ms is None
    finally:
        server.stop()


def test_tls_certificate_is_verified(tls_material):
    ctx, _cafile = tls_material
    server = Server(tls_context=ctx)
    try:
        with pytest.raises(TransportError) as err:
            Uplink(f"https://localhost:{server.port}", "fresh").post(
                "/x", b"{}"
            )  # system trust store, self-signed cert
        assert err.value.stage == "tls"
    finally:
        server.stop()
