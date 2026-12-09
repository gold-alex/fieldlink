"""FieldLink on ESP32: board wiring only.

Pure logic lives in flcore (outbox, reply bookkeeping) and flapp (config,
HTTP/1.1 parsing, scheduling); this module owns what only the board knows:
the NTP-synchronized wall clock, Wi-Fi association, the TLS-verified socket,
the sampler thread, and what happens when everything else fails. A field
device has no operator: any unexpected exception logs one `fatal` line,
waits a few seconds, and resets the board. KeyboardInterrupt still stops it
cleanly (that is how mpremote takes control).
"""

import json
import sys
import time

import bme280
import flapp
import flcore
import storage

CONFIG_PATH = "config.json"
I2C_ID, I2C_SCL, I2C_SDA, I2C_FREQ = 0, 22, 21, 100000
BME280_ADDRESS = 0x77
WIFI_JOIN_TIMEOUT_MS = 25000
NTP_ATTEMPTS = 5
HTTP_TIMEOUT_S = 20


# ---------------------------------------------------------------------------
# log: one JSON object per line, event names shared with the CPython agent
# ---------------------------------------------------------------------------


class Logger:
    """One JSON object per line. time.gmtime() on this port takes seconds
    from the port epoch (2000-01-01), which is what time.time() returns --
    adding the port offset again is how log lines end up 30 years ahead."""

    def __init__(self):
        import _thread

        self._lock = _thread.allocate_lock()

    def __call__(self, level, evt, fields=None):
        t = time.gmtime(time.time())
        ts = f"{t[0]:04d}-{t[1]:02d}-{t[2]:02d}T{t[3]:02d}:{t[4]:02d}:{t[5]:02d}Z"
        record = {"ts": ts, "level": level, "component": "device", "evt": evt}
        for k, v in (fields or {}).items():
            if v is not None:
                record[k] = v
        try:
            line = json.dumps(record)
        except (TypeError, ValueError):
            line = f'{{"ts":"{ts}","level":"error","component":"device","evt":"log_encode_error"}}'
        with self._lock:
            print(line)


# ---------------------------------------------------------------------------
# clock and timer ports
# ---------------------------------------------------------------------------


class Clock:
    """Set once NTP has answered; before that, synced is False and the
    sampler holds readings instead of timestamping them."""

    def __init__(self, epoch_offset_s):
        self.off = epoch_offset_s
        self.synced = False

    def unix_s(self):
        return flcore.unix_s(time.time(), self.off)

    def unix_ms(self):
        return flcore.unix_ms(time.time(), self.off)


class Timer:
    """time.ticks_* with their wraparound semantics; plain subtraction would
    break the agent every ~12 days of uptime on this port."""

    def now_ms(self):
        return time.ticks_ms()

    def sleep_ms(self, ms):
        time.sleep_ms(ms)

    def add(self, a, b):
        return time.ticks_add(a, b)

    def diff(self, a, b):
        return time.ticks_diff(a, b)


def sync_clock(clock, log):
    import ntptime

    for attempt in range(1, NTP_ATTEMPTS + 1):
        try:
            ntptime.settime()
            clock.synced = True
            log("info", "ntp_synced", {"unix_s": clock.unix_s(), "attempt": attempt})
            return True
        except OSError as e:
            log("warn", "ntp_failed", {"error": str(e), "attempt": attempt})
            time.sleep_ms(1000 * attempt)
    return False


# ---------------------------------------------------------------------------
# Wi-Fi and the gateway guard (this board's --require-cellular)
# ---------------------------------------------------------------------------


class Wifi:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.expected = cfg["expected_gateway"]

    def ensure(self):
        import network

        wlan = network.WLAN(network.STA_IF)
        if wlan.isconnected():
            return True
        self.log("warn", "wifi_reconnect", {"ssid": self.cfg["wifi_ssid"]})
        wlan.active(True)
        wlan.connect(self.cfg["wifi_ssid"], self.cfg["wifi_password"])
        deadline = time.ticks_add(time.ticks_ms(), WIFI_JOIN_TIMEOUT_MS)
        while not wlan.isconnected() and time.ticks_diff(deadline, time.ticks_ms()) > 0:
            time.sleep_ms(250)
        if not wlan.isconnected():
            self.log("error", "wifi_join_failed", {"timeout_s": WIFI_JOIN_TIMEOUT_MS // 1000})
            return False
        ip, _mask, gw, _dns = wlan.ifconfig()
        self.log("info", "wifi_joined", {"ip": ip, "gateway": gw, "rssi": wlan.status("rssi")})
        return True

    def path_ok(self):
        """Nothing leaves unless the first hop is the configured gateway."""
        import network

        wlan = network.WLAN(network.STA_IF)
        if not wlan.isconnected():
            return False
        return wlan.ifconfig()[2] == self.expected


# ---------------------------------------------------------------------------
# HTTP/1.1 over a raw socket, TLS verified against ca_file
# ---------------------------------------------------------------------------


class HttpTransport:
    def __init__(self, cfg):
        self.cfg = cfg

    def post(self, body):
        """POST body, signed. -> (status, headers, text, rtt_ms, request_bytes)."""
        cfg = self.cfg
        tls, host, port, path = cfg["_url"]
        import socket

        ctx = None
        if tls:
            import ssl

            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.load_verify_locations(cfg["ca_file"])
        t0 = time.ticks_ms()
        sock = None
        try:
            try:
                addr = socket.getaddrinfo(host, port)[0][-1]
            except OSError as e:
                raise flapp.TransportError("dns", f"resolving {host}: {e}") from e
            sock = socket.socket()
            sock.settimeout(HTTP_TIMEOUT_S)
            try:
                sock.connect(addr)
            except OSError as e:
                raise flapp.TransportError("connect", f"{host}:{port}: {e}") from e
            if ctx is not None:
                try:
                    sock = ctx.wrap_socket(sock, server_hostname=host)
                except OSError as e:
                    raise flapp.TransportError("tls", f"handshake with {host}: {e}") from e
            auth = flcore.auth_header(cfg["device_secret"], cfg["device_id"], cfg["device_kid"], body)
            head = flapp.request_head(path, host, auth, len(body))

            def read_one():
                # One byte at a time: socket.read(n) blocks until n bytes
                # arrive or the peer closes, so this is the only read that
                # returns the moment the response head is complete.
                return sock.read(1)

            def read_exact(n):
                return sock.read(n)

            try:
                _write_all(sock, head.encode() + body.encode())
                status, headers, raw = flapp.read_response(read_one, read_exact)
            except OSError as e:
                raise flapp.TransportError("io", f"{e}") from e
            try:
                text = raw.decode()
            except ValueError as e:
                raise flapp.TransportError("io", f"response body is not UTF-8: {e}") from e
            return status, headers, text, time.ticks_diff(time.ticks_ms(), t0), len(head) + len(body)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def _write_all(sock, data):
    view = memoryview(data)
    while view:
        n = sock.write(view)
        if not n:
            raise OSError("write stalled")
        view = view[n:]


# ---------------------------------------------------------------------------
# wiring
# ---------------------------------------------------------------------------


def build_app(cfg):
    import _thread
    import random

    import machine

    off = flcore.port_epoch_unix_seconds(time.gmtime(0)[0])
    log = Logger()
    clock = Clock(off)
    wifi = Wifi(cfg, log)
    i2c = machine.I2C(I2C_ID, scl=machine.Pin(I2C_SCL), sda=machine.Pin(I2C_SDA), freq=I2C_FREQ)
    sensor = bme280.BME280(i2c, address=BME280_ADDRESS)
    feed = None
    if cfg.get("watchdog"):
        feed = machine.WDT(timeout=120000).feed

    def sync():
        return sync_clock(clock, log)

    def rand():
        return random.random()

    return flapp.App(
        cfg,
        log=log,
        clock=clock,
        timer=Timer(),
        wifi=wifi,
        sync_clock=sync,
        transport=HttpTransport(cfg),
        core=flcore.Core(storage.NVSStorage(), rand=rand),
        sensor=sensor,
        lock=_thread.allocate_lock(),
        start_thread=_thread.start_new_thread,
        feed=feed,
    )


try:
    _CFG = flapp.load_config(CONFIG_PATH)
except ValueError as e:
    print("FieldLink config error:", e)
    sys.exit(1)

try:
    build_app(_CFG).run()
except KeyboardInterrupt:
    pass  # how mpremote takes control: stop cleanly, never reset
except Exception as e:
    # No operator out there: log, breathe, come back from a clean boot.
    try:
        print(json.dumps({"level": "fatal", "component": "device", "evt": "fatal", "error": repr(e)}))
    except Exception:
        print("fatal:", e)
    time.sleep(5)
    import machine

    machine.reset()
