"""The ESP32 firmware core (device/esp32/flcore.py), run under CPython and held
to the same vectors and the same protocol implementation as everything else."""

import hashlib
import hmac
import json

import flcore
import pytest
from conftest import VECTORS

from fieldlink import protocol

AUTH = json.loads((VECTORS / "auth.json").read_text())
SECRET = "ab" * 32


class FakeStorage:
    """The storage interface in RAM, with the same semantics as the board's
    NVS + outbox file (including the invisible-to-flcore skip cursor, which
    is a no-op here)."""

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


def make_core(storage=None, **kw):
    kw.setdefault("rand", lambda: 0.5)
    core = flcore.Core(storage or FakeStorage(), **kw)
    core.init_epoch(1_765_150_000)
    return core


def enqueue(core, n, t0=1_765_152_000_000, **values):
    base = {"temp_c": 21.5, **values}
    return [core.enqueue(t0 + i * 1000, base)[0] for i in range(n)]


# ---------------------------------------------------------------------------
# auth
# ---------------------------------------------------------------------------


def test_auth_header_matches_the_shared_vectors():
    for case in AUTH["cases"]:
        got = flcore.auth_header(case["device_secret"], AUTH["device_id"], AUTH["kid"], AUTH["body"])
        assert got == case["authorization"]
        assert "=" not in got and "+" not in got and "/" not in got  # base64url, no padding


@pytest.mark.parametrize(
    "key, msg",
    [
        (b"key", b"The quick brown fox jumps over the lazy dog"),
        (b"k" * 64, b"exactly one block"),
        (b"k" * 100, b"longer than one block, exercised by HMAC key hashing"),
        (b"\x00" * 32, b"\x00" * 100),
        (bytes(range(256)), b""),
    ],
)
def test_hmac_sha256_matches_rfc2104_via_stdlib(key, msg):
    assert flcore.hmac_sha256(key, msg) == hmac.new(key, msg, hashlib.sha256).digest()


def test_sign_agrees_with_the_cpython_implementation_on_any_body():
    body = '{"v":1,"device_id":"d1","readings":[{"seq":0,"ts":1765152000000,"temp_c":21.5}]}'
    assert flcore.auth_header(SECRET, "d1", "k1", body) == protocol.auth_header(SECRET, "d1", "k1", body)
    assert flcore.sign(SECRET, "d1", "k1", body.encode()) == protocol.sign(SECRET, "d1", "k1", body)


# ---------------------------------------------------------------------------
# clock conversion
# ---------------------------------------------------------------------------


def test_port_epoch_conversion_for_both_port_epochs():
    assert flcore.port_epoch_unix_seconds(1970) == 0
    assert flcore.port_epoch_unix_seconds(2000) == 946684800
    with pytest.raises(ValueError):
        flcore.port_epoch_unix_seconds(1980)


def test_unix_ms_is_integer_only_and_exact_past_32_bits():
    ts = flcore.unix_ms(800000000, 946684800)
    assert isinstance(ts, int) and ts == 1_746_684_800_000
    assert flcore.unix_ms(1_765_152_000, 0) == 1_765_152_000_000
    assert flcore.unix_ms(2**40, 0) == 2**40 * 1000  # 2^52, past anything a small int holds


# ---------------------------------------------------------------------------
# float quantising and fixed-point formatting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, decimals, scaled",
    [
        (22.61, 2, 2261),
        (836.9, 1, 8369),
        (99.95, 2, 9995),
        (-0.004, 2, 0),
        (0.0, 2, 0),
        (33.1, 1, 331),
        (21.5, 2, 2150),
        (45.5, 1, 455),
        (-18.2, 1, -182),
    ],
)
def test_quantize(value, decimals, scaled):
    assert flcore.quantize(value, decimals) == scaled


@pytest.mark.parametrize(
    "scaled, decimals, text",
    [
        (2261, 2, "22.61"),
        (8369, 1, "836.9"),
        (9995, 2, "99.95"),
        (0, 2, "0.00"),
        (5, 2, "0.05"),
        (100, 1, "10.0"),
        (-123, 2, "-1.23"),
        (-40, 1, "-4.0"),
        (7, 0, "7"),
    ],
)
def test_fmt_fixed(scaled, decimals, text):
    assert flcore.fmt_fixed(scaled, decimals) == text


# ---------------------------------------------------------------------------
# envelopes: everything the core can produce must pass fieldlink.protocol
# ---------------------------------------------------------------------------


def bodies(*args, **kw):
    core = make_core(**kw.pop("core_kw", {}))
    enqueue(core, *args, **kw)
    while True:
        body, seqs, lines, acks, _ = core.build_body("esp32-test", 1_765_152_999_999)
        if not seqs:
            break
        yield body, core, seqs, lines, acks
        core.on_reply(200, {"ok": True, "accepted": len(seqs), "duplicate": 0}, seqs, lines, acks)


def assert_wire_valid(body):
    parsed_body = protocol.parse_envelope(body)
    assert parsed_body["ok"], body
    assert parsed_body["rejected"] == [], body
    # and the compact form is what the signature covers: no whitespace, no float noise
    assert " " not in body
    return parsed_body["envelope"]


def test_envelope_with_all_fields_this_board_sends():
    ((body, _, _, _, _),) = bodies(1, temp_c=22.61, humidity_pct=33.1, pressure_hpa=836.9)
    env = assert_wire_valid(body)
    [reading] = env["readings"]
    assert reading == {
        "seq": 0,
        "ts": 1_765_152_000_000,
        "temp_c": 22.61,
        "humidity_pct": 33.1,
        "pressure_hpa": 836.9,
    }
    # the single-precision hazard: the wire text holds 22.61, not 22.610001
    assert '"temp_c":22.61' in body and '"pressure_hpa":836.9' in body


def test_envelope_without_optional_fields_and_without_on_mains():
    ((body, _, _, _, _),) = bodies(2, temp_c=-18.2)
    env = assert_wire_valid(body)
    for reading in env["readings"]:
        assert set(reading) == {"seq", "ts", "temp_c"}


def test_envelope_batches_oldest_first():
    out = list(bodies(120, core_kw={"batch_max": 50}))
    assert [len(r["readings"]) for r in (assert_wire_valid(b) for b, *_ in out)] == [50, 50, 20]
    flat = [r["seq"] for b, *_ in out for r in json.loads(b)["readings"]]
    assert flat == list(range(120))


def test_envelope_with_epoch_sent_ts_and_acks():
    storage = FakeStorage()
    core = make_core(storage)
    core._set_list("acks", ["cmdid42"])
    enqueue(core, 1)
    body, _seqs, _lines, _acks, _ = core.build_body("esp32-test", 1_765_152_999_999)
    env = assert_wire_valid(body)
    assert env["epoch"] == 1_765_150_000 and env["sent_ts"] == 1_765_152_999_999
    assert env["acks"] == ["cmdid42"]


def test_envelope_of_awkward_floats_is_valid_and_exact():
    cases = [
        (
            {"temp_c": 22.61, "humidity_pct": 33.1, "pressure_hpa": 836.9},
            ('"temp_c":22.61', '"humidity_pct":33.1', '"pressure_hpa":836.9'),
        ),
        ({"temp_c": 99.95, "pressure_hpa": 1013.2}, ('"temp_c":99.95', '"pressure_hpa":1013.2')),
        ({"temp_c": -0.004}, ('"temp_c":0.00',)),
        ({"temp_c": 20.0, "humidity_pct": 0.0, "pressure_hpa": 300.0}, ('"temp_c":20.00',)),
        ({"temp_c": -90, "humidity_pct": 100.0, "pressure_hpa": 1100}, ('"temp_c":-90.00',)),
        ({"temp_c": 200}, ('"temp_c":200.00',)),
    ]
    core = make_core()
    for i, (values, _) in enumerate(cases):
        core.enqueue(1_765_152_000_000 + i, values)
    body, _seqs, _lines, _acks, _ = core.build_body("esp32-test", 1_765_152_000_100)
    env = assert_wire_valid(body)
    got = [r["temp_c"] for r in env["readings"]]
    assert got == [22.61, 99.95, 0.0, 20.0, -90.0, 200.0]
    for _values, fragments in cases:
        for fragment in fragments:
            assert fragment in body


def test_build_body_respects_the_byte_cap():
    core = make_core(batch_max=100)
    enqueue(core, 200)
    one, seqs1, *_ = core.build_body("esp32-test", 1_765_152_999_999, max_bytes=250)
    two, seqs2, *_ = core.build_body("esp32-test", 1_765_152_999_999, max_bytes=64 * 1024)
    assert len(seqs1) < 10 and len(one.encode()) <= 250
    assert seqs2 == list(range(100)) and len(two.encode()) <= 64 * 1024


def test_build_body_refuses_a_reading_that_alone_overflows():
    core = make_core()
    enqueue(core, 1)
    body, seqs, *_ = core.build_body("esp32-test", 1_765_152_999_999, max_bytes=60)
    assert body is None and seqs == [] and core.pending() == 1


# ---------------------------------------------------------------------------
# seq and epoch across restarts
# ---------------------------------------------------------------------------


def test_seq_is_monotonic_across_restart():
    storage = FakeStorage()
    core = make_core(storage)
    enqueue(core, 5)
    assert storage.get_i("seq") == 5
    restarted = flcore.Core(storage, rand=lambda: 0.5)
    vals, _ = restarted.enqueue(1_765_152_005_000, {"temp_c": 20})
    assert vals[0] == 5
    assert restarted.epoch == core.epoch


def test_epoch_is_created_once_and_kept():
    storage = FakeStorage()
    first = make_core(storage)
    second = flcore.Core(storage, rand=lambda: 0.5)
    second.init_epoch(1_800_000_000)  # a second boot must not re-date the epoch
    assert second.epoch == first.epoch == 1_765_150_000


def test_epoch_round_trips_the_full_u32_wire_range():
    """NVS holds signed int32; the wire allows epochs to 2**32 - 1 and the
    backend can name any of them in a stale_epoch reply."""
    storage = FakeStorage()
    core = flcore.Core(storage, rand=lambda: 0.5)
    core.init_epoch(4_294_967_290)  # beyond int32: stored two's-complement
    assert core.epoch == 4_294_967_290
    assert flcore.Core(storage, rand=lambda: 0.5).epoch == 4_294_967_290
    core.advance_epoch(flcore.MAX_EPOCH - 1, 1)
    assert core.epoch == flcore.MAX_EPOCH
    with pytest.raises(ValueError, match="wire range"):
        flcore.Core(FakeStorage(), rand=lambda: 0.5).init_epoch(flcore.MAX_EPOCH + 1)


def test_stale_epoch_at_the_top_of_the_wire_range():
    core = make_core()
    enqueue(core, 1)
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    outcome, _d, _e = core.on_reply(
        200,
        {"ok": True, "accepted": 0, "duplicate": 0, "stale_epoch": 1, "epoch": 3_000_000_000},
        seqs,
        lines,
        acks,
        now_unix_s=1,
    )
    assert outcome == "retry" and core.epoch == 3_000_000_001
    assert flcore.Core(core.st, rand=lambda: 0.5).epoch == 3_000_000_001


def test_seq_is_reconciled_from_the_outbox_after_an_unclean_shutdown():
    """The power-cut case: the file is one seq ahead of the counter. Never
    hand that seq to a different reading (see test_storage_faults.py)."""
    storage = FakeStorage()
    core = make_core(storage)
    enqueue(core, 2)
    storage.append_line("[2,1765152002000,2200,null,null]")  # appended; the seq commit never landed
    assert storage.get_i("seq") == 2
    restarted = flcore.Core(storage, rand=lambda: 0.5)
    vals, _ = restarted.enqueue(1_765_152_003_000, {"temp_c": 23})
    assert vals[0] == 3
    assert [json.loads(text)[0] for text in restarted.st.iter_lines()] == [0, 1, 2, 3]


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({"ok": True, "accepted": 2, "duplicate": 0}, "ok"),
        ({"ok": True, "accepted": 0, "duplicate": 2}, "ok"),
        ({"ok": True}, "transient"),  # parses, but accounts for nothing
        ({"accepted": 2, "duplicate": 0}, "transient"),
        ({"ok": "true", "accepted": 2, "duplicate": 0}, "transient"),
        ({"ok": True, "accepted": 2.0, "duplicate": 0}, "transient"),
        (None, "transient"),  # body never made it intact
        ("not even a dict", "transient"),
        ({"ok": True, "accepted": 0, "duplicate": 0, "stale_epoch": 3, "epoch": 9}, "stale_epoch"),
    ],
)
def test_classify_200_only_ok_when_the_reply_accounts_for_the_batch(reply, expected):
    assert flcore.classify_reply(200, reply) == expected


# ---------------------------------------------------------------------------
# outbox: order, bound, persistence, removal only on accounted readings
# ---------------------------------------------------------------------------


def test_outbox_is_bounded_and_drops_are_counted():
    core = make_core(max_outbox=10)
    dropped_total = 0
    for i in range(25):
        _vals, dropped_now = core.enqueue(1_765_152_000_000 + i, {"temp_c": 20})
        dropped_total += dropped_now
    assert dropped_now == 1  # every enqueue past the bound drops one oldest
    assert dropped_total == 15 and core.dropped() == 15 and core.pending() == 10
    _body, seqs, *_ = core.build_body("esp32-test", None)
    assert seqs == list(range(15, 25))


def test_outbox_survives_a_restart_in_order():
    storage = FakeStorage()
    core = make_core(storage)
    vals = enqueue(core, 4)
    assert vals == [[i, 1_765_152_000_000 + i * 1000, 2150, None, None] for i in range(4)]
    restarted = flcore.Core(storage, rand=lambda: 0.5)
    _b, seqs, lines, _a, _l = restarted.build_body("esp32-test", None)
    assert seqs == [0, 1, 2, 3]
    assert lines == storage.lines


@pytest.mark.parametrize(
    "status, reply",
    [
        (200, {"ok": True, "accepted": 0, "duplicate": 0, "stale_epoch": 3, "epoch": 1_800_000_000}),
        (401, {"ok": False, "error": "unauthorized"}),
        (403, {"ok": False, "error": "device_disabled"}),
        (429, {"ok": False, "error": "slow_down"}),
        (503, {"ok": False, "error": "actor_unavailable"}),
        (0, None),
    ],
)
def test_readings_are_kept_until_the_reply_accounts_for_them(status, reply):
    core = make_core()
    enqueue(core, 3)
    _body, seqs, lines, acks, _ = core.build_body("esp32-test", 1)
    outcome, _delay, _events = core.on_reply(status, reply, seqs, lines, acks, now_unix_s=1_800_000_000)
    assert outcome != "sent"
    assert core.pending() == 3


def test_a_200_settles_every_reading_it_accounts_for_including_individual_rejects():
    core = make_core()
    enqueue(core, 3)
    _body, seqs, lines, acks, _ = core.build_body("esp32-test", 1)
    reply = {
        "ok": True,
        "accepted": 2,
        "duplicate": 0,
        "rejected": [{"seq": seqs[1], "reason": "temp_c out of range [-90, 200]"}],
    }
    outcome, _delay, events = core.on_reply(200, reply, seqs, lines, acks)
    assert outcome == "sent" and core.pending() == 0
    assert ("error", "dead_letter", {"seq": seqs[1], "reason": "temp_c out of range [-90, 200]"}) in events


# ---------------------------------------------------------------------------
# reply classes
# ---------------------------------------------------------------------------


def test_auth_failure_keeps_everything_and_backs_off_long():
    class Sequence:
        def __init__(self):
            self.calls = 0

        def __call__(self):
            self.calls += 1
            return 0.5

    core = make_core()
    core._rand = Sequence()
    enqueue(core, 3)
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    outcome, delay, events = core.on_reply(403, {"ok": False, "error": "device_disabled"}, seqs, lines, acks)
    assert outcome == "auth" and 30 <= delay <= 60 and core.pending() == 3
    assert events[0][1] == "auth_rejected" and events[0][2]["error"] == "device_disabled"
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    _o, delay2, _e = core.on_reply(403, {"ok": False, "error": "device_disabled"}, seqs, lines, acks)
    assert 60 <= delay2 <= 120


def test_transient_backoff_grows_jittered_capped_and_success_resets():
    delays = []
    core = make_core()
    enqueue(core, 1)
    for failures in range(1, 8):
        _, seqs, lines, acks, _ = core.build_body("d1", 1)
        o, delay, _ = core.on_reply(0, None, seqs, lines, acks, transport_error="connect: timed out")
        assert o == "retry" and core.pending() == 1
        delays.append(delay)
        ceiling = min(300.0, 1.0 * 2 ** (failures - 1))
        assert ceiling / 2 <= delay <= ceiling
    assert delays[-1] > delays[0] * 8
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    core.on_reply(200, {"ok": True, "accepted": 1, "duplicate": 0}, seqs, lines, acks)
    enqueue(core, 1)
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    _o, delay, _ = core.on_reply(0, None, seqs, lines, acks, transport_error="x")
    assert delay <= 1.0  # back at the base after a success


def _try(core, fail_stage=None):
    """One send attempt: returns the seqs it carried. fail_stage=None means a 200 for all of it."""
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    if fail_stage is None:
        core.on_reply(200, {"ok": True, "accepted": len(seqs), "duplicate": 0}, seqs, lines, acks)
    else:
        _o, _d, events = core.on_reply(
            0, None, seqs, lines, acks, transport_error="[Errno 116] ETIMEDOUT", transport_stage=fail_stage
        )
        assert events[0][1] == "send_failed"
        if fail_stage == "io" and len(seqs) > 1:
            assert events[0][2]["next_batch_max"] == max(1, len(seqs) // 2)
        else:
            assert "next_batch_max" not in events[0][2]
    return seqs


def test_a_large_request_that_fails_with_the_connection_up_is_retried_smaller():
    # Seen on the board: a 20-reading request that could not leave was retried at full size
    # for ever, so a backlog never drained. Each such failure now halves the next batch.
    core = make_core(batch_max=20)
    enqueue(core, 100)
    assert len(_try(core, "io")) == 20
    assert len(_try(core, "io")) == 10
    assert len(_try(core, "io")) == 5
    assert len(_try(core, "io")) == 2
    assert len(_try(core, "io")) == 1
    assert len(_try(core, "io")) == 1  # never below one reading
    assert core.pending() == 100, "a failed request must not remove anything"
    # The size that failed is not retried at once (on the board that cost 200 s a time): the
    # batch doubles only after BATCH_REGROW_AFTER successes in a row at the smaller size.
    again = flcore.BATCH_REGROW_AFTER
    sent = []
    sizes = []
    while core.pending():
        seqs = _try(core)
        sizes.append(len(seqs))
        sent += seqs
    assert sizes[:again] == [1] * again
    assert sizes[again : 2 * again] == [2] * again
    assert sizes[2 * again] == 4
    assert sent == list(range(100)), "oldest first, nothing skipped or repeated"


def test_the_count_towards_a_larger_batch_means_in_a_row():
    core = make_core(batch_max=20)
    enqueue(core, 400)
    assert len(_try(core, "io")) == 20
    for _ in range(flcore.BATCH_REGROW_AFTER - 1):
        assert len(_try(core)) == 10
    # One short of the count, then two requests that got no 200: a failed handshake and a 503.
    assert len(_try(core, "tls")) == 10
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    core.on_reply(503, {"ok": False, "error": "actor_unavailable"}, seqs, lines, acks)
    assert len(_try(core)) == 10
    assert len(_try(core)) == 10, "one success after a break is not twenty in a row"


def test_a_memory_budget_can_lower_the_batch_but_never_raise_it():
    # The board passes max_readings=37 or so when memory is plentiful. That must not undo a
    # smaller limit set for another reason.
    core = make_core(batch_max=20)
    enqueue(core, 100)
    _, seqs, _, _, _ = core.build_body("d1", 1, max_readings=37)
    assert len(seqs) == 20, "the core's own maximum still applies"
    _, seqs, _, _, _ = core.build_body("d1", 1, max_readings=7)
    assert len(seqs) == 7
    _, seqs, _, _, _ = core.build_body("d1", 1, max_readings=0)
    assert len(seqs) == 1, "never below one reading"
    # After a failed large request the halved size holds...
    assert len(_try(core, "io")) == 20
    _, seqs, _, _, _ = core.build_body("d1", 1, max_readings=37)
    assert len(seqs) == 10
    # ...and after a 400 against a batch, one reading per request holds.
    _, seqs, lines, acks, _ = core.build_body("d1", 1, max_readings=37)
    core.on_reply(400, {"ok": False, "error": "invalid_envelope"}, seqs, lines, acks)
    _, seqs, _, _, _ = core.build_body("d1", 1, max_readings=37)
    assert len(seqs) == 1


def test_a_failure_at_the_reduced_size_starts_the_count_again():
    core = make_core(batch_max=20)
    enqueue(core, 600)
    assert len(_try(core, "io")) == 20
    for _ in range(flcore.BATCH_REGROW_AFTER - 1):
        assert len(_try(core)) == 10
    assert len(_try(core, "io")) == 10  # one short of the count: halved again, count restarts
    for _ in range(flcore.BATCH_REGROW_AFTER):
        assert len(_try(core)) == 5
    assert len(_try(core)) == 10
    for _ in range(flcore.BATCH_REGROW_AFTER - 1):
        assert len(_try(core)) == 10
    assert len(_try(core)) == 20  # back at the maximum, and it stays there
    assert len(_try(core)) == 20


def test_failures_before_the_connection_is_up_do_not_shrink_the_batch():
    core = make_core(batch_max=20)
    enqueue(core, 30)
    for stage in ("dns", "connect", "tls", None):
        if stage is not None:
            assert len(_try(core, stage)) == 20
    # a transient HTTP status is not a size problem either
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    core.on_reply(503, {"ok": False, "error": "actor_unavailable"}, seqs, lines, acks)
    assert len(_try(core)) == 20


def test_backoff_equal_jitter_never_below_half_ceiling():
    # A mutation that removes the lower half (delay = rand() * ceiling)
    # returns 0 when rand() == 0. The correct "equal jitter" formula
    # always returns at least ceiling / 2.
    assert flcore.backoff_delay(1, 1.0, 300.0, lambda: 0.0, floor=0.0) == 0.5
    assert flcore.backoff_delay(3, 2.0, 300.0, lambda: 0.0, floor=0.0) == 4.0


def test_retry_after_is_honoured_as_a_floor():
    core = make_core()
    enqueue(core, 1)
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    _o, delay, _ = core.on_reply(
        503, {"ok": False, "error": "actor_unavailable", "retry_after": "30"}, seqs, lines, acks
    )
    assert delay >= 30
    assert core.pending() == 1


def test_stale_epoch_advances_past_the_backend_epoch_and_resends():
    core = make_core()
    enqueue(core, 3)
    old = core.epoch
    on_record = old + 5_000_000
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    outcome, delay, events = core.on_reply(
        200,
        {"ok": True, "accepted": 0, "duplicate": 0, "stale_epoch": 3, "epoch": on_record},
        seqs,
        lines,
        acks,
        now_unix_s=on_record - 10,
    )
    assert outcome == "retry" and delay is None  # send again at once
    assert core.pending() == 3 and core.epoch == on_record + 1
    assert events[0][1] == "epoch_advanced" and events[0][2]["server_epoch"] == on_record
    body, seqs, lines, acks, _ = core.build_body("d1", 1)
    assert json.loads(body)["epoch"] == on_record + 1
    outcome, _d, _e = core.on_reply(200, {"ok": True, "accepted": 3, "duplicate": 0}, seqs, lines, acks)
    assert outcome == "sent" and core.pending() == 0


@pytest.mark.parametrize(
    "reply",
    [
        {"ok": True, "stale_epoch": 1, "epoch": flcore.MAX_EPOCH},
        {"ok": True, "stale_epoch": 1},
        {"ok": True, "stale_epoch": 1, "epoch": "like a string"},
    ],
)
def test_stale_epoch_it_cannot_act_on_keeps_readings_and_backs_off(reply):
    core = make_core()
    enqueue(core, 1)
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    outcome, delay, events = core.on_reply(200, reply, seqs, lines, acks, now_unix_s=1)
    assert outcome == "retry" and delay is not None and delay >= 30
    assert core.pending() == 1 and events[0][1] == "epoch_stuck"


def test_rejected_batch_is_bisected_and_a_systemic_400_commits_nothing():
    core = make_core(batch_max=10)
    enqueue(core, 6)
    bad = {"ok": False, "error": "schema", "details": ["boom"], "req_id": "r1"}

    _body, seqs, lines, acks, _ = core.build_body("d1", 1)
    assert outcome_of(core, 400, bad, seqs, lines, acks) == "rejected"
    # isolation: one reading per request; first two singles dead-letter
    for expected_pending in (5, 4):
        _body, seqs, lines, acks, _ = core.build_body("d1", 1)
        assert len(seqs) == 1
        assert outcome_of(core, 400, bad, seqs, lines, acks) == "rejected"
        assert core.pending() == expected_pending
    # the third 400 in a row says the request itself is at fault: take the
    # two condemned readings back and slow down; nothing may be deleted
    _body, seqs, lines, acks, _ = core.build_body("d1", 1)
    outcome, delay, events = core.on_reply(400, bad, seqs, lines, acks)
    assert outcome == "retry" and delay >= 30
    assert core.pending() == 6
    assert events[0][1] == "rejected_systemic" and events[0][2]["revived"] == 2
    # and it sends the whole backlog again once the outage clears
    _body, seqs, lines, acks, _ = core.build_body("d1", 1)
    assert seqs == [0, 1, 2, 3, 4, 5]
    outcome, _d, _e = core.on_reply(200, {"ok": True, "accepted": 6, "duplicate": 0}, seqs, lines, acks)
    assert outcome == "sent" and core.pending() == 0


def outcome_of(core, status, reply, seqs, lines, acks):
    return core.on_reply(status, reply, seqs, lines, acks)[0]


def test_a_single_rejected_reading_is_dead_lettered_and_isolation_ends():
    core = make_core()
    enqueue(core, 3)
    bad = {"ok": False, "error": "schema", "details": ["seq 0 is cursed"], "req_id": "r9"}
    _body, seqs, lines, acks, _ = core.build_body("d1", 1)
    core.on_reply(400, bad, seqs, lines, acks)
    _body, seqs, lines, acks, _ = core.build_body("d1", 1)
    outcome, _d, events = core.on_reply(400, bad, seqs, lines, acks)
    assert outcome == "rejected"
    assert (
        "error",
        "dead_letter",
        {"seq": 0, "reason": "400 schema: seq 0 is cursed", "req_id": "r9"},
    ) in events
    _body, seqs, lines, acks, _ = core.build_body("d1", 1)
    assert len(seqs) == 1  # still isolating the batch that failed
    core.on_reply(200, {"ok": True, "accepted": 1, "duplicate": 0}, seqs, lines, acks)
    _body, seqs, lines, acks, _ = core.build_body("d1", 1)
    assert len(seqs) == 1  # the last one of the original three
    core.on_reply(200, {"ok": True, "accepted": 1, "duplicate": 0}, seqs, lines, acks)
    # isolation over: the next backlog batches again
    enqueue(core, 4)
    _body, seqs, _l, _a, _x = core.build_body("d1", 1)
    assert len(seqs) == 4


# ---------------------------------------------------------------------------
# downlink commands
# ---------------------------------------------------------------------------


def report(core, cmds=("cmd",)):
    enqueue(core, 1)
    _, seqs, lines, acks, _ = core.build_body("d1", 1)
    reply = {"ok": True, "accepted": 1, "duplicate": 0, "cmds": list(cmds)}
    return core.on_reply(200, reply, seqs, lines, acks)[2]


def test_set_interval_is_applied_once_persisted_and_acked():
    storage = FakeStorage()
    core = make_core(storage)
    cmd = {"id": "c0ffee123456", "name": "set_interval", "args": {"seconds": 60}}
    events = report(core, [cmd])
    assert (
        "info",
        "command",
        {
            "id": "c0ffee123456",
            "name": "set_interval",
            "args": {"seconds": 60},
            "result": "interval is now 60s",
        },
    ) in events
    assert core.get_interval(None) == 60 == storage.get_i("interval") / 10
    # the ack rides the next envelope
    enqueue(core, 1)
    body, _s, _l, acks, _ = core.build_body("d1", 1)
    assert json.loads(body)["acks"] == ["c0ffee123456"]
    # re-delivery does not re-apply, but is acked again
    core2_events = report(core, [cmd])
    assert [e for e in core2_events if e[1] == "command"] == []
    assert core.get_interval(None) == 60
    # a restarted core remembers it handled the command
    restarted = flcore.Core(storage, rand=lambda: 0.5)
    assert [e for e in report(restarted, [cmd]) if e[1] == "command"] == []
    # and once the backend has seen the ack (a 200 carrying it), it stops re-sending
    _, _seqs, _lines, acks, _ = restarted.build_body("d1", 1)
    assert acks == ["c0ffee123456"]


def test_acks_are_cleared_once_the_backend_has_seen_them():
    storage = FakeStorage()
    core = make_core(storage)
    report(core, [{"id": "a1", "name": "ping", "args": {}}])
    enqueue(core, 1)
    body, seqs, lines, acks, _ = core.build_body("d1", 1)
    assert json.loads(body)["acks"] == ["a1"]
    core.on_reply(200, {"ok": True, "accepted": 1, "duplicate": 0}, seqs, lines, acks)
    enqueue(core, 1)
    body, _s, _l, acks, _ = core.build_body("d1", 1)
    assert acks == [] and "acks" not in json.loads(body)


def test_interval_command_is_clamped_and_other_commands_acked():
    storage = FakeStorage()
    core = make_core(storage)
    events = report(
        core,
        [
            {"id": "a1", "name": "set_interval", "args": {"seconds": 0.001}},
            {"id": "a2", "name": "self_destruct", "args": {}},
            {"id": "a3", "name": "set_interval", "args": {"seconds": "soon"}},
            {"id": "a4", "name": "ping", "args": {}},
        ],
    )
    results = {e[2]["id"]: e[2]["result"] for e in events if e[1] == "command"}
    assert results == {
        "a1": "interval is now 1s",
        "a2": "ignored: unsupported command",
        "a3": "ignored: seconds must be a number",
        "a4": "pong",
    }
    assert core.get_interval(None) == 1.0
    assert core._get_list("acks") == ["a1", "a2", "a3", "a4"]


def test_bool_is_not_an_interval_and_acks_are_capped_on_the_wire():
    core = make_core()
    assert core._apply_command("set_interval", {"seconds": True}) == "ignored: seconds must be a number"
    core._set_list("acks", [f"a{i:02d}" for i in range(40)])
    _b, _s, _l, acks, _ = core.build_body("d1", 1)
    assert acks == [f"a{i:02d}" for i in range(32)]


# ---------------------------------------------------------------------------
# input validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "values, fragment",
    [
        ({"humidity_pct": 40}, "temp_c is required"),
        ({"temp_c": "hot"}, "temp_c must be a number"),
        ({"temp_c": True}, "temp_c must be a number"),
        ({"temp_c": float("nan")}, "temp_c must be a number"),
        ({"temp_c": 201}, "temp_c out of range"),
        ({"temp_c": 20, "humidity_pct": 100.1}, "humidity_pct out of range"),
        ({"temp_c": 20, "pressure_hpa": 299.9}, "pressure_hpa out of range"),
    ],
)
def test_value_error_names_the_problem(values, fragment):
    assert fragment in flcore.value_error(values)
    core = make_core()
    with pytest.raises(ValueError, match=fragment.replace("[", r"\[").replace("]", r"\]")):
        core.enqueue(1, values)
    assert core.pending() == 0 and core.st.get_i("seq", 0) == 0  # no seq burned, nothing stored
