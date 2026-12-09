"""FieldLink on ESP32: board wiring, memory pinning, and TLS ENOMEM handling.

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
            line = '{{"ts":"' + ts + '","level":"error","component":"device","evt":"log_encode_error"}}'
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
        self._time_ns_fn = getattr(time, "time_ns", None)

    def unix_s(self):
        if self._time_ns_fn is not None:
            return (self._time_ns_fn() // 1000000000) + self.off
        return flcore.unix_s(time.time(), self.off)

    def unix_ms(self):
        if self._time_ns_fn is not None:
            return (self._time_ns_fn() // 1000000) + (self.off * 1000)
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
# boot-time heap pinning
# ---------------------------------------------------------------------------


_HEAP_PIN = (
    None  # module global: one object inside the extra heap area, so gc.collect() cannot hand the area back
)


def _idf():
    import esp32

    info = esp32.idf_heap_info(esp32.HEAP_DATA)
    return sum(r[1] for r in info), max(r[2] for r in info)


def _idf_regions():
    """Every data-capable heap region as [total, free, largest_free, min_free_since_boot]."""
    import esp32

    return [list(r) for r in esp32.idf_heap_info(esp32.HEAP_DATA)]


def _pin_heap(log):
    """After Wi-Fi is up, reserve most of the system heap temporarily so that
    the Python heap can only grow by a bounded amount. Then keep one object
    in the new area so gc.collect() does not hand it back.

    Numbers from the ESP32-D0WD-V3 (MicroPython v1.29.0):
    - system heap free after Wi-Fi joins: ~79-86 kB
    - one TLS session needs ~33 kB system heap (43 kB -> 10 kB during)
      plus ~21 kB of Python heap
    - MicroPython doubles the Python heap when exhausted, grabbing 56-64 kB
      of system heap in one step if it is available.
    - By capping the growth to ~32 kB we leave >43 kB free for TLS.
    """
    import gc

    import machine

    global _HEAP_PIN
    grow = 30 * 1024
    gc.collect()
    _free0, largest = _idf()
    if largest <= grow + 8192:
        log("warn", "heap_not_pinned", {"idf_largest": largest})
        return
    uart = machine.UART(
        2, baudrate=9600, rxbuf=min(65000, largest - grow)
    )  # holds system heap back; rxbuf is 16-bit
    time.sleep_ms(300)
    free1, _ = _idf()
    fill = []
    while free1 - _idf()[0] < 8192 and len(fill) < 40:
        fill.append(bytearray(4096))  # the Python heap grows once, by what is left (about 30 kB)
    took = free1 - _idf()[0]
    _HEAP_PIN = fill[-1]
    del fill
    gc.collect()
    uart.deinit()
    gc.collect()
    gc.threshold(4096)
    free2, largest2 = _idf()
    log(
        "info",
        "heap_pinned",
        {
            "py_heap_grew": took,
            "idf_free": free2,
            "idf_largest": largest2,
            "py_alloc": gc.mem_alloc(),
            # The reservation above drives the low-water mark down on purpose; logged so that the
            # marks left later by a TLS handshake can be told apart from it.
            "idf": _idf_regions(),
        },
    )


# ---------------------------------------------------------------------------
# HTTP/1.1 over a raw socket, TLS verified against ca_file
# ---------------------------------------------------------------------------


class HttpTransport:
    """POST body, signed. Tracks consecutive TLS ENOMEM for reset logic."""

    _enomem_count = 0
    _heap_logged = False
    _ca = None  # flapp.CaChooser, shared by every transport instance for the life of the boot

    def __init__(self, cfg, log=None):
        self.cfg = cfg
        self.log = log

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
            if HttpTransport._ca is None:
                HttpTransport._ca = flapp.CaChooser(cfg["ca_file"], cfg.get("ca_fallback", ""))
            ctx.load_verify_locations(HttpTransport._ca.current())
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
                    HttpTransport._enomem_count = 0
                    HttpTransport._ca.ok()
                    if not HttpTransport._heap_logged and self.log is not None:
                        # Once per boot, with the first session still open: the low-water marks a
                        # normal handshake leaves, to compare with the ones logged at a failure.
                        HttpTransport._heap_logged = True
                        try:
                            self.log("info", "tls_heap_baseline", {"idf": _idf_regions()})
                        except Exception:
                            pass
                except (OSError, ValueError) as e:
                    err = getattr(e, "errno", None)
                    if err is None:
                        try:
                            err = e.args[0]
                        except Exception:
                            err = None
                    is_enomem = False
                    try:
                        is_enomem = e.args[0] == 12
                    except Exception:
                        pass
                    if is_enomem:
                        HttpTransport._enomem_count += 1
                        if self.log is not None:
                            try:
                                import gc

                                idf_free, idf_largest = _idf()
                                self.log(
                                    "error" if HttpTransport._enomem_count < 3 else "fatal",
                                    "tls_enomem",
                                    {
                                        "idf_free": idf_free,
                                        "idf_largest": idf_largest,
                                        "py_alloc": gc.mem_alloc(),
                                        "count": HttpTransport._enomem_count,
                                    },
                                )
                            except Exception:
                                pass
                        if HttpTransport._enomem_count >= 3:
                            time.sleep(1)
                            import machine

                            machine.reset()
                    else:
                        if self.log is not None:
                            # mbedTLS reports a signature check that could not be completed the
                            # same way as a bad signature, so record how low the heap has been.
                            try:
                                self.log("warn", "tls_failed_heap", {"idf": _idf_regions()})
                            except Exception:
                                pass
                        if isinstance(e, ValueError):
                            # A failed certificate check (this port raises ValueError for it).
                            switched = HttpTransport._ca.failed()
                            if switched is not None and self.log is not None:
                                self.log("warn", "ca_switch", {"to": switched})
                    raise flapp.TransportError("tls", f"handshake with {host}: {e}", errno=err) from e
            auth = flcore.auth_header(cfg["device_secret"], cfg["device_id"], cfg["device_kid"], body)
            head = flapp.request_head(path, host, auth, len(body))

            def read_one():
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
        transport=HttpTransport(cfg, log=log),
        core=flcore.Core(storage.NVSStorage(blob_limit=2048), rand=rand, batch_max=20),
        sensor=sensor,
        lock=_thread.allocate_lock(),
        start_thread=_thread.start_new_thread,
        feed=feed,
    )


def run():
    try:
        _cfg = flapp.load_config(CONFIG_PATH)
    except ValueError as e:
        print("FieldLink config error:", e)
        sys.exit(1)

    app = build_app(_cfg)

    while not app.wifi.ensure():
        app.log("error", "wifi_join_failed", {"timeout_s": WIFI_JOIN_TIMEOUT_MS // 1000})
        time.sleep_ms(5000)
        app._feed()

    _pin_heap(app.log)

    # Start the sampler thread here, AFTER Wi-Fi join and heap pinning,
    # so its stack allocates from the already-pinned heap.
    if app._start_thread is not None:
        app._start_thread(app._sampler, ())
        app._start_thread = None

    app.run()
