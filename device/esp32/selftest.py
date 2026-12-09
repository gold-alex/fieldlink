"""Board self-test: no network needed, safe to run end to end any time.

Covers, on the actual board, the things the CPython test suite covers offline:
the auth vectors, wire formatting (including awkward floats and 64-bit
timestamps), NVS round-trips, outbox persistence and settling, and one real
BME280 reading inside the schema's sane ranges.

    mpremote connect /dev/... run selftest.py

Prints one PASS/FAIL line per check and a final summary; exits 1 on any FAIL.
Uses its own NVS namespace ("flselftest") and its own outbox file, and cleans
both up, so it cannot clobber a live device's state.
"""

import json

import bme280
import flcore
import storage

failures = 0
checks = 0


def check(name, fn):
    global failures, checks
    checks += 1
    try:
        fn()
    except Exception as e:
        failures += 1
        print(f"FAIL {name}: {type(e).__name__}: {e}")
    else:
        print(f"PASS {name}")


def expect(cond, msg):
    if not cond:
        raise ValueError(msg)


# -- auth: the vectors from schema/vectors/auth.json, copied in (the board has
# -- no repository). The secret is a public test-vector value, not a real one.

VEC_DEVICE = "vec-device-1"
VEC_SECRET_1 = "c26e52f2e0ac58d68c822b93fc999f4f6adacd48ec7ee63be2a5f8c8a60bac54"
VEC_SECRET_2 = "0869065aefb981d8edc9fc7624d29ad468a558ab7c7690b17e879959cb24abd8"
VEC_BODY = (
    '{"v":1,"device_id":"vec-device-1","epoch":1765150000,"sent_ts":1765152000950,'
    '"readings":[{"seq":41,"ts":1765152000000,"temp_c":30.25,"on_mains":false,"battery_pct":87}]}'
)


def auth_vectors():
    got1 = flcore.auth_header(VEC_SECRET_1, VEC_DEVICE, "k1", VEC_BODY)
    expect(got1 == "TLM1 vec-device-1:k1:V5q10eP-h09QqzouxYCsKBrjPB6TE5zaGErJY6J8thU", got1)
    got2 = flcore.auth_header(VEC_SECRET_2, VEC_DEVICE, "k1", VEC_BODY)
    expect(got2 == "TLM1 vec-device-1:k1:5c5zERd9umS2d0Fvh0NYpYgRZO-0StMtH_TUMQIGNuI", got2)
    # header shape: base64url, no padding
    expect("=" not in got1 and "+" not in got1 and "/" not in got1, "not base64url")


# -- 64-bit timestamp arithmetic: exact integers past 2^31


def clock_64bit():
    off = flcore.port_epoch_unix_seconds(2000)
    expect(off == 946684800, off)
    ts = flcore.unix_ms(800000000, off)
    expect(isinstance(ts, int), type(ts))
    expect(ts == 1746684800000, ts)
    expect(flcore.unix_ms(800000000, flcore.port_epoch_unix_seconds(1970)) == 800000000000, "1970 port")
    expect(946684800000 + 1 > 946684800000, "mpz compare broken")


# -- envelope formatting of awkward floats and big integers


def envelope_formatting():
    class RAM:
        def __init__(self):
            self.d = {}
            self.lines = []

        def get_i(self, key, default=None):
            return self.d.get(key, default)

        def set_i(self, key, value):
            self.d[key] = value

        def get_s(self, key):
            return self.d.get("s:" + key)

        def set_s(self, key, text):
            self.d["s:" + key] = text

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

    core = flcore.Core(RAM())
    core.init_epoch(1765150000)
    core.enqueue(1765152000000, {"temp_c": 22.61, "humidity_pct": 33.1, "pressure_hpa": 836.9})
    core.enqueue(1765152001000, {"temp_c": 99.95})
    core.enqueue(1765152002000, {"temp_c": -0.004})
    body, seqs, _lines, _acks, _latest = core.build_body("esp32-test", 1765152003950)
    expect('"temp_c":22.61' in body, body)
    expect('"humidity_pct":33.1' in body, body)
    expect('"pressure_hpa":836.9' in body, body)
    expect('"temp_c":99.95' in body, body)
    expect('"temp_c":0.00' in body, f"single precision leak: {body}")
    expect('"ts":1765152000000' in body, body)
    expect('"sent_ts":1765152003950' in body, body)
    expect(seqs == [0, 1, 2], seqs)
    # and the body is valid JSON parsable to integers where they must be integers
    parsed = json.loads(body)
    expect(parsed["readings"][0]["ts"] == 1765152000000, parsed)


# -- NVS + outbox persistence and settling, against the real board storage

NS = "flselftest"
OUT = "selftest-outbox.txt"


def with_board_storage():
    st = storage.NVSStorage(path=OUT, namespace=NS)
    yield st


def nvs_round_trip():
    st = next(with_board_storage())
    st.set_i("probe", 1782000000)
    got = st.get_i("probe")
    expect(got == 1782000000, got)
    st.set_i("probe", -7)
    expect(st.get_i("probe") == -7, "negative")
    expect(st.get_i("never_written") is None, "missing key should read as None")
    st.set_s("js", '["a1","b2"]')
    expect(st.get_s("js") == '["a1","b2"]', st.get_s("js"))


def outbox_persistence_and_settle():
    st = next(with_board_storage())
    core = flcore.Core(st, rand=lambda: 0.5)
    core.init_epoch(1765150000)
    for i in range(3):
        core.enqueue(1765152000000 + i * 1000, {"temp_c": 20 + i, "pressure_hpa": 900})
    expect(core.pending() == 3, core.pending())

    # a new Core over the same storage is a restart: readings and seq survive
    core2 = flcore.Core(next(with_board_storage()), rand=lambda: 0.5)
    expect(core2.pending() == 3, core2.pending())
    expect(core2.epoch == 1765150000, core2.epoch)
    core2.enqueue(1765152003000, {"temp_c": 23})
    _body, seqs, lines, acks, _l = core2.build_body("esp32-test", 1765152004000)
    expect(seqs == [0, 1, 2, 3], seqs)

    # nothing is removed on a 401, everything on the 200 that accounts for it
    outcome, _delay, _ev = core2.on_reply(401, {"ok": False, "error": "unauthorized"}, seqs, lines, acks)
    expect(outcome == "auth" and core2.pending() == 4, (outcome, core2.pending()))
    outcome, _d, _ev = core2.on_reply(200, {"ok": True, "accepted": 3, "duplicate": 1}, seqs, lines, acks)
    expect(outcome == "sent" and core2.pending() == 0, (outcome, core2.pending()))
    core3 = flcore.Core(next(with_board_storage()), rand=lambda: 0.5)
    expect(core3.pending() == 0, "settle did not persist")


def reply_paths_epoch_range_and_commands():
    """Exercises, on the board, the paths that broke under MicroPython before:
    the _g fallback used by every backoff event (B), the full uint32 epoch
    range through its two's-complement NVS packing (G), and the reply/command
    event construction that used dict/list unpacking before it was removed (A)."""
    st = next(with_board_storage())
    core = flcore.Core(st, rand=lambda: 0.5)
    core.init_epoch(1765150000)
    core.enqueue(1765152000000, {"temp_c": 21})
    _body, seqs, lines, acks, _l = core.build_body("esp32-test", 1765152001000)
    # a 401 keeps the readings and formats the backoff through _g
    outcome, _delay, events = core.on_reply(401, {"ok": False, "error": "unauthorized"}, seqs, lines, acks)
    expect(outcome == "auth" and core.pending() == 1, (outcome, core.pending()))
    expect(events[0][1] == "auth_rejected" and events[0][2]["retry_in_s"] == "45", events)
    # the epoch is a uint32 on the wire: the top of the range round-trips
    # through NVS, across a restart
    core.advance_epoch(4294967294, 1765150001)
    expect(core.epoch == 4294967295 == flcore.MAX_EPOCH, core.epoch)
    restarted = flcore.Core(next(with_board_storage()), rand=lambda: 0.5)
    expect(restarted.epoch == 4294967295, restarted.epoch)
    # a stale_epoch reply naming less than ours is epoch_stuck, not a crash
    _b, seqs, lines, acks, _l = restarted.build_body("esp32-test", 1765152002000)
    _o, _d, events = restarted.on_reply(
        200,
        {"ok": True, "accepted": 0, "duplicate": 0, "stale_epoch": 1, "epoch": 3000000000},
        seqs,
        lines,
        acks,
        now_unix_s=1765150002,
    )
    expect(events[0][1] == "epoch_stuck", events)
    expect(restarted.pending() == 1, "a 200 that stored nothing deleted readings")
    # a command applies once, is acked, and its result is _g-formatted
    outcome, _d, events = restarted.on_reply(
        200,
        {
            "ok": True,
            "accepted": 1,
            "duplicate": 0,
            "cmds": [{"id": "selftest-c1", "name": "set_interval", "args": {"seconds": 30}}],
        },
        seqs,
        lines,
        acks,
        now_unix_s=1765150003,
    )
    expect(outcome == "sent", outcome)
    results = [e[2]["result"] for e in events if e[1] == "command"]
    expect(results == ["interval is now 30s"], results)
    expect(restarted.get_interval(None) == 30, restarted.get_interval(None))
    # the epoch did not move while commands were handled
    expect(restarted.epoch == 4294967295, restarted.epoch)
    epoch_restart = flcore.Core(next(with_board_storage()), rand=lambda: 0.5)
    expect(epoch_restart.epoch == 4294967295, epoch_restart.epoch)


def bme280_reading():
    import machine

    i2c = machine.I2C(0, scl=machine.Pin(22), sda=machine.Pin(21), freq=100000)
    sensor = bme280.BME280(i2c)
    v = sensor.read()
    expect(-90 <= v["temp_c"] <= 200, v)
    expect(0 <= v["humidity_pct"] <= 100, v)
    expect(300 <= v["pressure_hpa"] <= 1100, v)
    print(
        f"     reading: temp_c={v['temp_c']:.2f} humidity_pct={v['humidity_pct']:.1f} "
        f"pressure_hpa={v['pressure_hpa']:.1f}"
    )


def cleanup():
    import os

    try:
        os.remove(OUT)
    except OSError:
        pass
    import esp32

    nvs = esp32.NVS(NS)
    for key in ("probe", "js", "seq", "epoch", "interval", "dropped", "skip"):
        try:
            nvs.erase_key(key)
        except OSError:
            pass
    for key in ("acks", "handled"):
        try:
            nvs.erase_key(key)
        except OSError:
            pass
    nvs.commit()


check("auth vectors (schema/vectors/auth.json)", auth_vectors)
check("64-bit clock conversion", clock_64bit)
check("envelope float/integer formatting", envelope_formatting)
check("NVS round trip", nvs_round_trip)
check("outbox persistence and settle", outbox_persistence_and_settle)
check("reply paths, uint32 epoch, commands", reply_paths_epoch_range_and_commands)
check("BME280 reading in sane ranges", bme280_reading)
cleanup()
print(f"selftest: {checks - failures}/{checks} PASS, {failures} FAIL")
if failures:
    raise SystemExit(1)
