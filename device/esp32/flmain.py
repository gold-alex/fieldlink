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
# The least system heap one TLS handshake was measured to take on this board (40-49 kB when the
# trust anchor is the issuing intermediate). A request that begins with less cannot complete.
HANDSHAKE_HEAP_NEED = 40 * 1024
RESTART_MIN_UPTIME_S = 120  # no self-restart sooner than this after the last start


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


def _py_free():
    """Python heap free without growing it. This port's gc.mem_free() also counts the largest
    block of system heap the Python heap could still grow into; that is the growth to avoid."""
    import gc

    gc.collect()
    return gc.mem_free() - _idf()[1]


_PY_TOTAL_AFTER_PIN = 0  # size of the Python heap once the heap plan is in place; 0 = not pinned


def _py_total():
    """Size of the Python heap. This port's gc.mem_free() also counts the largest block of system
    heap the Python heap could still grow into, so that block is taken off again."""
    import gc

    return gc.mem_alloc() + gc.mem_free() - _idf()[1]


def _py_heap_grown():
    """None, or what to log when the Python heap is larger than the heap plan left it: it has
    grown again, out of the memory TLS and the network stack need. Measured twice, because the
    two readings behind _py_total() are not taken at the same instant."""
    if not _PY_TOTAL_AFTER_PIN:
        return None
    total = min(_py_total(), _py_total())
    if total < _PY_TOTAL_AFTER_PIN + 8192:
        return None
    idf_free, idf_largest = _idf()
    return {
        "py_total": total,
        "after_pin": _PY_TOTAL_AFTER_PIN,
        "idf_free": idf_free,
        "idf_largest": idf_largest,
    }


def _idf_regions():
    """Every data-capable heap region as [total, free, largest_free, min_free_since_boot]."""
    import esp32

    return [list(r) for r in esp32.idf_heap_info(esp32.HEAP_DATA)]


def _pin_heap(log):
    """After Wi-Fi is up, reserve most of the system heap temporarily so that
    the Python heap can only grow by a bounded amount. Then keep one object
    in the new area so gc.collect() does not hand it back.

    Numbers from the ESP32-D0WD-V3 (MicroPython v1.29.0), measured on the board:
    - system heap free after Wi-Fi joins: ~79-86 kB
    - one TLS handshake peaks at ~40-49 kB of system heap (trusting the issuing
      intermediate; ~50-56 kB when verifying up to a 4096-bit root) and holds
      ~33 kB while the session is open
    - the Python heap starts at ~57 kB; the agent uses ~48 kB of it at start and
      ~55 kB with a session open, so it has to grow, but only by a little
    - left alone, MicroPython grows the Python heap by 56-64 kB in one step
      when that much is free, which leaves TLS short for good
    - the growth was first capped at 30 kB. That left ~40 kB of system heap
      before a handshake, and about 1 handshake in 100 failed with
      MBEDTLS_ERR_MPI_ALLOC_FAILED inside an RSA signature check (the system
      heap's low-water mark fell to 20 bytes), often reported as "certificate
      is not correctly signed by the trusted CA".
    - 12 kB was too little: building a 20-reading request (the agent then has
      ~55 kB live, ~61 kB at the peak) made the Python heap grow a second time
      with a TLS session open, that took what the network stack needed, and
      the request never left (each attempt stalled ~200 s in the write).
    - 20 kB leaves the Python heap ~14 kB over its measured peak and gives
      10 kB back to TLS. post() warns (py_heap_regrew) if it ever grows again.
    """
    import gc

    import machine

    global _HEAP_PIN
    grow = 20 * 1024
    gc.collect()
    _free0, largest = _idf()
    if largest <= grow + 8192:
        log("warn", "heap_not_pinned", {"idf_largest": largest})
        return
    # A UART's driver buffers come from the system heap, which makes an unused UART a way to
    # hold memory back for a moment. Each buffer size is 16-bit, so the receive buffer takes
    # what it can and the transmit buffer the rest.
    hold = largest - grow
    rx = min(65000, hold)
    tx = min(65000, hold - rx)
    if tx >= 512:
        uart = machine.UART(2, baudrate=9600, rxbuf=rx, txbuf=tx)
    else:
        uart = machine.UART(2, baudrate=9600, rxbuf=rx)
    time.sleep_ms(300)
    free1, _ = _idf()
    fill = []
    while free1 - _idf()[0] < 8192 and len(fill) < 40:
        fill.append(bytearray(4096))  # the Python heap grows once, by what is left (about `grow`)
    took = free1 - _idf()[0]
    if not fill:
        # Something else took the memory between the two measurements; nothing to pin.
        uart.deinit()
        log("warn", "heap_not_pinned", {"idf_largest": largest})
        return
    _HEAP_PIN = fill[-1]
    del fill
    gc.collect()
    uart.deinit()
    gc.collect()
    gc.threshold(4096)
    free2, largest2 = _idf()
    global _PY_TOTAL_AFTER_PIN
    _PY_TOTAL_AFTER_PIN = gc.mem_alloc() + gc.mem_free() - largest2
    log(
        "info",
        "heap_pinned",
        {
            "py_heap_grew": took,
            "idf_free": free2,
            "idf_largest": largest2,
            "py_alloc": gc.mem_alloc(),
            "py_total": _PY_TOTAL_AFTER_PIN,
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
    _guard = None  # flapp.HeapGuard, shared by every transport instance for the life of the boot
    _ca = None  # flapp.CaChooser, shared by every transport instance for the life of the boot

    def __init__(self, cfg, log=None):
        self.cfg = cfg
        self.log = log

    def post(self, body):
        """POST body, signed. -> (status, headers, text, rtt_ms, request_bytes)."""
        if HttpTransport._guard is None:
            HttpTransport._guard = flapp.HeapGuard(HANDSHAKE_HEAP_NEED, min_uptime_s=RESTART_MIN_UPTIME_S)
        guard = HttpTransport._guard
        # Nothing of ours is open here, so this is what the next handshake has to work with.
        idf_free, idf_largest = _idf()
        guard.begin(idf_free)
        try:
            out = self._post(body)
        except flapp.TransportError as e:
            if e.stage in ("tls", "io") and guard.failed(time.ticks_ms() // 1000):
                # Requests keep failing and each began without the memory a handshake needs.
                # Only a restart gives it back; what is queued is in flash and survives.
                self._log(
                    "fatal",
                    "heap_short_restart",
                    {
                        "idf_free": idf_free,
                        "idf_largest": idf_largest,
                        "need": guard.need,
                        "failures": guard.short,
                        "stage": e.stage,
                    },
                )
                time.sleep(1)
                import machine

                machine.reset()
            raise
        guard.ok()
        return out

    def _log(self, level, evt, fields):
        if self.log is not None:
            try:
                self.log(level, evt, fields)
            except Exception:
                pass

    def _post(self, body):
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
                        if (
                            HttpTransport._enomem_count >= 3
                            and time.ticks_ms() // 1000 >= RESTART_MIN_UPTIME_S
                        ):
                            # Not within two minutes of the last start: a board short of
                            # memory from boot must not reset in a tight loop.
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
                if len(head) + len(body) <= 1024:
                    # A single reading: one TLS record, one segment on the air.
                    _write_all(sock, head + body)
                else:
                    # A backlog batch: no joined copy of a 2 kB request on a heap this size.
                    _write_all(sock, head)
                    _write_all(sock, body)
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
                # Before the connection is closed: an area the Python heap grew into during this
                # request is handed back soon after, so this is the only place it can be seen.
                grown = _py_heap_grown()
                if grown:
                    self._log("warn", "py_heap_regrew", grown)
                try:
                    sock.close()
                except OSError:
                    pass


def _write_all(sock, text):
    """Write an ASCII str without making a bytes copy of it (MicroPython streams take a str as
    it stands). The head and the envelope are ASCII by construction, so characters are bytes."""
    n = sock.write(text)
    if not n:
        raise OSError("write stalled")
    if n < len(text):
        view = memoryview(text.encode())[n:]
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
        py_free=_py_free,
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
