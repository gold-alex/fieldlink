"""Agent behaviour against a scripted uplink: no network, no sleeping."""

import json
import random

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


def test_run_loop_samples_sends_and_stops(tmp_path):
    h = Harness(tmp_path, interval_s=1.0)
    # Make time pass whenever the loop waits.
    h.agent._stop.wait = lambda timeout=None: h.advance(timeout or 0)  # type: ignore[method-assign]
    h.agent.run(max_samples=5)
    assert h.agent.stats["samples"] == 5 and h.agent.stats["sent"] == 5
    assert [s["body"]["readings"][0]["seq"] for s in h.uplink.sent] == [0, 1, 2, 3, 4]
    assert h.events("agent_start") and h.events("agent_stop")
    assert h.uplink.closed == 1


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
