"""Agent behaviour against a scripted uplink: no network, no sleeping."""

import json
import random
import threading
import time

import pytest

from fieldlink import netpath, protocol
from fieldlink.agent import Agent, AgentConfig
from fieldlink.sensors import SensorError
from fieldlink.store import Store
from fieldlink.transport import Result, TransportError

SECRET = "ab" * 32


class FakeSensor:
    def __init__(self):
        self.values = {"temp_c": 21.5, "on_mains": True, "battery_pct": 90.0}
        self.fail = False

    def read(self):
        if self.fail:
            raise SensorError("sensor unplugged")
        return dict(self.values)

    def describe(self):
        return "fake"


class FakeUplink:
    """Answers from a script; records what was sent."""

    def __init__(self):
        self.script = []
        self.sent = []
        self.closed = 0

    def post(self, path, body, headers=None):
        self.sent.append({"path": path, "body": json.loads(body), "raw": body.decode(), "headers": headers})
        step = self.script.pop(0) if self.script else (200, None)
        if isinstance(step, Exception):
            raise step
        status, reply, *rest = step
        if reply is None:
            n = len(self.sent[-1]["body"]["readings"])
            reply = {"ok": True, "accepted": n, "duplicate": 0}
        return Result(
            status=status,
            headers=rest[0] if rest else {},
            body=json.dumps(reply).encode(),
            wire_up=400,
            wire_down=200,
            body_up=len(body),
            t_dns_ms=None,
            t_connect_ms=None,
            t_tls_ms=None,
            t_ttfb_ms=5,
            t_total_ms=6,
            new_connection=False,
            session_reused=False,
            tls_version=None,
        )

    def close(self):
        self.closed += 1


class Harness:
    def __init__(self, tmp_path, **cfg):
        self.now = 1_765_152_000.0
        self.mono = 100.0
        self.logs = []
        self.route = netpath.Route("172.20.10.1", "en0")
        self.sensor = FakeSensor()
        self.uplink = FakeUplink()
        self.store = Store(tmp_path / "state.db", now=lambda: self.now)
        self.agent = Agent(
            AgentConfig(ingest_url="http://test", device_id="d1", device_secret=SECRET, **cfg),
            self.sensor,
            self.store,
            uplink=self.uplink,
            log=lambda level, evt, **f: self.logs.append((level, evt, f)),
            clock=lambda: self.now,
            monotonic=lambda: self.mono,
            route=lambda: self.route,
            rng=random.Random(7),
        )

    def advance(self, seconds):
        self.now += seconds
        self.mono += seconds

    def events(self, name):
        return [f for _, evt, f in self.logs if evt == name]

    def sample(self, n=1):
        for _ in range(n):
            self.agent.sample()
            self.advance(10)


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def test_sample_then_send_signed(h):
    h.sample()
    assert h.agent.flush() == "sent"
    sent = h.uplink.sent[0]
    assert sent["path"] == "/v1/telemetry"
    assert sent["body"]["device_id"] == "d1"
    assert sent["body"]["epoch"] == h.store.epoch
    assert sent["body"]["readings"] == [
        {"seq": 0, "ts": 1_765_152_000_000, "temp_c": 21.5, "on_mains": True, "battery_pct": 90.0}
    ]
    # The signature covers exactly the bytes that were sent.
    assert sent["headers"]["authorization"] == protocol.auth_header(SECRET, "d1", "k1", sent["raw"])
    assert h.store.pending() == 0
    assert h.agent.flush() == "empty"


def test_sensor_failure_skips_the_sample_instead_of_inventing_one(h):
    h.sensor.fail = True
    assert h.agent.sample() is None
    assert h.store.pending() == 0 and h.store.next_seq == 0
    assert h.events("sample_failed")
    h.sensor.fail = False
    h.sensor.values["temp_c"] = 999  # a glitching sensor
    assert h.agent.sample() is None
    assert h.events("sample_invalid")


def test_dead_zone_backlog_is_kept_then_drained_oldest_first_in_batches(tmp_path):
    h = Harness(tmp_path, batch_max=50)
    h.uplink.script = [TransportError("connect", "network unreachable")] * 3
    for _ in range(3):
        h.sample()
        assert h.agent.flush() == "retry"
        h.advance(600)  # well past any backoff
    h.sample(117)
    assert h.store.pending() == 120

    outcomes = []
    while (out := h.agent.flush()) == "sent":
        outcomes.append(out)
    assert len(outcomes) == 3
    batches = [[r["seq"] for r in s["body"]["readings"]] for s in h.uplink.sent[3:]]
    assert [len(b) for b in batches] == [50, 50, 20]
    assert [s for b in batches for s in b] == list(range(120))
    # Readings keep the time they were sampled, not the time they were finally sent.
    first = h.uplink.sent[3]["body"]
    assert first["readings"][0]["ts"] == 1_765_152_000_000
    assert first["sent_ts"] > first["readings"][0]["ts"] + 1_000_000
    assert h.store.pending() == 0


def test_backoff_grows_and_blocks_sending_until_it_expires(h):
    h.sample()
    delays = []
    for _ in range(6):
        h.uplink.script = [TransportError("connect", "timed out")]
        assert h.agent.flush() == "retry"
        delay = h.events("send_failed")[-1]["retry_in_s"]
        delays.append(delay)
        assert h.agent.flush() == "waiting"  # no request while backing off
        h.advance(delay + 0.1)
    assert len(h.uplink.sent) == 6
    assert delays[0] <= 1.0 and delays[-1] > delays[0] * 8
    assert all(d <= 300 for d in delays)
    assert h.agent.flush() == "sent"  # the reading was never dropped


def test_503_honours_retry_after(h):
    h.sample()
    h.uplink.script = [(503, {"ok": False, "error": "actor_unavailable"}, {"retry-after": "30"})]
    assert h.agent.flush() == "retry"
    assert h.events("send_failed")[-1]["retry_in_s"] >= 30
    assert h.store.pending() == 1


def test_lost_response_means_the_reading_is_sent_again(h):
    h.sample()
    h.uplink.script = [
        TransportError("recv", "connection reset"),
        (200, {"ok": True, "accepted": 0, "duplicate": 1}),
    ]
    assert h.agent.flush() == "retry"
    h.advance(5)
    assert h.agent.flush() == "sent"
    assert [s["body"]["readings"][0]["seq"] for s in h.uplink.sent] == [0, 0]
    assert h.store.pending() == 0  # a duplicate answer settles it just the same


def test_rejected_batch_is_bisected_to_isolate_the_bad_reading(tmp_path):
    h = Harness(tmp_path, batch_max=10)
    h.sample(4)
    h.uplink.script = [
        (400, {"ok": False, "error": "schema", "details": ["boom"]}),  # the batch of 4
        (200, None),
        (400, {"ok": False, "error": "schema", "details": ["seq 1 is cursed"], "req_id": "r1"}),
        (200, None),
        (200, None),
    ]
    outcomes = [h.agent.flush() for _ in range(5)]
    assert outcomes == ["rejected", "sent", "rejected", "sent", "sent"]
    assert [len(s["body"]["readings"]) for s in h.uplink.sent] == [4, 1, 1, 1, 1]
    assert h.store.pending() == 0
    assert [(d["seq"], d["reason"]) for d in h.store.dead_letters()] == [(1, "400 schema: seq 1 is cursed")]
    # Isolation mode ends: the next backlog goes out as a batch again.
    h.sample(3)
    h.agent.flush()
    assert len(h.uplink.sent[-1]["body"]["readings"]) == 3


def test_per_reading_rejections_in_a_200_are_dead_lettered(h):
    h.sample(3)
    h.uplink.script = [
        (
            200,
            {
                "ok": True,
                "accepted": 2,
                "duplicate": 0,
                "rejected": [{"seq": 1, "reason": "temp_c out of range"}],
            },
        )
    ]
    assert h.agent.flush() == "sent"
    assert h.store.pending() == 0
    assert [d["seq"] for d in h.store.dead_letters()] == [1]


def test_auth_failure_keeps_every_reading_and_backs_off_for_a_long_time(h):
    h.sample(3)
    h.uplink.script = [(401, {"ok": False, "error": "unauthorized", "req_id": "abc"})]
    assert h.agent.flush() == "auth"
    assert h.store.pending() == 3
    assert h.store.dead_letters() == []
    assert h.events("auth_rejected")[0]["retry_in_s"] >= 30
    assert h.agent.flush() == "waiting"
    h.advance(120)
    assert h.agent.flush() == "sent"  # after re-provisioning, nothing was lost


def test_require_cellular_refuses_to_send_over_another_path(tmp_path):
    h = Harness(tmp_path, require_cellular=True)
    h.route = netpath.Route("10.0.0.1", "en0")  # the laptop rejoined home Wi-Fi
    h.sample()
    assert h.agent.flush() == "blocked"
    assert h.uplink.sent == []
    assert h.uplink.closed == 1  # an existing connection over the old path is not reused
    assert h.events("path_blocked")[0]["route"] == "gateway 10.0.0.1 via en0"
    h.advance(10)
    assert h.agent.flush() == "blocked"
    assert len(h.events("path_blocked")) == 1  # logged once, not every attempt

    h.route = netpath.Route("172.20.10.1", "en0")
    h.advance(10)
    assert h.agent.flush() == "sent"
    assert h.events("path_ok")


def test_commands_are_applied_once_and_acked_until_the_backend_stops_sending(h):
    cmd = {"id": "c0ffee123456", "name": "set_interval", "args": {"seconds": 60}}
    h.sample()
    h.uplink.script = [(200, {"ok": True, "accepted": 1, "duplicate": 0, "cmds": [cmd]})]
    h.agent.flush()
    assert h.agent.interval_s == 60
    assert h.store.get_setting("interval_s") == 60

    # The ack rides on the next request; the backend re-sends the command anyway
    # (its redelivery timer fired before the ack arrived).
    h.agent.interval_s = 5  # if the command were applied twice this would be overwritten
    h.sample()
    h.uplink.script = [(200, {"ok": True, "accepted": 1, "duplicate": 0, "cmds": [cmd]})]
    h.agent.flush()
    assert h.uplink.sent[-1]["body"]["acks"] == ["c0ffee123456"]
    assert h.agent.interval_s == 5
    assert len(h.events("command")) == 1

    h.sample()
    h.agent.flush()
    assert h.uplink.sent[-1]["body"]["acks"] == ["c0ffee123456"]  # re-acked because it was re-delivered
    h.sample()
    h.agent.flush()
    assert "acks" not in h.uplink.sent[-1]["body"]


def test_interval_command_is_clamped_and_unknown_commands_are_acked(h):
    h.sample()
    h.uplink.script = [
        (
            200,
            {
                "ok": True,
                "accepted": 1,
                "duplicate": 0,
                "cmds": [
                    {"id": "a1", "name": "set_interval", "args": {"seconds": 0.001}},
                    {"id": "a2", "name": "self_destruct", "args": {}},
                    {"id": "a3", "name": "set_interval", "args": {"seconds": "soon"}},
                ],
            },
        )
    ]
    h.agent.flush()
    assert h.agent.interval_s == 1.0
    assert h.store.get_setting("acks") == ["a1", "a2", "a3"]
    assert [e["result"] for e in h.events("command")][1] == "ignored: unsupported command"


def real_time_agent(tmp_path, uplink, sensor=None, **cfg):
    """An agent on the real clock, for the threaded run loop. The interval is set
    after construction so tests can run faster than the configured minimum."""
    logs = []
    store = Store(tmp_path / "state.db")
    agent = Agent(
        AgentConfig(ingest_url="http://test", device_id="d1", device_secret=SECRET, **cfg),
        sensor or FakeSensor(),
        store,
        uplink=uplink,
        log=lambda level, evt, **f: logs.append((level, evt, f)),
        rng=random.Random(7),
    )
    agent.interval_s = 0.02
    return agent, store, logs


def test_run_loop_samples_sends_and_stops(tmp_path):
    uplink = FakeUplink()
    agent, store, logs = real_time_agent(tmp_path, uplink)
    agent.run(max_samples=5)
    assert agent.stats["samples"] == 5 and agent.stats["sent"] == 5
    seqs = [r["seq"] for s in uplink.sent for r in s["body"]["readings"]]
    assert seqs == [0, 1, 2, 3, 4]
    assert store.pending() == 0
    events = [evt for _, evt, _ in logs]
    assert events[0] == "agent_start" and events[-1] == "agent_stop"
    assert uplink.closed == 1


def test_a_blocked_send_does_not_stop_the_sampler(tmp_path):
    # A dead zone: every send hangs for a while and then fails. Sampling is on
    # its own thread, so the readings for that stretch exist and are queued.
    #
    # The proof is that the sampler takes readings while a send is in progress.
    # Each side waits on the other, not on the clock, so a slow machine changes
    # how long the test takes and not what it shows. (It used to assert that ten
    # samples took under a second, which a loaded CI runner did not manage.)
    send_in_progress = threading.Event()
    taken_during_send = []

    class Stuck(FakeUplink):
        def post(self, path, body, headers=None):
            seen = len(sensor.read_at)
            send_in_progress.set()
            give_up = time.monotonic() + 10
            while len(sensor.read_at) < min(seen + 2, 10) and time.monotonic() < give_up:
                time.sleep(0.005)
            taken_during_send.append(len(sensor.read_at) - seen)
            raise TransportError("connect", "timed out")

    class Timed(FakeSensor):
        def __init__(self):
            super().__init__()
            self.read_at = []

        def read(self):
            if self.read_at:
                # Every reading after the first waits until a send has begun, so
                # the first send is certain to have readings still to come.
                send_in_progress.wait(10)
            self.read_at.append(time.monotonic())
            return super().read()

    sensor = Timed()
    agent, store, _ = real_time_agent(tmp_path, Stuck(), sensor=sensor)
    agent._drain = lambda attempts=5: None  # the final drain waits out real backoff; not what is tested
    agent.run(max_samples=10)
    assert agent.stats["samples"] == 10
    assert store.pending() == 10  # nothing got through, nothing was lost
    # A sampler waiting its turn behind the send could not have taken any.
    assert taken_during_send[0] >= 2


def test_a_sampler_that_dies_takes_the_agent_down_instead_of_leaving_it_sending_nothing(tmp_path):
    class Broken(FakeSensor):
        def read(self):
            raise RuntimeError("driver bug")

    agent, _, _ = real_time_agent(tmp_path, FakeUplink(), sensor=Broken())
    with pytest.raises(RuntimeError, match="driver bug"):
        agent.run()


def test_refusals_of_every_request_keep_the_readings_and_back_off(tmp_path):
    # The backend never answers 400 for one bad reading (those come back inside
    # a 200). A 400 for reading after reading is the request itself: a wrong
    # DEVICE_ID, a version mismatch, a proxy. Dead-lettering would empty the outbox.
    h = Harness(tmp_path, batch_max=10)
    h.sample(6)
    h.uplink.script = [(400, {"ok": False, "error": "schema", "details": ["v must be 1"]})] * 20
    outcomes = [h.agent.flush() for _ in range(6)]
    assert outcomes == ["rejected", "rejected", "rejected", "retry", "waiting", "waiting"]
    assert len(h.uplink.sent) == 4  # the batch, then three single readings; then it stops hammering
    assert h.store.pending() == 6 and h.store.dead_letters() == []  # the two condemned were taken back
    event = h.events("rejected_systemic")[0]
    assert event["revived"] == 2 and event["retry_in_s"] >= 30

    # It stays that way across retries, and recovers on the first success.
    h.advance(1000)
    assert h.agent.flush() == "retry"
    assert len(h.uplink.sent[-1]["body"]["readings"]) == 6 and h.store.pending() == 6
    h.advance(2000)
    h.uplink.script = []
    assert h.agent.flush() == "sent"
    assert h.store.pending() == 0


def test_an_interval_given_on_the_command_line_replaces_one_stored_by_a_command(tmp_path):
    h = Harness(tmp_path, interval_s=5.0)
    h.agent._apply_command("set_interval", {"seconds": 2})
    assert h.store.get_setting("interval_s") == 2.0

    def restart(**cfg):
        return Agent(
            AgentConfig(ingest_url="http://test", device_id="d1", device_secret=SECRET, **cfg),
            h.sensor,
            h.store,
            uplink=h.uplink,
            log=lambda *a, **k: None,
        )

    # Without the flag, the stored value still applies: that is the point of the command.
    kept = restart(interval_s=5.0)
    assert kept.interval_s == 2.0 and "set_interval" in kept.interval_source
    # With it, the operator at the keyboard wins, and the stored value is gone for good.
    explicit = restart(interval_s=5.0, interval_explicit=True)
    assert explicit.interval_s == 5.0 and h.store.get_setting("interval_s") is None
    assert restart(interval_s=7.0).interval_s == 7.0


@pytest.mark.parametrize(
    "override, message",
    [
        ({"device_id": "bad id"}, "DEVICE_ID"),
        ({"device_secret": "short"}, "DEVICE_SECRET"),
        ({"kid": "K1"}, "DEVICE_KID"),
        ({"batch_max": 101}, "batch"),
        ({"interval_s": 0.1}, "interval"),
    ],
)
def test_config_validation(override, message):
    cfg = {"ingest_url": "http://x", "device_id": "d1", "device_secret": SECRET, **override}
    with pytest.raises(ValueError, match=message):
        AgentConfig(**cfg).validate()


def test_a_stale_epoch_reply_keeps_the_readings_and_moves_past_the_backends_epoch(h):
    # The state file was created with the clock behind: the backend already
    # holds a newer epoch for this device and stores nothing from this one.
    h.sample(3)
    old = h.store.epoch
    on_record = old + 5_000_000
    h.uplink.script = [
        (200, {"ok": True, "accepted": 0, "duplicate": 0, "stale_epoch": 3, "epoch": on_record})
    ]
    assert h.agent.flush() == "retry"
    assert h.store.pending() == 3  # a 200 that stored nothing must not empty the outbox
    assert h.store.epoch == on_record + 1
    assert h.events("epoch_advanced")[0]["server_epoch"] == on_record

    assert h.agent.flush() == "sent"
    resent = h.uplink.sent[-1]["body"]
    assert resent["epoch"] == on_record + 1
    assert [r["seq"] for r in resent["readings"]] == [0, 1, 2]
    assert h.store.pending() == 0


def test_a_stale_epoch_reply_it_cannot_act_on_keeps_the_readings_and_backs_off(h):
    h.sample()
    h.uplink.script = [
        (200, {"ok": True, "accepted": 0, "duplicate": 0, "stale_epoch": 1, "epoch": protocol.MAX_EPOCH}),
        (200, {"ok": True, "accepted": 0, "duplicate": 0, "stale_epoch": 1}),
    ]
    epoch = h.store.epoch
    assert h.agent.flush() == "retry"
    assert h.agent.flush() == "waiting"
    h.advance(3600)
    assert h.agent.flush() == "retry"
    assert (h.store.pending(), h.store.epoch) == (1, epoch)
    assert len(h.events("epoch_stuck")) == 2


def test_a_backoff_taken_before_the_laptop_slept_does_not_outlast_the_sleep(h):
    # The monotonic clock stops while a Mac sleeps; the wall clock does not.
    h.sample()
    h.uplink.script = [(401, {"ok": False, "error": "unauthorized"})]
    assert h.agent.flush() == "auth"  # backs off for a minute or more
    assert h.agent.flush() == "waiting"
    h.now += 3600  # an hour with the lid closed: wall time passes, monotonic time does not
    assert h.agent.flush() == "sent"
