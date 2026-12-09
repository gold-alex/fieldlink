"""The ESP32 application layer (device/esp32/flapp.py), run under CPython:
scheduling, config, the HTTP/1.1 response parser. Every port is faked."""

import json

import flapp
import flcore
import pytest

CFG = {
    "device_id": "esp32-test",
    "interval_s": 5,
    "expected_gateway": "10.0.0.1",
    "allow_insecure_http": True,
    "_url": (False, "10.0.0.41", 28787, "/v1/telemetry"),
}

NOW = 1_765_200_000


class FakeStorage:
    def __init__(self):
        self.i = {}
        self.s = {}
        self.lines = []

    def get_i(self, key, default=None):
        return self.i.get(key, default)

    def set_i(self, key, value):
        self.i[key] = value

    def get_s(self, key):
        return self.s.get(key)

    def set_s(self, key, text):
        self.s[key] = text

    def append_line(self, line):
        self.lines.append(line)

    def iter_lines(self):
        return iter(list(self.lines))

    def count_lines(self):
        return len(self.lines)

    def drop_first(self, n):
        self.lines = self.lines[n:]

    def prepend_lines(self, lines):
        self.lines = list(lines) + self.lines


class FakeClock:
    def __init__(self):
        self.synced = False

    def sync(self):
        self.synced = True
        return True

    def unix_s(self):
        return NOW

    def unix_ms(self):
        return NOW * 1000


class FakeTimer:
    def __init__(self):
        self.t = 0

    def now_ms(self):
        return self.t

    def sleep_ms(self, ms):
        self.t += ms

    def add(self, a, b):
        return a + b

    def diff(self, a, b):
        return a - b

    def advance(self, ms):
        self.t += ms


class FakeWifi:
    def __init__(self):
        self.up = False
        self.gateway_ok = True
        self.expected = CFG["expected_gateway"]
        self.ensure_calls = 0

    def ensure(self):
        self.ensure_calls += 1
        self.up = True
        return True

    def path_ok(self):
        return self.up and self.gateway_ok


class FakeTransport:
    """Scripted replies; a reply of None models a socket-level failure."""

    def __init__(self, replies=()):
        self.replies = list(replies)
        self.bodies = []

    def post(self, body):
        self.bodies.append(body)
        if not self.replies:
            raise AssertionError("no scripted reply left")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply  # (status, headers, text, rtt_ms, wire_up)


class FakeSensor:
    def read(self):
        return {"temp_c": 21.5, "humidity_pct": 40.0, "pressure_hpa": 1000.0}

    def describe(self):
        return "fake sensor"


class FakeLog:
    def __init__(self):
        self.events = []

    def __call__(self, level, evt, fields=None):
        self.events.append((level, evt, fields or {}))

    def evt_names(self):
        return [evt for _level, evt, _fields in self.events]


def ok_reply(n, extra=None):
    reply = {"ok": True, "accepted": n, "duplicate": 0}
    if extra:
        reply.update(extra)
    return (200, {}, json.dumps(reply), 5, 300)


def make_app(replies=(), storage=None):
    log = FakeLog()
    clock = FakeClock()
    timer = FakeTimer()
    wifi = FakeWifi()
    core = flcore.Core(storage or FakeStorage(), rand=lambda: 0.5)
    app = flapp.App(
        CFG,
        log=log,
        clock=clock,
        timer=timer,
        wifi=wifi,
        sync_clock=clock.sync,
        transport=FakeTransport(replies),
        core=core,
        sensor=FakeSensor(),
    )
    app.log_, app.clock_, app.timer_, app.wifi_ = log, clock, timer, wifi
    return app


# ---------------------------------------------------------------------------
# D: a fresh board's empty outbox must not postpone Wi-Fi and NTP
# ---------------------------------------------------------------------------


def test_a_fresh_board_joins_and_syncs_with_an_empty_outbox_then_sends():
    app = make_app(replies=[ok_reply(1)])
    assert app.core.pending() == 0 and not app.clock.synced
    # flush no. 1: joins Wi-Fi and syncs the clock though there is nothing to send
    assert app.flush() == "empty"
    assert app.wifi_.ensure_calls == 1, "an empty outbox postponed the Wi-Fi join"
    assert app.clock.synced, "an empty outbox postponed NTP: held readings would wait forever"
    assert app.transport.bodies == []
    # E: the epoch was dated from the synced clock, on that first sync
    assert app.core.epoch == NOW
    # the sampler's tick after the sync is numbered and queued
    app.sample()
    assert app.core.pending() == 1
    assert app.flush() == "sent"
    body = json.loads(app.transport.bodies[0])
    assert body["epoch"] == NOW
    assert [r["seq"] for r in body["readings"]] == [0]
    assert body["readings"][0]["ts"] == NOW * 1000
    assert "sent" in app.log_.evt_names()


# ---------------------------------------------------------------------------
# E: nothing is numbered, and no epoch is set, before the clock is synced
# ---------------------------------------------------------------------------


def test_no_reading_is_numbered_and_no_epoch_is_set_before_the_clock_is_synced():
    app = make_app(replies=[ok_reply(2)])
    app.sample()
    app.sample()
    assert app.core.pending() == 0, "a reading was numbered with an unset clock"
    assert app.core.st.get_i("seq", 0) == 0, "a seq was burned before the clock was set"
    assert app.core.epoch == 0, "the epoch was dated from an unset clock"
    assert len(app._held) == 2
    # the flush joins, syncs, and only then releases the held readings
    assert app.flush() == "sent"
    body = json.loads(app.transport.bodies[0])
    assert [r["seq"] for r in body["readings"]] == [0, 1]
    assert app.core.epoch == NOW


def test_held_readings_are_stamped_from_ticks_once_the_clock_is_set():
    app = make_app(replies=[ok_reply(2)])
    app.sample()
    app.timer_.advance(4000)
    app.sample()
    assert app.core.pending() == 0
    app.flush()
    body = json.loads(app.transport.bodies[0])
    # each reading carried its own sample instant through the hold
    assert [r["ts"] for r in body["readings"]] == [NOW * 1000 - 4000, NOW * 1000]
    assert app.core.epoch == NOW
    assert len(app._held) == 0


def test_the_hold_is_bounded_and_drops_the_oldest_first():
    n = flapp.MAX_HELD + 3
    app = make_app(replies=[ok_reply(20)])
    for i in range(n):
        app.sample()
        if i < n - 1:
            app.timer_.advance(1000)
    # The board has about 14 kB of Python heap to spare; an unbounded hold would take the
    # memory TLS needs, so the cap is part of the memory plan, not a convenience.
    assert flapp.MAX_HELD <= 64
    assert len(app._held) == flapp.MAX_HELD
    assert app._held_dropped == 3
    assert app.flush() == "sent"
    body = json.loads(app.transport.bodies[0])
    # the three oldest went; what is sent first is the fourth sample, with its own time
    assert body["readings"][0]["ts"] == NOW * 1000 - (n - 1 - 3) * 1000
    seqs = [r["seq"] for r in body["readings"]]
    assert seqs == list(range(len(seqs))), "numbering starts at the oldest reading kept"


# ---------------------------------------------------------------------------
# the gateway guard
# ---------------------------------------------------------------------------


def test_the_gateway_guard_blocks_and_later_releases():
    app = make_app(replies=[ok_reply(1)])
    app.clock.synced = True
    app.core.init_epoch(app.clock.unix_s())
    app.sample()
    app.wifi_.gateway_ok = False
    assert app.flush() == "blocked"
    assert app.flush() == "blocked"
    assert app.log_.evt_names().count("path_blocked") == 1, "path_blocked must log once, not per attempt"
    assert app.transport.bodies == [], "a request left the board over the wrong gateway"
    assert app.core.pending() == 1
    app.wifi_.gateway_ok = True
    app.timer_.advance(6000)  # past the blocked backoff
    assert app.flush() == "sent"
    assert app.log_.evt_names().count("path_ok") == 1
    assert app.core.pending() == 0


# ---------------------------------------------------------------------------
# the response parser, fed one byte at a time (MicroPython read(1) shape)
# ---------------------------------------------------------------------------


class ByteFeeder:
    """read_one/read_exact over a byte string, one byte at a time."""

    def __init__(self, data):
        self._data = data
        self._pos = 0

    def read_one(self):
        if self._pos >= len(self._data):
            return b""
        byte = self._data[self._pos : self._pos + 1]
        self._pos += 1
        return byte

    def read_exact(self, n):
        chunk = self._data[self._pos : self._pos + n]
        self._pos += len(chunk)
        return chunk


def parse(data):
    feeder = ByteFeeder(data)
    return flapp.read_response(feeder.read_one, feeder.read_exact)


def test_response_parser_with_content_length():
    payload = b'{"ok":true,"accepted":2,"duplicate":0}'
    data = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
        + str(len(payload)).encode()
        + b"\r\n\r\n"
        + payload
    )
    status, headers, body = parse(data)
    assert status == 200 and headers["content-type"] == "application/json"
    assert body == payload, "the head reader ate body bytes"


def test_response_parser_without_content_length_reads_to_close():
    payload = b'{"ok":true,"accepted":1,"duplicate":0}'
    status, _headers, body = parse(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + payload)
    assert status == 200 and body == payload


def test_response_parser_decodes_chunked():
    data = (
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"5\r\nhello\r\n"
        b"6; ignored-extension\r\n world\r\n"
        b"0\r\n"
        b"X-Trailer: also-ignored\r\n"
        b"\r\n"
    )
    status, headers, body = parse(data)
    assert status == 200 and headers["transfer-encoding"] == "chunked"
    assert body == b"hello world"


def test_response_parser_head_over_the_cap():
    with pytest.raises(OSError, match="head exceeds"):
        parse(b"HTTP/1.1 200 OK\r\nX-Pad: " + b"x" * (flapp.MAX_HEAD_BYTES + 10))


def test_response_parser_body_cut_short_is_an_error():
    with pytest.raises(OSError, match="closed with"):
        parse(b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\n" + b'{"ok":true')


def test_request_head_is_the_signed_shape():
    head = flapp.request_head("/v1/telemetry", "ingest.example", "TLM1 d:k:sig", 42)
    assert head.startswith("POST /v1/telemetry HTTP/1.1\r\nHost: ingest.example\r\n")
    assert "Authorization: TLM1 d:k:sig\r\n" in head
    assert head.endswith("Content-Length: 42\r\nConnection: close\r\n\r\n")


# ---------------------------------------------------------------------------
# H: a 200 whose reply accounts for nothing deletes nothing
# ---------------------------------------------------------------------------


def test_a_200_that_is_not_a_json_object_keeps_every_reading():
    app = make_app(replies=[(200, {}, "OK", 5, 100)])
    app.clock.synced = True
    app.core.init_epoch(app.clock.unix_s())
    app.sample()
    assert app.flush() == "retry"
    assert app.core.pending() == 1, "a 200 with an unreadable body deleted readings"
    assert any(evt == "send_failed" and f.get("status") == 200 for _l, evt, f in app.log_.events)


def test_a_200_json_without_accounting_counts_keeps_every_reading():
    app = make_app(replies=[(200, {}, '{"ok":true}', 5, 100)])
    app.clock.synced = True
    app.core.init_epoch(app.clock.unix_s())
    app.sample()
    assert app.flush() == "retry"
    assert app.core.pending() == 1, "a 200 that accounts for nothing deleted readings"


def test_a_chunked_body_reply_shapes_like_a_normal_200():
    # through the app the body arrives as text already; the chunked decoding
    # is covered byte-wise above. Here: the canonical 200 settles the batch.
    app = make_app(replies=[ok_reply(1)])
    app.clock.synced = True
    app.core.init_epoch(app.clock.unix_s())
    app.sample()
    assert app.flush() == "sent"
    assert app.core.pending() == 0


def test_a_transport_failure_backs_off_and_keeps():
    app = make_app(replies=[flapp.TransportError("connect", "dead zone")])
    app.clock.synced = True
    app.core.init_epoch(app.clock.unix_s())
    app.sample()
    assert app.flush() == "retry"
    assert app.core.pending() == 1
    assert "send_failed" in app.log_.evt_names()


# ---------------------------------------------------------------------------
# config validation (moved from main.py)
# ---------------------------------------------------------------------------


def test_parse_url():
    assert flapp.parse_url("https://ingest.example/v1/telemetry") == (
        True,
        "ingest.example",
        443,
        "/v1/telemetry",
    )
    assert flapp.parse_url("http://10.0.0.41:28787/v1/telemetry") == (
        False,
        "10.0.0.41",
        28787,
        "/v1/telemetry",
    )
    with pytest.raises(ValueError, match="bad port"):
        flapp.parse_url("http://host:nope/x")
    with pytest.raises(ValueError, match="must start with"):
        flapp.parse_url("ftp://host/x")


def test_load_config_rejects_plain_http_without_the_flag(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "wifi_ssid": "s",
                "wifi_password": "p",
                "ingest_url": "http://10.0.0.41:28787/v1/telemetry",
                "device_id": "esp32-01",
                "device_kid": "k1",
                "device_secret": "ab" * 32,
                "ca_file": "ca.pem",
            }
        )
    )
    with pytest.raises(ValueError, match="allow_insecure_http"):
        flapp.load_config(str(path))


def _tls_config(tmp_path, **extra):
    cfg = {
        "wifi_ssid": "s",
        "wifi_password": "p",
        "ingest_url": "https://ingest.example/v1/telemetry",
        "device_id": "esp32-01",
        "device_kid": "k1",
        "device_secret": "ab" * 32,
        "ca_file": str(tmp_path / "ca-issuer.pem"),
    }
    cfg.update(extra)
    (tmp_path / "ca-issuer.pem").write_text("issuer")
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    return str(path)


def test_load_config_ca_fallback_is_optional_and_must_exist_when_named(tmp_path):
    assert flapp.load_config(_tls_config(tmp_path))["ca_fallback"] == ""
    with pytest.raises(ValueError, match=r"ca_fallback .* is not on the board"):
        flapp.load_config(_tls_config(tmp_path, ca_fallback=str(tmp_path / "ca.pem")))
    (tmp_path / "ca.pem").write_text("root")
    cfg = flapp.load_config(_tls_config(tmp_path, ca_fallback=str(tmp_path / "ca.pem")))
    assert cfg["ca_fallback"].endswith("ca.pem")


def test_batch_limit_follows_the_python_heap_that_is_free():
    # Measured on the board: ~10 kB for the session and the request, ~400 B per reading.
    assert flapp.batch_limit_for(24_000) >= 20  # the usual case: a full batch
    assert flapp.batch_limit_for(14_240) == 10
    assert flapp.batch_limit_for(10_240 + 400) == 1
    assert flapp.batch_limit_for(10_240) == 1  # never below one reading
    assert flapp.batch_limit_for(0) == 1
    assert flapp.batch_limit_for(-5_000) == 1


def _app_with_backlog(n, free):
    app = make_app(replies=[ok_reply(20)] * 8)
    app._py_free = lambda: free[0]
    for _ in range(n):
        app.sample()
        app.timer_.advance(1000)
    return app


def test_a_batch_is_cut_to_what_the_python_heap_can_hold_without_growing():
    # Seen on the board: a 20-reading request made the Python heap grow into the memory TLS
    # and the network stack need, and nothing could be sent after that.
    free = [14_240]
    app = _app_with_backlog(30, free)
    assert app.flush() == "sent"
    first = json.loads(app.transport.bodies[-1])["readings"]
    assert len(first) == 10
    free[0] = 2_000  # almost nothing left: still one reading, the oldest
    assert app.flush() == "sent"
    second = json.loads(app.transport.bodies[-1])["readings"]
    assert len(second) == 1 and second[0]["seq"] == first[-1]["seq"] + 1
    free[0] = 60_000  # memory back: full batches again (the core's own maximum applies)
    assert app.flush() == "sent"
    third = json.loads(app.transport.bodies[-1])["readings"]
    assert len(third) == 19 and third[0]["seq"] == second[0]["seq"] + 1
    assert app.core.pending() == 0


def test_a_request_that_fails_with_the_connection_up_makes_the_next_one_smaller():
    # The stage has to travel from the transport's error, through flush, to the core.
    app = make_app(replies=[flapp.TransportError("io", "[Errno 116] ETIMEDOUT"), ok_reply(15)])
    for _ in range(30):
        app.sample()
        app.timer_.advance(1000)
    assert app.flush() == "retry"
    assert len(json.loads(app.transport.bodies[-1])["readings"]) == 30
    failed = [f for _lvl, evt, f in app.log_.events if evt == "send_failed"]
    assert failed[-1]["stage"] == "io" and failed[-1]["next_batch_max"] == 15
    app.timer_.advance(60_000)
    assert app.flush() == "sent"
    assert len(json.loads(app.transport.bodies[-1])["readings"]) == 15


def test_a_failure_before_the_connection_is_up_leaves_the_batch_size_alone():
    app = make_app(replies=[flapp.TransportError("tls", "handshake failed"), ok_reply(30)])
    for _ in range(30):
        app.sample()
        app.timer_.advance(1000)
    assert app.flush() == "retry"
    app.timer_.advance(60_000)
    assert app.flush() == "sent"
    assert len(json.loads(app.transport.bodies[-1])["readings"]) == 30


def test_without_a_memory_probe_batches_are_not_limited():
    app = make_app(replies=[ok_reply(20)] * 2)
    for _ in range(30):
        app.sample()
        app.timer_.advance(1000)
    assert app.flush() == "sent"
    assert len(json.loads(app.transport.bodies[-1])["readings"]) == 30


def test_heap_guard_restarts_only_when_every_failing_request_began_short_of_memory():
    g = flapp.HeapGuard(need=40_000, after=3)
    # Failures with enough memory at the start are the network's business, however many.
    for _ in range(10):
        g.begin(60_000)
        assert g.failed(600) is False
    # Short of memory three requests running, each failing: restart on the third.
    g.begin(20_000)
    assert g.failed(600) is False
    g.begin(20_000)
    assert g.failed(600) is False
    g.begin(20_000)
    assert g.failed(600) is True


def test_heap_guard_does_not_restart_a_board_that_has_only_just_started():
    g = flapp.HeapGuard(need=40_000, after=3, min_uptime_s=120)
    for uptime in (20, 40, 60, 119):
        g.begin(20_000)
        assert g.failed(uptime) is False  # short and failing, but a restart was just tried
    g.begin(20_000)
    assert g.failed(120) is True


def test_heap_guard_count_is_cleared_by_an_answer_or_by_memory_coming_back():
    g = flapp.HeapGuard(need=40_000, after=3)
    g.begin(20_000)
    g.failed(600)
    g.begin(20_000)
    g.failed(600)
    g.begin(20_000)
    g.ok()  # short of memory, but the request got its answer
    g.begin(20_000)
    assert g.failed(600) is False
    g.begin(20_000)
    assert g.failed(600) is False
    g.begin(45_000)  # a dip that passed: the count starts again
    assert g.failed(600) is False
    g.begin(20_000)
    assert g.failed(600) is False
    g.begin(20_000)
    assert g.failed(600) is False
    g.begin(39_999)
    assert g.failed(600) is True


def test_ca_chooser_moves_to_the_other_file_only_after_consecutive_failures():
    ca = flapp.CaChooser("issuer.pem", "root.pem")
    assert ca.current() == "issuer.pem"
    # One failed check is the kind this board produces by itself now and then: stay put.
    assert ca.failed() is None and ca.current() == "issuer.pem"
    ca.ok()
    assert ca.failed() is None  # the count started again after the success
    assert ca.failed() == "root.pem" and ca.current() == "root.pem"
    # It stays on the fallback through successes and single failures...
    ca.ok()
    assert ca.failed() is None and ca.current() == "root.pem"
    # ...and goes back only when the fallback fails the same way (the root was replaced instead).
    assert ca.failed() == "issuer.pem" and ca.current() == "issuer.pem"


def test_ca_chooser_with_one_file_never_switches():
    for ca in (flapp.CaChooser("ca.pem"), flapp.CaChooser("ca.pem", "ca.pem"), flapp.CaChooser("ca.pem", "")):
        for _ in range(5):
            assert ca.failed() is None
        assert ca.current() == "ca.pem"
