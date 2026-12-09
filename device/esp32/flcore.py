"""FieldLink device core: portable between MicroPython 1.29 and CPython 3.12.

Pure logic only. Imports are limited to hashlib, json and binascii (present in
both runtimes); everything that differs between a board and a test bench —
persistent storage, the clock, randomness — is injected, so the behaviour the
CPython agent has (device/fieldlink/agent.py) is ported here, not its code.

Storage interface (duck-typed, see storage.py on the board and the fakes in
device/tests/test_flcore.py):

    get_i(key, default=None) -> int | None        # small ints (NVS i32)
    set_i(key, value)                             # persisted now
    get_s(key) -> str | None                      # short JSON strings (NVS blob)
    set_s(key, text)
    append_line(text)
    iter_lines()                                  # oldest first
    count_lines() -> int
    drop_first(n)
    prepend_lines(list_of_text)                   # revive: goes back to the head

A queued reading is one JSON list per line: [seq, ts, t100, h10, p10] where
t100 is temperature in 0.01 °C, h10 humidity in 0.1 %, p10 pressure in 0.1 hPa,
each an integer or null. Numbers are quantised to integers at enqueue time so
single-precision floats never reach the wire (22.610001 must not be sent for
22.61), and seq/ts stay exact integers (ts in unix ms exceeds 32 bits).
"""

import binascii
import hashlib
import json

AUTH_SCHEME = "TLM1"
MAX_BODY_BYTES = 64 * 1024
MAX_READINGS_PER_ENVELOPE = 100
MAX_ACKS = 32
MAX_EPOCH = 4294967295

DEFAULT_BATCH_MAX = 50
BATCH_REGROW_AFTER = 20  # successes at a reduced batch size before a larger one is tried again
#: 12 hours of backlog at the default 10 s cadence (~250 KB worst case on a
#: board with about 160 KB of heap: lines are streamed, never loaded whole).
DEFAULT_MAX_OUTBOX = 4320

BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 300.0
AUTH_BACKOFF_S = 60.0
AUTH_BACKOFF_CAP_S = 900.0
REJECT_STREAK_MAX = 3
HANDLED_COMMANDS_KEPT = 50
MIN_INTERVAL_S = 1.0
MAX_INTERVAL_S = 3600.0

#: name -> (min, max, decimals on the wire)
_FIELDS = (("temp_c", -90, 200, 2), ("humidity_pct", 0, 100, 1), ("pressure_hpa", 300, 1100, 1))


# ---------------------------------------------------------------------------
# Clock conversion. The port epoch is detected by the caller (it needs the
# time module): pass time.gmtime(0)[0] here, keep the offset for the session.
# All arithmetic is integer-only: unix ms timestamps are 41 bits today and
# MicroPython small ints are 31, so mpz arithmetic below is what makes them
# exact on the board.
# ---------------------------------------------------------------------------


def port_epoch_unix_seconds(epoch0_year):
    """Unix seconds of the port's clock epoch: time.time() counts from this date."""
    if epoch0_year == 1970:
        return 0
    if epoch0_year == 2000:
        return 946684800  # 2000-01-01, the ESP32 port's epoch
    raise ValueError(f"unknown port epoch year: {epoch0_year!r}")


def unix_ms(port_seconds, epoch_offset_seconds):
    """Port clock (int seconds) to unix milliseconds. Integer-only, exact."""
    return (int(port_seconds) + epoch_offset_seconds) * 1000


def unix_s(port_seconds, epoch_offset_seconds):
    return int(port_seconds) + epoch_offset_seconds


# ---------------------------------------------------------------------------
# Epoch packing. The wire allows epochs up to 2**32 - 1 (a stale_epoch reply
# can name any of them) but NVS holds signed int32, so the epoch is stored
# two's-complement and unpacked on read.
# ---------------------------------------------------------------------------


def _i32(value):
    """Pack an unsigned 32-bit wire value into the signed int32 NVS can hold."""
    return value if value < 0x80000000 else value - 0x100000000


def _u32(packed):
    """Unpack what _i32 stored, back to the full 0 .. 2**32 - 1 range."""
    return packed if packed >= 0 else packed + 0x100000000


# ---------------------------------------------------------------------------
# Auth: HMAC-SHA256 from hashlib (RFC 2104; MicroPython has no hmac module),
# base64url without padding, and the TLM1 Authorization header. The signature
# covers the exact bytes of the request body, so the body is encoded once and
# that same string is both signed and sent.
# ---------------------------------------------------------------------------


def hmac_sha256(key, message):
    block = 64
    if len(key) > block:
        key = hashlib.sha256(key).digest()
    key = key + b"\x00" * (block - len(key))
    inner = bytes(b ^ 0x36 for b in key)
    outer = bytes(b ^ 0x5C for b in key)
    return hashlib.sha256(outer + hashlib.sha256(inner + message).digest()).digest()


def b64url_nopad(data):
    out = binascii.b2a_base64(data)
    if out.endswith(b"\n"):
        out = out[:-1]
    return out.decode().replace("+", "-").replace("/", "_").rstrip("=")


def sign(device_secret_hex, device_id, kid, body):
    raw = body.encode() if isinstance(body, str) else body
    message = AUTH_SCHEME + "\n" + device_id + "\n" + kid + "\n"
    return hmac_sha256(binascii.unhexlify(device_secret_hex), message.encode() + raw)


def auth_header(device_secret_hex, device_id, kid, body):
    sig = b64url_nopad(sign(device_secret_hex, device_id, kid, body))
    return f"{AUTH_SCHEME} {device_id}:{kid}:{sig}"


# ---------------------------------------------------------------------------
# Number formatting. A wire number is one integer scaled by a power of ten;
# floats are quantised the moment they arrive, then only integers are moved.
# ---------------------------------------------------------------------------


def quantize(value, decimals):
    """round(value * 10**decimals) as an int; -0.004 at 2 decimals is 0, not '-0'.

    One-argument round returns an int on MicroPython, exactly as on CPython."""
    return round(value * (10**decimals))


def fmt_fixed(scaled, decimals):
    """The exact decimal text of an integer carrying `decimals` places."""
    if scaled < 0:
        return "-" + fmt_fixed(-scaled, decimals)
    if decimals == 0:
        return str(scaled)
    digits = str(scaled)
    if len(digits) <= decimals:
        digits = "0" * (decimals - len(digits) + 1) + digits
    return digits[:-decimals] + "." + digits[-decimals:]


def value_error(values):
    """Why these sensor values would either be rejected by the backend as a
    reading, or None. Mirrors fieldlink.protocol.reading_error for the fields
    this board can produce; on_mains is never sent by this device."""
    t = values.get("temp_c")
    if t is None:
        return "temp_c is required"
    for name, lo, hi, _ in _FIELDS:
        v = values.get(name)
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:  # v != v is NaN
            return f"{name} must be a number"
        if v < lo or v > hi:
            return f"{name} out of range [{lo}, {hi}]"
    return None


def encode_line(seq, ts, t100, h10, p10):
    def n(v):
        return "null" if v is None else str(v)

    return "[" + ",".join((str(seq), str(ts), n(t100), n(h10), n(p10))) + "]"


def encode_fragment(vals):
    """One reading as it will sit inside the envelope. Keys in schema order."""
    seq, ts, t100, h10, p10 = vals
    parts = ['{"seq":', str(seq), ',"ts":', str(ts)]
    if t100 is not None:
        parts += [',"temp_c":', fmt_fixed(t100, 2)]
    if h10 is not None:
        parts += [',"humidity_pct":', fmt_fixed(h10, 1)]
    if p10 is not None:
        parts += [',"pressure_hpa":', fmt_fixed(p10, 1)]
    parts.append("}")
    return "".join(parts)


def _envelope_prefix(device_id, epoch, sent_ts, acks):
    """The opening of the envelope, through "readings":[ ; callers append the
    joined fragments and the "]}"."""
    parts = ['{"v":1,"device_id":', json.dumps(device_id)]
    if epoch:
        parts += [',"epoch":', str(epoch)]
    if sent_ts is not None:
        parts += [',"sent_ts":', str(sent_ts)]
    if acks:
        parts += [',"acks":[', ",".join(json.dumps(a) for a in acks), "]"]
    parts.append(',"readings":[')
    return "".join(parts)


def encode_envelope(device_id, fragments, epoch, sent_ts, acks):
    return _envelope_prefix(device_id, epoch, sent_ts, acks) + ",".join(fragments) + "]}"


# ---------------------------------------------------------------------------
# Reply classification: a pure function from (http status, parsed reply) to
# the decision class. What each class means for the outbox lives in
# Core.on_reply; this is the board's reading of the same table as the README.
# ---------------------------------------------------------------------------


def classify_reply(status, reply):
    """ok | stale_epoch | auth | client_error | transient.

    401/403 keep every reading (credentials or registry: nothing was stored).
    400/413 are request errors and need bisection, not blind retry.
    A 200 only counts as "ok" when the parsed reply accounts for the batch:
    the ingest function always answers ok plus integer accepted/duplicate
    counts (edge/shared/src/ingest-handler.ts). A 200 whose body never made
    it intact (a truncated chunked reply, a proxy's error page) is transient:
    the readings are kept. 429/5xx, unparseable replies and transport
    failures (status 0) are transient too.
    """
    if status == 200 and isinstance(reply, dict):
        stale = reply.get("stale_epoch")
        if type(stale) is int and stale > 0:
            return "stale_epoch"
        if (
            reply.get("ok") is True
            and type(reply.get("accepted")) is int
            and type(reply.get("duplicate")) is int
        ):
            return "ok"
        return "transient"
    if status in (401, 403):
        return "auth"
    if status in (400, 413):
        return "client_error"
    return "transient"


def backoff_delay(failures, base, cap, rand, floor=0.0):
    """Exponential backoff with "equal jitter" (at least half the ceiling), as
    agent.py does it; rand() -> float in [0, 1) is injected. Retry-After
    becomes the floor."""
    ceiling = min(cap, base * (2 ** min(failures - 1, 16)))
    delay = ceiling / 2 + rand() * (ceiling / 2)
    return max(floor, delay)


def _g(x):
    """str(float) the way the CPython agent's :g format prints it.

    float.is_integer does not exist on MicroPython; int() == float() is the
    same test for the small, finite values logged here."""
    f = float(x)
    return str(int(f)) if int(f) == f else str(x)


class Core:
    """The outbox and the reply bookkeeping. No I/O: the caller samples,
    sends, applies the returned delay, and prints the returned events."""

    def __init__(self, storage, rand=None, batch_max=DEFAULT_BATCH_MAX, max_outbox=DEFAULT_MAX_OUTBOX):
        self.st = storage
        self.batch_max = min(batch_max, MAX_READINGS_PER_ENVELOPE)
        self.max_outbox = max_outbox
        self._rand = rand or (lambda: 0.5)  # deterministic fallback; boards inject real jitter
        self._failures = 0
        self._auth_failures = 0
        self._reject_failures = 0
        self._rejects = []  # full lines dead-lettered in a row, revivable on a systemic 400
        self._systemic_reject = False
        self._isolate = 0
        # Largest batch to try next. Halved when a request with several readings fails after
        # the connection was up, so a path or a board that cannot get a large request through
        # still drains its backlog in smaller pieces. Doubled back only after BATCH_REGROW_AFTER
        # requests in a row have been answered with a 200 (any other outcome starts the count
        # again): on the board one failed large request held the uplink for 200 s, so the size
        # that failed is not retried at once.
        self._batch_cap = self.batch_max
        self._batch_oks = 0
        self._seq_reconciled = False

    # -- sequence / epoch ------------------------------------------------------

    @property
    def epoch(self):
        return _u32(self.st.get_i("epoch", 0))

    def init_epoch(self, now_unix_s):
        """A storage with no epoch has never numbered a reading: date the epoch
        from creation. Call this only with a synced clock, before the first
        reading is numbered: an epoch dated from an unset clock makes every
        later reading of a re-created store a silent duplicate at the backend.
        A stale_epoch reply moves past whatever the backend holds."""
        if not 0 <= int(now_unix_s) <= MAX_EPOCH:
            raise ValueError(f"epoch out of the wire range: {now_unix_s!r}")
        if self.st.get_i("epoch") is None:
            self.st.set_i("epoch", _i32(int(now_unix_s)))

    def advance_epoch(self, above, now_unix_s):
        target = max(above + 1, int(now_unix_s))
        if target > self.epoch:
            if target > MAX_EPOCH:
                raise ValueError(f"epoch out of the wire range: {target!r}")
            self.st.set_i("epoch", _i32(target))
        return self.epoch

    def _reconcile_seq(self):
        """Once per boot: never hand out a seq the outbox file is still
        holding. A power cut can land between the outbox append and the seq
        commit (device/tests/test_storage_faults.py), leaving the file one
        seq ahead of the counter; resending that line is a duplicate at the
        backend, reusing its seq for a different reading is a silent loss.
        Lines carry [seq, ts, ...] so this is a string scan, not JSON."""
        if self._seq_reconciled:
            return
        self._seq_reconciled = True
        stored = self.st.get_i("seq", 0) or 0
        floor = stored
        for line in self.st.iter_lines():
            comma = line.find(",")
            if comma > 1:
                try:
                    floor = max(floor, int(line[1:comma]) + 1)
                except ValueError:
                    pass
        if floor > stored:
            self.st.set_i("seq", floor)

    # -- interval (persisted, set by downlink command) --------------------------

    @property
    def interval_s(self):
        return self.get_interval(None)

    def get_interval(self, default):
        tenth = self.st.get_i("interval")
        return default if tenth is None else tenth / 10

    def set_interval(self, seconds):
        self.st.set_i("interval", round(seconds * 10))

    # -- outbox -----------------------------------------------------------------

    def pending(self):
        return self.st.count_lines()

    def dropped(self):
        return self.st.get_i("dropped", 0)

    def stats(self):
        return {
            "epoch": self.epoch,
            "next_seq": self.st.get_i("seq", 0),
            "pending": self.pending(),
            "dropped": self.dropped(),
        }

    def enqueue(self, ts_ms, values):
        """Assign the next seq, quantify floats and persist. Returns
        (vals, dropped_now). Raises ValueError on invalid sensor values."""
        problem = value_error(values)
        if problem:
            raise ValueError(problem)
        if not isinstance(ts_ms, int) or ts_ms < 0:
            raise ValueError("ts must be a non-negative integer (unix ms)")
        t100 = quantize(values["temp_c"], 2)
        h10 = quantize(values["humidity_pct"], 1) if values.get("humidity_pct") is not None else None
        p10 = quantize(values["pressure_hpa"], 1) if values.get("pressure_hpa") is not None else None
        self._reconcile_seq()
        seq = self.st.get_i("seq", 0)
        vals = [seq, ts_ms, t100, h10, p10]
        # Append first, then commit the counter: a power cut between the two
        # leaves the file one seq ahead of the counter, which _reconcile_seq
        # repairs at the next boot. The cut can then cost a duplicate at the
        # backend, never a lost reading and never a seq two readings share.
        self.st.append_line(encode_line(seq, ts_ms, t100, h10, p10))
        self.st.set_i("seq", seq + 1)
        overflow = self.st.count_lines() - self.max_outbox
        dropped_now = 0
        if overflow > 0:
            # Storage is finite: drop the oldest, count them, say so. The
            # backend will report the range as lost.
            self.st.drop_first(overflow)
            self.st.set_i("dropped", (self.st.get_i("dropped", 0) or 0) + overflow)
            dropped_now = overflow
        return vals, dropped_now

    def build_body(self, device_id, sent_ts, max_bytes=MAX_BODY_BYTES, max_readings=None):
        """(body, seqs, lines, acks, latest) for the oldest pending readings.

        A batch is at most batch_max readings and never exceeds max_bytes on
        the wire. Isolation mode (after a 400 against a batch) forces one
        reading per request so the bad one can be found."""
        limit = 1 if self._isolate > 0 else min(self.batch_max, self._batch_cap)
        if max_readings is not None:
            # The caller's memory budget for this request; never below one reading.
            limit = max(1, min(limit, max_readings))
        acks = self._get_list("acks")[:MAX_ACKS]
        seqs, lines, fragments = [], [], []
        latest = None
        # Incremental byte accounting: the envelope is ASCII, so len(text) is
        # len(wire bytes). "+2" closes the readings array and the envelope.
        prefix = _envelope_prefix(device_id, self.epoch, sent_ts, acks)
        used = len(prefix) + 2
        for line in self.st.iter_lines():
            if len(seqs) >= limit:
                break
            vals = json.loads(line)
            fragment = encode_fragment(vals)
            cost = len(fragment) + (1 if fragments else 0)  # comma between readings
            if used + cost > max_bytes:
                # Reads stay queued; if a single reading alone overflows the
                # cap the outbox stalls rather than emitting an invalid body.
                break
            seqs.append(vals[0])
            lines.append(line)
            fragments.append(fragment)
            latest = vals
            used += cost
        if not seqs:
            return None, [], [], acks, None
        body = prefix + ",".join(fragments) + "]}"
        return body, seqs, lines, acks, latest

    # -- reply handling ---------------------------------------------------------

    def on_reply(
        self, status, reply, seqs, lines, acks, transport_error=None, now_unix_s=0, transport_stage=None
    ):
        """Apply an ingest reply (or a transport failure) to the outbox.
        Returns (outcome, delay_s, events): outcome is one of sent | rejected |
        retry | auth, as agent.flush returns; delay_s/None means send again as
        soon as possible. transport_stage names where a transport failure
        happened (dns | connect | tls | io); only "io", a failure with the
        connection up, says anything about the size of the request."""
        kind = classify_reply(status, reply)
        common = {
            "n": len(seqs),
            "seq_min": seqs[0] if seqs else None,
            "seq_max": seqs[-1] if seqs else None,
            "pending": self.pending(),
        }
        if kind == "ok":
            return self._on_ok(reply, seqs, acks, common)
        self._batch_oks = 0  # "in a row" means in a row
        if kind == "stale_epoch":
            return self._on_stale_epoch(reply, common, now_unix_s)
        if kind == "client_error":
            return self._on_client_error(status, reply, seqs, lines, common)
        if kind == "auth":
            self._auth_failures += 1
            delay = backoff_delay(self._auth_failures, AUTH_BACKOFF_S, AUTH_BACKOFF_CAP_S, self._rand)
            fields = {
                "error": (reply or {}).get("error") if isinstance(reply, dict) else None,
                "req_id": (reply or {}).get("req_id") if isinstance(reply, dict) else None,
                "retry_in_s": _g(round(delay)),
                "note": "readings are kept; check device_id/device_secret/kid, or whether the device was disabled",
            }
            # NOTE: no dict/list unpacking anywhere in this file ({**a}, [*a])
            # is a SyntaxError on MicroPython; merge with update() instead.
            fields.update(common)
            return "auth", delay, [("error", "auth_rejected", fields)]
        # transient: 429, 5xx, unexpected status, or no answer at all
        self._failures += 1
        retry_after = _retry_after_s(reply)
        delay = backoff_delay(self._failures, BACKOFF_BASE_S, BACKOFF_CAP_S, self._rand, floor=retry_after)
        fields = {"error": transport_error, "retry_in_s": round(delay, 1)}
        fields.update(common)
        if transport_stage == "io" and len(seqs) > 1:
            self._batch_cap = max(1, len(seqs) // 2)
            self._batch_oks = 0
            fields["next_batch_max"] = self._batch_cap
        if status:
            fields["status"] = status
            fields["error"] = (reply or {}).get("error") if isinstance(reply, dict) else fields["error"]
        events = [("warn", "send_failed", fields)]
        return "retry", delay, events

    def _on_ok(self, reply, seqs, acks, common):
        self._failures = self._auth_failures = 0
        if self._batch_cap < self.batch_max:
            self._batch_oks += 1
            if self._batch_oks >= BATCH_REGROW_AFTER:
                self._batch_cap = min(self.batch_max, self._batch_cap * 2)
                self._batch_oks = 0
        self._rejects = []
        self._reject_failures = 0
        self._systemic_reject = False
        dead = {}
        rejected = reply.get("rejected") or []
        for r in rejected:
            if isinstance(r, dict) and type(r.get("seq")) is int:
                dead[r["seq"]] = str(r.get("reason", "rejected"))
        # The 200 accounts for every reading sent: accepted, duplicate and
        # individually rejected ones alike. Remove the whole batch.
        self.st.drop_first(len(seqs))
        if self._isolate > 0:
            self._isolate = max(0, self._isolate - len(seqs))
        if acks:
            seen = set(acks)
            self._set_list("acks", [a for a in self._get_list("acks") if a not in seen])
        fields = dict(common)
        fields["pending"] = self.pending()
        fields["accepted"] = reply.get("accepted")
        fields["duplicate"] = reply.get("duplicate")
        fields["rejected"] = len(dead) or None
        fields["alerts"] = reply.get("alerts")
        events = [("info", "sent", fields)]
        for seq, reason in dead.items():
            events.append(("error", "dead_letter", {"seq": seq, "reason": reason}))
        for cmd in reply.get("cmds") or []:
            self._handle_command(cmd, events)
        return "sent", None, events

    def _on_stale_epoch(self, reply, common, now_unix_s):
        """200, but nothing was stored: the backend holds a newer epoch. Move
        past the one it names and resend; deleting the batch would lose every
        reading in it."""
        server_epoch = reply.get("epoch")
        ours = self.epoch
        if type(server_epoch) is not int or not (ours <= server_epoch < MAX_EPOCH):
            self._failures += 1
            delay = backoff_delay(self._failures, AUTH_BACKOFF_S, AUTH_BACKOFF_CAP_S, self._rand)
            fields = {
                "epoch": ours,
                "server_epoch": server_epoch,
                "retry_in_s": _g(round(delay)),
                "note": "readings are kept; delete the device's state on the backend or wipe its state here",
            }
            fields.update(common)
            return "retry", delay, [("error", "epoch_stuck", fields)]
        new = self.advance_epoch(server_epoch, now_unix_s)
        fields = {
            "old_epoch": ours,
            "server_epoch": server_epoch,
            "epoch": new,
            "note": "the backend had a newer sequence epoch; resending",
        }
        fields.update(common)
        return "retry", None, [("warn", "epoch_advanced", fields)]

    def _on_client_error(self, status, reply, seqs, lines, common):
        self._failures = 0
        detail = ""
        if isinstance(reply, dict):
            bits = [str(d) for d in (reply.get("details") or [])]
            detail = f"{status} {reply.get('error', '')}: {'; '.join(bits)}".strip()
        n = len(seqs)
        if n > 1 and not self._systemic_reject:
            self._isolate = n
            fields = {
                "error": (reply or {}).get("error") if isinstance(reply, dict) else None,
                "isolating": n,
            }
            fields.update(common)
            return "rejected", None, [("warn", "batch_rejected", fields)]
        if n == 1 and not self._systemic_reject and len(self._rejects) < REJECT_STREAK_MAX - 1:
            self.st.drop_first(1)
            self._rejects.append(lines[0] if lines else None)
            self._isolate = max(0, self._isolate - 1)
            events = [
                (
                    "error",
                    "dead_letter",
                    {
                        "seq": seqs[0],
                        "reason": detail,
                        "req_id": (reply or {}).get("req_id") if isinstance(reply, dict) else None,
                    },
                )
            ]
            return "rejected", None, events
        # Refusals of request after request are not bad readings: it is the
        # request itself. Put back the condemned ones, keep everything, slow
        # down. Dead-lettering on would empty the outbox at full speed.
        revived = self._revive_rejects()
        self._systemic_reject = True
        self._isolate = 0
        self._reject_failures += 1
        delay = backoff_delay(self._reject_failures, AUTH_BACKOFF_S, AUTH_BACKOFF_CAP_S, self._rand)
        fields = {
            "reason": detail,
            "req_id": (reply or {}).get("req_id") if isinstance(reply, dict) else None,
            "revived": revived or None,
            "retry_in_s": _g(round(delay)),
            "note": "every request is being refused, so this is not one bad reading; readings are kept",
        }
        fields.update(common)
        fields["pending"] = self.pending()
        return "retry", delay, [("error", "rejected_systemic", fields)]

    def _revive_rejects(self):
        lines = [line for line in self._rejects if line]
        if lines:
            self.st.prepend_lines(lines)
        self._rejects = []
        return len(lines)

    # -- downlink commands --------------------------------------------------------

    def _handle_command(self, cmd, events):
        if not isinstance(cmd, dict) or not isinstance(cmd.get("id"), str):
            return
        cmd_id, name = cmd["id"], cmd.get("name")
        args = cmd.get("args")
        if not isinstance(args, dict):
            args = {}
        handled = self._get_list("handled")
        if cmd_id not in handled:
            # Delivered at least once: apply each id only once.
            result = self._apply_command(name, args)
            events.append(("info", "command", {"id": cmd_id, "name": name, "args": args, "result": result}))
            self._set_list("handled", (handled + [cmd_id])[-HANDLED_COMMANDS_KEPT:])
        acks = self._get_list("acks")
        if cmd_id not in acks:
            acks.append(cmd_id)
            self._set_list("acks", acks)

    def _apply_command(self, name, args):
        if name == "set_interval":
            seconds = args.get("seconds")
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
                return "ignored: seconds must be a number"
            interval = max(MIN_INTERVAL_S, min(MAX_INTERVAL_S, float(seconds)))
            self.set_interval(interval)
            return f"interval is now {_g(interval)}s"
        if name == "ping":
            return "pong"
        # Acknowledged anyway, so the backend stops re-sending something this
        # firmware will never understand.
        return "ignored: unsupported command"

    # -- small JSON-string settings --------------------------------------------------

    def _get_list(self, key):
        raw = self.st.get_s(key)
        if not raw:
            return []
        try:
            value = json.loads(raw)
        except ValueError:
            return []
        return value if isinstance(value, list) else []

    def _set_list(self, key, values):
        self.st.set_s(key, json.dumps(values))


def _retry_after_s(reply):
    """Retry-After as a float, or 0. The header is passed into the reply dict
    under "retry_after" by the transport, which owns the wire details."""
    if not isinstance(reply, dict):
        return 0.0
    try:
        return max(0.0, min(BACKOFF_CAP_S, float(reply.get("retry_after") or 0)))
    except (TypeError, ValueError):
        return 0.0
