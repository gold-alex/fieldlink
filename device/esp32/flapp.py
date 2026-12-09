"""FieldLink on ESP32: the portable application layer.

Everything here runs under CPython as well as MicroPython 1.29 (covered by
device/tests/test_flapp.py), so the scheduling and wire decisions are tested
without hardware. main.py owns the board: it builds the ports (clock,
ticks/sleep, wifi, transport, sensor, log) and hands them to App. flcore
owns the outbox and the reply bookkeeping.

The logic moved here from main.py so tests can reach it: config loading and
validation, the request head, the streaming response parser (including
chunked bodies), and the agent scheduling:

- A reading is never timestamped before the clock is set: the sampler holds
  pre-sync readings in RAM and stamps them from ticks once NTP answers.
- The sequence epoch is assigned only from a synced clock, before the first
  held reading is numbered; an unset clock dates nothing.
- Joining Wi-Fi and syncing the clock do not wait for the outbox: a fresh
  board's first flush joins and syncs with nothing to send, so the sampler's
  held readings can be numbered and queued from then on.
- Nothing is sent unless the Wi-Fi gateway is the configured one (default
  172.20.10.1), this board's version of --require-cellular.
- A 200 only deletes readings when its parsed body accounts for them
  (flcore.classify_reply); anything else keeps the batch as transient.
"""

import json
import os

import flcore

CONFIG_PATH = "config.json"
WIFI_RETRY_S = 10
BLOCKED_RETRY_S = 5
# Readings sampled before the clock is first set wait in RAM. Each costs roughly 200 bytes of
# Python heap on the board (48 of them about 10 kB), and the heap has about 20 kB to spare once a
# TLS session is open, so the cap is what fits rather than what would be nice: eight minutes at a
# 10 s interval. They are in RAM only: a restart before the first clock sync loses them.
MAX_HELD = 48
MAX_HEAD_BYTES = 16 * 1024
MAX_REPLY_BYTES = 16 * 1024


class TransportError(Exception):
    def __init__(self, stage, message, errno=None):
        super().__init__(message)
        self.stage = stage
        self.errno = errno


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def _is_alnum(c):
    # MicroPython's str has no isalnum/isalpha/isdigit methods.
    return ("a" <= c <= "z") or ("A" <= c <= "Z") or ("0" <= c <= "9")


def _is_digits(s):
    return len(s) > 0 and all("0" <= c <= "9" for c in s)


def _is_device_id(s):
    if not isinstance(s, str) or not 1 <= len(s) <= 64:
        return False
    if not _is_alnum(s[0]):
        return False
    return all(_is_alnum(c) or c in "._-" for c in s)


def _is_kid(s):
    return isinstance(s, str) and 1 <= len(s) <= 8 and all(("0" <= c <= "9") or ("a" <= c <= "z") for c in s)


def _is_secret(s):
    return isinstance(s, str) and len(s) == 64 and all(("0" <= c <= "9") or ("a" <= c <= "f") for c in s)


def parse_url(url):
    """(tls, host, port, path); rejects anything but a plain http(s)://host[:port]/path."""
    if url.startswith("https://"):
        rest, tls, port = url[8:], True, 443
    elif url.startswith("http://"):
        rest, tls, port = url[7:], False, 80
    else:
        raise ValueError("ingest_url must start with https:// (or http:// with allow_insecure_http)")
    hostport, _, path = rest.partition("/")
    host, sep, port_s = hostport.partition(":")
    if not host:
        raise ValueError("ingest_url has no host")
    if sep and not _is_digits(port_s):
        raise ValueError("ingest_url has a bad port")
    return tls, host, int(port_s) if sep else port, "/" + path


def load_config(path=CONFIG_PATH):
    try:
        with open(path) as f:
            cfg = json.load(f)
    except OSError:
        raise ValueError(
            f"{path} not found: fill in config.example.json and copy it to the board as config.json"
        ) from None
    except ValueError as e:
        raise ValueError(f"{path} is not valid JSON: {e}") from None
    if not isinstance(cfg, dict):
        raise ValueError(f"{path} must contain one JSON object")
    for key in (
        "wifi_ssid",
        "wifi_password",
        "ingest_url",
        "device_id",
        "device_kid",
        "device_secret",
        "ca_file",
    ):
        if not cfg.get(key):
            raise ValueError(f"{path} is missing {key!r}")
    if not _is_device_id(cfg["device_id"]):
        raise ValueError("device_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    if not _is_kid(cfg["device_kid"]):
        raise ValueError("device_kid must match ^[a-z0-9]{1,8}$")
    if not _is_secret(cfg["device_secret"]):
        raise ValueError(
            "device_secret must be 64 lowercase hex characters as printed by `fieldlink provision`"
        )
    tls, host, port, path_ = parse_url(cfg["ingest_url"])
    insecure = bool(cfg.get("allow_insecure_http", False))
    if not tls and not insecure:
        raise ValueError(
            "ingest_url is plain http://: set allow_insecure_http true if this really is the local dev backend"
        )
    if tls:
        try:
            os.stat(cfg["ca_file"])
        except OSError:
            raise ValueError(
                f"ca_file {cfg['ca_file']} is not on the board: TLS verification for {host} needs that CA chain "
                "(README: how to obtain it)"
            ) from None
        if cfg.get("ca_fallback"):
            try:
                os.stat(cfg["ca_fallback"])
            except OSError:
                raise ValueError(
                    f"ca_fallback {cfg['ca_fallback']} is not on the board (remove the setting or copy the file)"
                ) from None
    cfg.setdefault("ca_fallback", "")
    cfg.setdefault("expected_gateway", "172.20.10.1")
    cfg.setdefault("interval_s", 30)
    cfg.setdefault("allow_insecure_http", False)
    cfg.setdefault("watchdog", False)
    if not flcore.MIN_INTERVAL_S <= float(cfg["interval_s"]) <= flcore.MAX_INTERVAL_S:
        raise ValueError(f"interval_s must be {flcore.MIN_INTERVAL_S:g}..{flcore.MAX_INTERVAL_S:g} seconds")
    cfg["_url"] = (tls, host, port, path_)
    return cfg


# ---------------------------------------------------------------------------
# HTTP/1.1 wire format. The head is read a byte at a time and returns the
# moment the CRLFCRLF lands: on MicroPython socket.read(n) blocks until n
# bytes arrive or the peer closes (no short reads), so a read(512) head loop
# pays the whole socket timeout against a server that does not close
# promptly -- and, worse, reads past the head into the body.
# ---------------------------------------------------------------------------


class CaChooser:
    """Which CA file the next TLS handshake trusts.

    On this board a handshake has only a few kB of system heap to spare, and how much it needs
    depends on the trust anchor: verifying up to a 4096-bit root costs two more RSA-4096 signature
    checks than stopping at the intermediate that issued the server's certificate. So ``ca_file``
    should be that intermediate (cheap, but the CA replaces intermediates when it likes) and
    ``ca_fallback`` the root (dear, but stable). After ``after`` consecutive verification failures
    the chooser moves to the other file and stays there until that one fails the same way, so a
    rotated intermediate costs a few retries rather than the uplink. Both files are trust anchors
    the operator chose; verification is never skipped.
    """

    def __init__(self, primary, fallback="", after=2):
        self.files = [primary] + ([fallback] if fallback and fallback != primary else [])
        self.after = after
        self.i = 0
        self.fails = 0

    def current(self):
        return self.files[self.i]

    def ok(self):
        self.fails = 0

    def failed(self):
        """Record one failed certificate check. Returns the file switched to, or None."""
        self.fails += 1
        if self.fails < self.after or len(self.files) < 2:
            return None
        self.fails = 0
        self.i = (self.i + 1) % len(self.files)
        return self.files[self.i]


# What a request costs the Python heap on the board, measured on the ESP32 (MicroPython v1.29.0):
# an open TLS session and its Python-side objects ~6.7 kB, and each reading in the batch ~400 B
# while the body is built and sent (a 20-reading batch: ~8 kB).
BATCH_HEAP_RESERVE = 10 * 1024
BATCH_HEAP_PER_READING = 400


def batch_limit_for(free_bytes):
    """How many readings the next request may carry, given how much of the Python heap is free
    without growing it. On the board a Python heap that has to grow takes its memory from the
    network stack and TLS, for good; a smaller request costs one more round trip instead."""
    return max(1, (free_bytes - BATCH_HEAP_RESERVE) // BATCH_HEAP_PER_READING)


class HeapGuard:
    """Decides when a board that keeps failing to send has to restart itself.

    A TLS handshake needs ``need`` bytes of system heap. If requests keep failing, and every one
    of them began with less than that free while nothing of ours was open, retrying cannot work:
    whatever holds the memory (the Python heap having grown again, a leak, fragmentation) gives
    it back only at a restart. The outbox, ``seq`` and ``epoch`` are in flash, so a restart loses
    nothing that was queued (readings still held in RAM for a first clock sync are lost, as at
    any restart). One request that began with enough memory, or one that got an
    answer, clears the count: a short dip (the Wi-Fi driver's receive buffers come from the same
    heap) is not a reason to restart. And never within ``min_uptime_s`` of the last start: a
    board that is short of memory from the moment it boots is not cured by booting again, and
    must not reset in a tight loop.
    """

    def __init__(self, need, after=3, min_uptime_s=120):
        self.need = need
        self.after = after
        self.min_uptime_s = min_uptime_s
        self.short = 0
        self._low = False

    def begin(self, free):
        """Before a request, with nothing of ours open: how much system heap is free."""
        self._low = free < self.need
        if not self._low:
            self.short = 0

    def ok(self):
        self.short = 0

    def failed(self, uptime_s):
        """A request failed once the connection was up. True means: restart now."""
        if not self._low:
            return False
        self.short += 1
        return self.short >= self.after and uptime_s >= self.min_uptime_s


def request_head(path, host, auth, body_len):
    """The exact request head. The body it announces is signed, so not one
    of these bytes may change between signing and sending."""
    return (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        "User-Agent: fieldlink-esp32/1.0\r\n"
        "Content-Type: application/json\r\n"
        f"Authorization: {auth}\r\n"
        f"Content-Length: {body_len}\r\n"
        "Connection: close\r\n\r\n"
    )


def parse_head(head):
    """(status, headers) from head bytes (without the final CRLFCRLF)."""
    lines = head.split(b"\r\n")
    try:
        status = int(lines[0].split(b" ", 2)[1])
    except (IndexError, ValueError) as e:
        raise OSError(f"unparseable status line {lines[0]!r}") from e
    headers = {}
    for raw in lines[1:]:
        if not raw:
            continue
        key, _, value = raw.partition(b":")
        headers[key.strip().lower().decode()] = value.strip().decode()
    return status, headers


def read_response(read_one, read_exact, head_cap=MAX_HEAD_BYTES, body_cap=MAX_REPLY_BYTES):
    """One HTTP/1.1 response -> (status, headers, body bytes).

    read_one() returns the next byte (b"" once the peer closes);
    read_exact(n) returns up to n bytes, short only when the peer closes.
    Content-Length bodies are read to their declared length, chunked bodies
    are decoded, and anything else is read to close (the request head asks
    the server to close). Caps cover the head and the decoded body.
    """
    status, headers = parse_head(_read_head(read_one, head_cap))
    if "chunked" in headers.get("transfer-encoding", "").lower():
        body = _read_chunked(read_one, read_exact, body_cap)
    elif "content-length" in headers:
        try:
            want = int(headers["content-length"])
        except ValueError as e:
            raise OSError(f"bad content-length {headers['content-length']!r}") from e
        if want < 0 or want > body_cap:
            raise OSError(f"response body exceeds {body_cap} bytes")
        body = _read_exact(read_exact, want)
    else:
        body = _read_to_close(read_one, body_cap)
    return status, headers, body


def _read_head(read_one, cap):
    buf = bytearray()
    while True:
        b = read_one()
        if not b:
            raise OSError("connection closed while reading headers")
        buf += b
        if len(buf) >= 4 and buf[-4:] == b"\r\n\r\n":
            return bytes(buf[:-4])
        if len(buf) > cap:
            raise OSError(f"response head exceeds {cap} bytes")


def _read_exact(read_exact, n):
    data = read_exact(n) if n else b""
    if len(data) != n:
        raise OSError(f"connection closed with {len(data)} of {n} body bytes")
    return data


def _read_to_close(read_one, cap):
    body = bytearray()
    while True:
        b = read_one()
        if not b:
            return bytes(body)
        body += b
        if len(body) > cap:
            raise OSError(f"response body exceeds {cap} bytes")


def _read_line(read_one, cap):
    buf = bytearray()
    while True:
        b = read_one()
        if not b:
            raise OSError("connection closed inside a chunked body")
        buf += b
        if len(buf) >= 2 and buf[-2:] == b"\r\n":
            return bytes(buf[:-2])
        if len(buf) > cap:
            raise OSError("chunked body line too long")


def _read_chunked(read_one, read_exact, cap):
    body = bytearray()
    while True:
        size_text = _read_line(read_one, cap)
        try:
            size = int(size_text.split(b";", 1)[0].strip(), 16)
        except ValueError as e:
            raise OSError(f"bad chunk size {size_text!r}") from e
        if size == 0:
            # Trailers (rarely any) end with one empty line.
            while _read_line(read_one, cap) != b"":
                pass
            return bytes(body)
        body += _read_exact(read_exact, size)
        if len(body) > cap:
            raise OSError(f"response body exceeds {cap} bytes")
        if _read_exact(read_exact, 2) != b"\r\n":
            raise OSError("chunk not followed by CRLF")


def parse_json_object(text):
    """The parsed reply body when it is a JSON object, else None. A 200
    whose body never made it intact (or is not JSON at all) must not be
    mistaken for an acknowledgement: flcore.classify_reply only deletes
    readings a parsed reply accounts for."""
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


# ---------------------------------------------------------------------------
# the agent
# ---------------------------------------------------------------------------


class _NullLock:
    """A no-op lock for single-threaded benches; the board passes a real
    _thread lock."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class App:
    """The agent loop with its ports injected. Ports:

    log(level, evt, fields)          one JSON object per line
    clock.synced / unix_s / unix_ms  unset until NTP; the flapp.Clock in main
    timer.now_ms/sleep_ms/add/diff   time.ticks_* on the board (wraparound-safe)
    wifi.ensure/path_ok/expected     association and the gateway guard
    sync_clock() -> truthy           sets clock.synced when NTP answers
    transport.post(body)             -> (status, headers, text, rtt_ms, wire_up)
    core                             flcore.Core over the board storage
    sensor.read() / describe()       the BME280
    """

    def __init__(
        self,
        cfg,
        log,
        clock,
        timer,
        wifi,
        sync_clock,
        transport,
        core,
        sensor,
        lock=None,
        start_thread=None,
        feed=None,
        py_free=None,
    ):
        self.cfg = cfg
        self.log = log
        self.clock = clock
        self.timer = timer
        self.wifi = wifi
        self.sync_clock = sync_clock
        self.transport = transport
        self.core = core
        self.sensor = sensor
        self._lock = lock or _NullLock()
        self._start_thread = start_thread
        self._feed = feed or (lambda: None)
        self._py_free = py_free  # () -> bytes of Python heap free without growing it; None = no limit
        self._held = []
        self._held_dropped = 0
        self.stats = {
            "samples": 0,
            "sample_errors": 0,
            "samples_missed": 0,
            "sent": 0,
            "requests": 0,
            "failures": 0,
        }
        self._stop = False
        self._error = None
        self._retry_at = None  # ticks deadline, or None
        self._blocked_logged = False

    def stop(self):
        self._stop = True

    # -- sampler thread ------------------------------------------------------------

    def _sampler(self):
        """Sample on the clock, on a thread of its own: a slow or backing-off
        send must neither shift the sampling schedule nor eat its readings."""
        interval = self._interval_ms()
        next_tick = self.timer.now_ms()  # first sample immediately, as the agent does
        try:
            while not self._stop:
                now = self.timer.now_ms()
                wait = self.timer.diff(next_tick, now)
                if wait > 0:
                    self.timer.sleep_ms(min(50, wait))
                    self._feed()
                    continue
                with self._lock:
                    self.sample()
                interval = self._interval_ms()  # a set_interval command may have landed
                next_tick = self.timer.add(next_tick, interval)
                late = self.timer.diff(self.timer.now_ms(), next_tick)
                if late >= 0:
                    # Running behind: no catch-up burst, but say how many slots went by.
                    missed = late // interval + 1
                    self.stats["samples_missed"] += missed
                    self.log("warn", "samples_missed", {"missed": missed})
                    next_tick = self.timer.add(self.timer.now_ms(), interval)
                self._feed()
                self.timer.sleep_ms(20)
        except Exception as e:
            # A dead sampler surfaces in run(): the device goes down and comes
            # back (main resets it), it never carries on sending nothing.
            self._error = e

    def _interval_ms(self):
        interval = self.core.get_interval(float(self.cfg["interval_s"]))
        return int(max(flcore.MIN_INTERVAL_S, min(flcore.MAX_INTERVAL_S, interval)) * 1000)

    def sample(self):
        """One reading. Before the clock is set the reading is held, not
        timestamped: a reading with an invented time is worse than a gap."""
        try:
            values = self.sensor.read()
        except Exception as e:
            self.stats["sample_errors"] += 1
            self.log("warn", "sample_failed", {"error": str(e)})
            return
        problem = flcore.value_error(values)
        if problem:
            self.stats["sample_errors"] += 1
            self.log("warn", "sample_invalid", {"error": problem})
            return
        if not self.clock.synced:
            if len(self._held) >= MAX_HELD:
                self._held.pop(0)
                self._held_dropped += 1
            self._held.append((self.timer.now_ms(), values))
            return
        self.stats["samples"] += 1
        self._enqueue(self.timer.now_ms(), values)

    def _enqueue(self, ticks_at_sample, values):
        ts = self.clock.unix_ms() - self.timer.diff(self.timer.now_ms(), ticks_at_sample)
        try:
            _vals, dropped_now = self.core.enqueue(ts, values)
        except ValueError as e:
            self.log("warn", "sample_invalid", {"error": str(e)})
            return
        if dropped_now:
            self.log("warn", "outbox_overflow", {"dropped_now": dropped_now, "dropped": self.core.dropped()})

    def _release_held(self):
        """Clock just synced: stamp held readings from ticks and queue them oldest first."""
        held, self._held = self._held, []
        for ticks0, values in held:
            self._enqueue(ticks0, values)
        self.log("info", "held_released", {"n": len(held), "dropped_earlier": self._held_dropped or None})

    # -- sending ------------------------------------------------------------

    def _defer(self, delay):
        self._retry_at = self.timer.add(self.timer.now_ms(), int((delay or 0) * 1000))

    def _deferred(self):
        return self._retry_at is not None and self.timer.diff(self._retry_at, self.timer.now_ms()) > 0

    def flush(self):
        """One batch attempt, as agent.flush: empty | waiting | blocked | sent | rejected | retry | auth.

        Wi-Fi and the clock come first, whatever the outbox holds: a fresh
        board has an empty outbox and still must join and sync, or the
        sampler holds every reading forever.
        """
        if not self.wifi.ensure():
            self._defer(WIFI_RETRY_S)
            return "blocked"
        if not self.clock.synced and self.sync_clock():
            # The epoch dates from the first synced clock, before the first
            # held reading is numbered -- never from an unset one, or a wiped
            # board comes back renumbering from 0 inside its old epoch and
            # every new reading is a silent duplicate at the backend.
            self.core.init_epoch(self.clock.unix_s())
            with self._lock:
                self._release_held()
        if not self.wifi.path_ok():
            if not self._blocked_logged:
                self.log(
                    "warn",
                    "path_blocked",
                    {
                        "expected_gateway": self.wifi.expected,
                        "note": "not sending: the Wi-Fi gateway is not the configured cellular router",
                    },
                )
                self._blocked_logged = True
            self._defer(BLOCKED_RETRY_S)
            return "blocked"
        if self._blocked_logged:
            self.log(
                "info", "path_ok", {"expected_gateway": self.wifi.expected, "pending": self.core.pending()}
            )
            self._blocked_logged = False
        if self._deferred():
            return "waiting"
        with self._lock:
            pending = self.core.pending()
        if pending == 0:
            return "empty"
        sent_ts = self.clock.unix_ms() if self.clock.synced else None
        limit = batch_limit_for(self._py_free()) if self._py_free is not None else None
        with self._lock:
            body, seqs, lines, acks, _latest = self.core.build_body(
                self.cfg["device_id"], sent_ts, max_readings=limit
            )
        if not body:
            return "empty"
        self.stats["requests"] += 1
        try:
            status, headers, text, rtt_ms, wire_up = self.transport.post(body)
        except TransportError as e:
            with self._lock:
                outcome, delay, events = self.core.on_reply(
                    0, None, seqs, lines, acks, transport_error=str(e), transport_stage=e.stage
                )
            self._after(events, {"stage": e.stage})
            self._defer(delay)
            return "retry"
        reply = parse_json_object(text)
        if isinstance(reply, dict):
            reply["retry_after"] = headers.get("retry-after")
        wire = {"status": status, "rtt_ms": rtt_ms, "wire_up": wire_up, "wire_down": len(text.encode())}
        with self._lock:
            outcome, delay, events = self.core.on_reply(
                status, reply, seqs, lines, acks, now_unix_s=self.clock.unix_s()
            )
        self._after(events, wire)
        self._defer(delay)
        return outcome

    def _after(self, events, wire):
        for level, evt, fields in events:
            if evt == "sent":
                self.stats["sent"] += fields.get("n") or 0
            elif evt == "send_failed":
                self.stats["failures"] += 1
            merged = dict(fields)
            merged.update(wire)
            self.log(level, evt, merged)

    # -- main loop ------------------------------------------------------------

    def run(self):
        cfg = self.cfg
        fields = {
            "device_id": cfg["device_id"],
            "sensor": self.sensor.describe(),
            "interval_s": self.core.get_interval(float(cfg["interval_s"])),
            "expected_gateway": self.wifi.expected,
            "tls": cfg["_url"][0],
        }
        fields.update(self.core.stats())
        self.log("info", "agent_start", fields)
        if cfg.get("allow_insecure_http") and not cfg["_url"][0]:
            self.log(
                "warn",
                "insecure_http",
                {
                    "ingest_url": cfg["ingest_url"],
                    "note": "plain HTTP with signature only; for local development, not for the cellular run",
                },
            )
        if self._start_thread is not None:
            self._start_thread(self._sampler, ())
        try:
            while not self._stop:
                if self._error is not None:
                    raise self._error  # a dead sampler takes the agent down, not silent sending
                outcome = "sent"
                while not self._stop and outcome in ("sent", "rejected"):
                    outcome = self.flush()
                    self._feed()
                # idle until the backoff runs out; the sampler keeps its own schedule
                nap = 300
                if self._deferred():
                    nap = min(nap, self.timer.diff(self._retry_at, self.timer.now_ms()))
                self.timer.sleep_ms(max(50, nap))
        except KeyboardInterrupt:
            pass
        finally:
            self._stop = True
            self.log("info", "agent_stop", self.stats)
