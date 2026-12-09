"""Simulator: exercise a backend with no hardware.

Two uses.

``fieldlink sim stream`` is a pretend device. It reports synthetic readings on
an interval so someone without a SIM or a sensor can see the dashboard move,
and it can inject an over-temperature excursion or a power cut on a timer.

``fieldlink sim all`` (or any single scenario by name) is an end-to-end test.
Each scenario registers its own throwaway device, sends a specific pattern of
traffic at the ingest URL, and then asserts on both the HTTP responses and the
state the backend ended up in, read back through the fleet API. It is the
executable form of the claims the README makes about duplicates, ordering,
bursts and malformed input, and CI runs it against the local backend on every
push. It works unchanged against a deployed backend.

One scenario, ``mqtt``, sends the same envelopes over MQTT 3.1.1 in a WebSocket
(``mqttws.py``) to ``/v1/mqtt`` under the ingest URL, and checks the same state.

Simulated devices are named ``sim-...`` so their made-up data is recognisable,
and are deleted when the scenario finishes (``--keep`` leaves them).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from . import mqttws, protocol
from .admin import ApiError, FleetApi
from .sensors.synthetic import Synthetic
from .transport import Uplink


class SimDevice:
    """A hand-driven device: the scenario decides every seq, timestamp and signature."""

    def __init__(self, ingest_url: str, device_id: str, secret: str, kid: str = "k1"):
        self.ingest_url = ingest_url
        self.device_id = device_id
        self.secret = secret
        self.kid = kid
        self.uplink = Uplink(ingest_url, "keepalive")

    @staticmethod
    def reading(seq: int, ts: int | None = None, **over: Any) -> dict[str, Any]:
        return {"seq": seq, "ts": now_ms() if ts is None else ts, "temp_c": 21.0, "on_mains": True, **over}

    def send(
        self,
        readings: list[dict[str, Any]],
        *,
        epoch: int = 0,
        sent_ts: int | str | None = "now",
        acks: list[str] | None = None,
        uplink: Uplink | None = None,
    ) -> tuple[int, dict[str, Any]]:
        body = protocol.encode_envelope(
            self.device_id,
            readings,
            epoch=epoch,
            sent_ts=now_ms() if sent_ts == "now" else sent_ts,  # type: ignore[arg-type]
            acks=acks,
        )
        return self.send_raw(body, uplink=uplink)

    def send_raw(
        self,
        body: str | bytes,
        *,
        authorization: str | bool | None = True,
        secret: str | None = None,
        uplink: Uplink | None = None,
    ) -> tuple[int, dict[str, Any]]:
        raw = body.encode() if isinstance(body, str) else body
        headers: dict[str, str] = {}
        if authorization is True:
            headers["authorization"] = protocol.auth_header(
                secret or self.secret, self.device_id, self.kid, raw
            )
        elif isinstance(authorization, str):
            headers["authorization"] = authorization
        res = (uplink or self.uplink).post("/v1/telemetry", raw, headers)
        try:
            parsed = json.loads(res.body)
        except ValueError:
            parsed = {"_raw": res.body[:200].decode(errors="replace")}
        return res.status, parsed if isinstance(parsed, dict) else {"_raw": parsed}

    def close(self) -> None:
        self.uplink.close()


def now_ms() -> int:
    return int(time.time() * 1000)


class Checks:
    """Collects assertions so a scenario reports everything it found, not just the first failure."""

    def __init__(self, verbose: bool = True):
        self.failures: list[str] = []
        self.count = 0
        self.verbose = verbose

    def eq(self, what: str, actual: Any, expected: Any) -> bool:
        return self.ok(what, actual == expected, f"expected {expected!r}, got {actual!r}")

    def ok(self, what: str, condition: bool, detail: str = "") -> bool:
        self.count += 1
        if condition:
            if self.verbose:
                print(f"      ok    {what}")
        else:
            self.failures.append(what)
            print(f"      FAIL  {what}" + (f": {detail}" if detail else ""))
        return bool(condition)


class Context:
    def __init__(self, api: FleetApi, ingest_url: str, checks: Checks, run_id: str, keep: bool):
        self.api = api
        self.ingest_url = ingest_url
        self.check = checks
        self.run_id = run_id
        self.keep = keep
        self._devices: list[SimDevice] = []
        self.config = api.get_config()["config"]

    def device(self, name: str) -> SimDevice:
        device_id = f"sim-{name}-{self.run_id}"
        secret = self.api.provision(device_id, label=f"simulator: {name}")["secret"]
        dev = SimDevice(self.ingest_url, device_id, secret)
        self._devices.append(dev)
        return dev

    def state(self, dev: SimDevice) -> dict[str, Any]:
        return self.api.device(dev.device_id)

    def cleanup(self) -> None:
        for dev in self._devices:
            dev.close()
            if not self.keep:
                with contextlib.suppress(ApiError):
                    self.api.delete(dev.device_id)
        self._devices.clear()


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def s_normal(ctx: Context) -> None:
    """In-order readings, one per request: each accepted once, state matches."""
    dev = ctx.device("normal")
    for seq in range(5):
        status, body = dev.send([dev.reading(seq, temp_c=20.0 + seq)])
        ctx.check.eq(
            f"seq {seq} -> 200 accepted", (status, body.get("accepted"), body.get("duplicate")), (200, 1, 0)
        )
    st = ctx.state(dev)
    ctx.check.eq("actor max_seq", st["summary"]["max_seq"], 4)
    ctx.check.eq("actor accepted count", st["summary"]["counters"]["accepted"], 5)
    ctx.check.eq("latest reading is seq 4", st["summary"]["latest"]["seq"], 4)
    ctx.check.eq("rolling window holds all five", [e["seq"] for e in st["window"]], [0, 1, 2, 3, 4])
    ctx.check.ok("device is online", st["summary"]["online"] is True)


def s_duplicates(ctx: Context) -> None:
    """A device that never saw the response sends the same reading again."""
    dev = ctx.device("dup")
    first = dev.reading(0)
    dev.send([first])
    for attempt in range(3):
        status, body = dev.send([first])
        ctx.check.eq(
            f"retry {attempt + 1} -> 200 duplicate",
            (status, body.get("accepted"), body.get("duplicate")),
            (200, 0, 1),
        )
    # A replayed request (byte-identical, same signature) is just another duplicate.
    body_text = protocol.encode_envelope(dev.device_id, [dev.reading(1)], sent_ts=now_ms())
    ctx.check.eq("original request accepted", dev.send_raw(body_text)[1].get("accepted"), 1)
    ctx.check.eq("replayed request counted as duplicate", dev.send_raw(body_text)[1].get("duplicate"), 1)
    c = ctx.state(dev)["summary"]["counters"]
    ctx.check.eq("counters: 2 accepted, 4 duplicate", (c["accepted"], c["duplicate"]), (2, 4))


def s_reorder(ctx: Context) -> None:
    """Readings arrive out of order: late ones are kept, not dropped as 'old'."""
    dev = ctx.device("reorder")
    t = now_ms()
    dev.send([dev.reading(0, t - 4000)])
    status, body = dev.send([dev.reading(2, t - 2000)])
    ctx.check.eq("seq 2 before seq 1 -> accepted", (status, body.get("accepted")), (200, 1))
    ctx.check.eq("gap is open while seq 1 is missing", ctx.state(dev)["summary"]["gaps_open"], 1)
    status, body = dev.send([dev.reading(1, t - 3000)])
    ctx.check.eq(
        "late seq 1 -> accepted, not duplicate",
        (status, body.get("accepted"), body.get("duplicate")),
        (200, 1, 0),
    )
    st = ctx.state(dev)
    ctx.check.eq("gap closed", st["summary"]["gaps_open"], 0)
    ctx.check.eq("late counter", st["summary"]["counters"]["late"], 1)
    ctx.check.eq("window is in seq order", [e["seq"] for e in st["window"]], [0, 1, 2])
    ctx.check.eq("latest is still the highest seq", st["summary"]["latest"]["seq"], 2)
    # A shuffled batch produces no gap events at all.
    dev.send([dev.reading(5, t), dev.reading(3, t), dev.reading(4, t)])
    ctx.check.eq("shuffled batch leaves no gap", ctx.state(dev)["summary"]["gaps_open"], 0)


def s_gap(ctx: Context) -> None:
    """Readings that never arrive show up as an open gap and a lower delivery rate."""
    dev = ctx.device("gap")
    for seq in (0, 1, 2, 6, 7):
        dev.send([dev.reading(seq)])
    st = ctx.state(dev)
    ctx.check.eq("three seqs missing", st["summary"]["gaps_open"], 3)
    ctx.check.ok("gap_detected event recorded", any(e["type"] == "gap_detected" for e in st["events"]))
    ctx.check.eq("delivery rate 5 of 8", st["summary"]["delivery_rate"], 0.625)


def s_burst(ctx: Context) -> None:
    """A backlog flushed after a dead zone, with the retries racing each other."""
    dev = ctx.device("burst")
    t = now_ms()
    total = 250
    backlog = [
        dev.reading(seq, t - (total - seq) * 10_000, temp_c=round(20 + seq / 100, 2)) for seq in range(total)
    ]
    batches = [backlog[i : i + 100] for i in range(0, total, 100)]

    # Every batch is sent three times concurrently, on separate connections.
    results: list[tuple[int, dict[str, Any]]] = []
    lock = threading.Lock()

    def worker(batch: list[dict[str, Any]]) -> None:
        link = Uplink(ctx.ingest_url, "fresh")
        try:
            out = dev.send(batch, uplink=link)
        except Exception as e:
            out = (0, {"error": str(e)})
        finally:
            link.close()
        with lock:
            results.append(out)

    threads = [threading.Thread(target=worker, args=(b,)) for b in batches for _ in range(3)]
    started = time.perf_counter()
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    elapsed = time.perf_counter() - started

    ctx.check.eq("all 9 racing requests answered 200", sorted(s for s, _ in results), [200] * 9)
    ctx.check.eq(
        "accepted across all responses == 250 exactly", sum(b.get("accepted", 0) for _, b in results), total
    )
    ctx.check.eq(
        "the other 500 counted as duplicates", sum(b.get("duplicate", 0) for _, b in results), 2 * total
    )
    st = ctx.state(dev)
    c = st["summary"]["counters"]
    ctx.check.eq("actor counters agree", (c["accepted"], c["duplicate"], c["lost"]), (total, 2 * total, 0))
    ctx.check.eq("no gaps left", st["summary"]["gaps_open"], 0)
    ctx.check.eq("latest is the last reading", st["summary"]["latest"]["seq"], total - 1)
    ctx.check.ok("oldest window entry kept its device timestamp (lag > 0)", st["window"][0]["lag_ms"] > 0)
    print(f"      note  750 readings in 9 concurrent requests took {elapsed * 1000:.0f} ms")


def s_malformed(ctx: Context) -> None:
    """Bad input gets a reason; good readings next to it are not held hostage."""
    dev = ctx.device("malformed")
    cases: list[tuple[str, str | bytes, int, str]] = [
        ("not JSON", "{not json", 400, "malformed_json"),
        ("truncated JSON", '{"v":1,"device_id":"' + dev.device_id, 400, "malformed_json"),
        ("JSON array", "[1,2,3]", 400, "schema"),
        ("the bare 'hello' body", json.dumps({"device_id": dev.device_id, "seq": 1}), 400, "schema"),
        (
            "wrong schema version",
            json.dumps({"v": 2, "device_id": dev.device_id, "readings": [dev.reading(0)]}),
            400,
            "schema",
        ),
        ("empty readings", json.dumps({"v": 1, "device_id": dev.device_id, "readings": []}), 400, "schema"),
        (
            "unknown envelope field",
            json.dumps({"v": 1, "device_id": dev.device_id, "fw": "1.0", "readings": [dev.reading(0)]}),
            400,
            "schema",
        ),
        (
            "101 readings",
            json.dumps(
                {"v": 1, "device_id": dev.device_id, "readings": [dev.reading(i) for i in range(101)]}
            ),
            400,
            "schema",
        ),
        (
            "body signed for another device_id",
            json.dumps({"v": 1, "device_id": "someone-else", "readings": [dev.reading(0)]}),
            400,
            "device_id_mismatch",
        ),
        # Signed over the bytes as sent, so it authenticates; then it fails to decode.
        ("invalid UTF-8", b'{"v":1,"device_id":"\xff\xfe"}', 400, "malformed_json"),
        ("oversized body", "x" * (protocol.MAX_BODY_BYTES + 1), 413, "payload_too_large"),
    ]
    for name, body, want_status, want_error in cases:
        status, reply = dev.send_raw(body)
        ctx.check.eq(
            f"{name} -> {want_status} {want_error}", (status, reply.get("error")), (want_status, want_error)
        )

    status, reply = dev.send(
        [
            dev.reading(0),
            {"seq": 1, "ts": now_ms(), "temp_c": 999, "on_mains": True},
            {"seq": 2, "ts": now_ms(), "temp_c": None, "on_mains": True},
            {"seq": 3, "ts": now_ms(), "temp_c": 20.5, "on_mains": "yes"},
            dev.reading(4),
        ]
    )
    ctx.check.eq("mixed batch -> 200, 2 accepted", (status, reply.get("accepted")), (200, 2))
    ctx.check.eq(
        "the 3 bad readings named by seq", [r.get("seq") for r in reply.get("rejected", [])], [1, 2, 3]
    )
    c = ctx.state(dev)["summary"]["counters"]
    ctx.check.eq("nothing malformed was stored", c["accepted"], 2)
    ctx.check.ok("rejections counted on the device", c["rejected"] >= 3 + 9, f"rejected={c['rejected']}")


def s_badauth(ctx: Context) -> None:
    """Every authentication failure looks the same from outside and changes nothing."""
    dev = ctx.device("auth")
    body = protocol.encode_envelope(dev.device_id, [dev.reading(0)], sent_ts=now_ms())
    good = protocol.auth_header(dev.secret, dev.device_id, dev.kid, body)
    wrong_secret = "0" * 64
    cases: list[tuple[str, Any]] = [
        ("no Authorization header", {"authorization": None}),
        ("Bearer token instead of TLM1", {"authorization": "Bearer abc"}),
        ("wrong secret", {"secret": wrong_secret}),
        (
            "signature for a different body",
            {"authorization": protocol.auth_header(dev.secret, dev.device_id, dev.kid, body + " ")},
        ),
        ("unknown kid", {"authorization": protocol.auth_header(dev.secret, dev.device_id, "k9", body)}),
        ("truncated signature", {"authorization": good[:-4]}),
        (
            "unregistered device id",
            {"authorization": protocol.auth_header(wrong_secret, f"ghost-{ctx.run_id}", "k1", body)},
        ),
    ]
    seen = set()
    for name, kwargs in cases:
        status, reply = dev.send_raw(body, **kwargs)
        ctx.check.eq(f"{name} -> 401", status, 401)
        seen.add(json.dumps({k: v for k, v in reply.items() if k != "req_id"}, sort_keys=True))
    ctx.check.eq("all 401 bodies identical (no hint which check failed)", len(seen), 1)
    ctx.check.ok("no state was created by unauthenticated requests", ctx.state(dev)["exists"] is False)
    ctx.check.eq("the correctly signed request still works", dev.send_raw(body)[0], 200)


def s_rotate(ctx: Context) -> None:
    """Rotating one device's key cuts off the old secret within the registry cache TTL."""
    dev = ctx.device("rotate")
    ctx.check.eq("old key works before rotation", dev.send([dev.reading(0)])[0], 200)
    new_secret = ctx.api.rotate(dev.device_id)["secret"]
    ctx.check.ok("rotation returned a different secret", new_secret != dev.secret)
    old_secret, dev.secret = dev.secret, new_secret
    deadline = time.time() + 45
    status = 0
    while time.time() < deadline:
        status, _ = dev.send_raw(
            protocol.encode_envelope(dev.device_id, [dev.reading(1)], sent_ts=now_ms()), secret=old_secret
        )
        if status == 401:
            break
        time.sleep(2)
    ctx.check.eq("old secret refused within 45 s (registry cache is 30 s)", status, 401)
    ctx.check.eq("new secret accepted", dev.send([dev.reading(2)])[0], 200)
    ctx.check.eq("backend records key generation 2", ctx.state(dev)["summary"]["key_gen"], 2)


def s_skew(ctx: Context) -> None:
    """A device whose clock is years off: readings are kept and re-timed, not rejected."""
    dev = ctx.device("skew")
    wrong_now = 946_684_800_000  # the device believes it is 2000-01-01
    status, reply = dev.send(
        [dev.reading(0, wrong_now - 20_000), dev.reading(1, wrong_now - 10_000)],
        sent_ts=wrong_now,
    )
    ctx.check.eq("readings with a 26-year-old clock -> accepted", (status, reply.get("accepted")), (200, 2))
    st = ctx.state(dev)
    ctx.check.ok("clock flagged as suspect", st["summary"]["clock"]["suspect"] is True)
    ctx.check.ok("clock_suspect event recorded", any(e["type"] == "clock_suspect" for e in st["events"]))
    adjusted = st["window"][0]["ts_adj"]
    ctx.check.ok(
        "timestamp rebuilt from reading age (about 20 s ago)",
        abs((now_ms() - adjusted) - 20_000) < 10_000,
        f"age={now_ms() - adjusted} ms",
    )
    ctx.check.eq("original device timestamp preserved", st["window"][0]["ts"], wrong_now - 20_000)
    dev.send([dev.reading(2)])
    ctx.check.ok(
        "recovers when the clock is right again", ctx.state(dev)["summary"]["clock"]["suspect"] is False
    )


def s_epoch(ctx: Context) -> None:
    """A device that lost its counter (new storage) starts a new epoch at seq 0."""
    dev = ctx.device("epoch")
    for seq in (40, 41, 42):
        dev.send([dev.reading(seq)], epoch=1000)
    status, reply = dev.send([dev.reading(0)], epoch=2000)
    ctx.check.eq(
        "seq 0 in a newer epoch -> accepted, not 'duplicate of something old'",
        (status, reply.get("accepted")),
        (200, 1),
    )
    st = ctx.state(dev)
    ctx.check.eq(
        "backend follows the new epoch", (st["summary"]["epoch"], st["summary"]["max_seq"]), (2000, 0)
    )
    ctx.check.ok("seq_epoch_reset event recorded", any(e["type"] == "seq_epoch_reset" for e in st["events"]))
    status, reply = dev.send([dev.reading(43)], epoch=1000)
    ctx.check.eq(
        "a straggler from the old epoch is not applied, and is not called a duplicate",
        (status, reply.get("accepted"), reply.get("duplicate"), reply.get("stale_epoch")),
        (200, 0, 0, 1),
    )
    ctx.check.eq(
        "the reply names the epoch on record, so a device behind it can catch up", reply.get("epoch"), 2000
    )
    ctx.check.eq("stale_epoch counted", ctx.state(dev)["summary"]["counters"]["stale_epoch"], 1)


def s_overtemp(ctx: Context) -> None:
    """Alert raises after N consecutive high readings, holds through hysteresis, then clears."""
    cfg = ctx.config
    high, clear, n = cfg["temp_high_c"], cfg["temp_clear_c"], cfg["consecutive"]
    dev = ctx.device("overtemp")
    seq = 0

    def send(temp: float) -> dict[str, Any]:
        nonlocal seq
        _, reply = dev.send([dev.reading(seq, temp_c=temp)])
        seq += 1
        return reply

    send(clear - 5)
    for i in range(n - 1):
        ctx.check.ok(
            f"high reading {i + 1} of {n}: no alert yet", "over_temp" not in send(high + 2).get("alerts", [])
        )
    ctx.check.ok(
        f"high reading {n} of {n}: over_temp raised", "over_temp" in send(high + 2).get("alerts", [])
    )
    if high - clear >= 1:
        ctx.check.ok(
            "between the thresholds: alert holds", "over_temp" in send((high + clear) / 2).get("alerts", [])
        )
    for _ in range(n - 1):
        send(clear - 2)
    ctx.check.ok(
        f"after {n} readings at or below {clear} °C: cleared",
        "over_temp" not in send(clear - 2).get("alerts", []),
    )
    events = [e["type"] for e in ctx.state(dev)["events"] if e["type"].startswith("alert_")]
    ctx.check.eq("exactly one raise and one clear recorded", events, ["alert_raised", "alert_cleared"])


def s_powerloss(ctx: Context) -> None:
    """Mains contact drops: alert on the first battery reading, cleared when it returns."""
    dev = ctx.device("power")
    dev.send([dev.reading(0, battery_pct=100.0)])
    _, reply = dev.send([dev.reading(1, on_mains=False, battery_pct=99.5, current_ma=-780)])
    ctx.check.ok("power_lost raised", "power_lost" in reply.get("alerts", []))
    _, reply = dev.send([dev.reading(2, on_mains=True, battery_pct=99.0, current_ma=900)])
    ctx.check.ok("power_lost cleared", "power_lost" not in reply.get("alerts", []))


def s_commands(ctx: Context) -> None:
    """Downlink: a queued command rides back on the next ingest response until acknowledged."""
    dev = ctx.device("cmd")
    queued = ctx.api.command(dev.device_id, "set_interval", {"seconds": 30})["command"]
    _, reply = dev.send([dev.reading(0)])
    ctx.check.eq(
        "command delivered in the ingest response",
        reply.get("cmds"),
        [{"id": queued["id"], "name": "set_interval", "args": {"seconds": 30}}],
    )
    _, reply = dev.send([dev.reading(1)])
    ctx.check.ok("not re-sent immediately", "cmds" not in reply)
    dev.send([dev.reading(2)], acks=[queued["id"]])
    stored = ctx.state(dev)["commands"][0]
    ctx.check.ok("ack recorded on the backend", stored["acked_ms"] is not None)


def s_mqtt(ctx: Context) -> None:
    """MQTT 3.1.1 over WebSocket into the same ingest: signed handshake, QoS 1, replies on fl/<id>/r."""
    dev = ctx.device("mqtt")
    other = ctx.device("mqtt-other")
    url = mqttws.mqtt_url(ctx.ingest_url)
    topic, replies = mqttws.telemetry_topic(dev.device_id), mqttws.reply_topic(dev.device_id)

    def envelope(readings: list[dict[str, Any]], acks: list[str] | None = None) -> str:
        return protocol.encode_envelope(dev.device_id, readings, sent_ts=now_ms(), acks=acks)

    def refused(headers: dict[str, str]) -> tuple[int | None, str]:
        """Status and body (without req_id) of a handshake that should not be accepted."""
        client = mqttws.MqttWsClient(url)
        try:
            client.open(headers)
        except mqttws.HandshakeRefused as e:
            return e.status, json.dumps({k: v for k, v in e.json().items() if k != "req_id"}, sort_keys=True)
        finally:
            client.close()
        return None, "the handshake was accepted"

    # The door: the handshake is authenticated like an HTTPS request, and refused the same way.
    bad_sig = refused(mqttws.handshake_headers("0" * 64, dev.device_id, dev.kid))
    ctx.check.eq("handshake signed with the wrong secret -> 401", bad_sig[0], 401)
    stale = refused(mqttws.handshake_headers(dev.secret, dev.device_id, dev.kid, int(time.time()) - 600))
    ctx.check.eq("correctly signed handshake with a ten-minute-old timestamp -> 401", stale[0], 401)
    https_status, https_401 = dev.send_raw(envelope([dev.reading(0)]), secret="0" * 64)
    https_body = json.dumps({k: v for k, v in https_401.items() if k != "req_id"}, sort_keys=True)
    ctx.check.ok(
        "both refusals carry the same body as an HTTPS 401",
        https_status == 401 and bad_sig[1] == stale[1] == https_body,
        f"HTTPS {https_status}: {bad_sig[1]} / {stale[1]} / {https_body}",
    )
    # The handshake has its own key. A signature made with the device secret (the HTTPS
    # body key) does not open a connection, and a handshake's signature is not a body's.
    good = mqttws.handshake_headers(dev.secret, dev.device_id, dev.kid)
    line = good[mqttws.CONNECT_HEADER]
    body_keyed = {**good, "Authorization": protocol.auth_header(dev.secret, dev.device_id, dev.kid, line)}
    ctx.check.eq("handshake signed with the HTTPS body key -> 401", refused(body_keyed)[0], 401)
    replayed, _ = dev.send_raw(line, authorization=good["Authorization"])
    ctx.check.eq("a handshake credential posted as an HTTPS body -> 401", replayed, 401)
    ctx.check.ok("refused handshakes created no state", ctx.state(dev)["exists"] is False)

    def publish(client: mqttws.MqttWsClient, body: str) -> dict[str, Any]:
        """QoS 1 publish; returns once PUBACK has arrived, with the reply that preceded it."""
        client.publish(topic, body)
        message = client.inbox.popleft() if client.inbox else None
        if message is None or message.topic != replies:
            return {"_missing": "no reply on the reply topic before the PUBACK"}
        reply = message.json()
        return reply if isinstance(reply, dict) else {"_raw": reply}

    client = mqttws.MqttWsClient(url)
    try:
        client.open(mqttws.handshake_headers(dev.secret, dev.device_id, dev.kid))
        ctx.check.eq("WebSocket opened with subprotocol 'mqtt'", client.subprotocol, "mqtt")
        client.connect(dev.device_id)
        ctx.check.eq("subscribed to the reply topic at QoS 0", client.subscribe(replies), 0)

        for seq in range(3):
            reply = publish(client, envelope([dev.reading(seq, temp_c=20.0 + seq)]))
            ctx.check.eq(
                f"seq {seq}: PUBACK, and the HTTPS response body on the reply topic",
                reply,
                {"ok": True, "accepted": 1, "duplicate": 0},
            )
        st = ctx.state(dev)
        ctx.check.eq("actor max_seq", st["summary"]["max_seq"], 2)
        ctx.check.eq("actor accepted count", st["summary"]["counters"]["accepted"], 3)
        ctx.check.eq("rolling window holds all three", [e["seq"] for e in st["window"]], [0, 1, 2])

        again = envelope([dev.reading(2, temp_c=22.0)])
        reply = publish(client, again)
        ctx.check.eq(
            "a repeated reading is acknowledged and reported as a duplicate",
            (reply.get("accepted"), reply.get("duplicate")),
            (0, 1),
        )
        status, body = dev.send([dev.reading(1)])
        ctx.check.eq(
            "the same reading over HTTPS is a duplicate too: one device state, two transports",
            (status, body.get("accepted"), body.get("duplicate")),
            (200, 0, 1),
        )
        c = ctx.state(dev)["summary"]["counters"]
        ctx.check.eq("counters: 3 accepted, 2 duplicate", (c["accepted"], c["duplicate"]), (3, 2))

        queued = ctx.api.command(dev.device_id, "set_interval", {"seconds": 30})["command"]
        reply = publish(client, envelope([dev.reading(3)]))
        ctx.check.eq(
            "queued command delivered on the reply topic",
            reply.get("cmds"),
            [{"id": queued["id"], "name": "set_interval", "args": {"seconds": 30}}],
        )
        reply = publish(client, envelope([dev.reading(4)]))
        ctx.check.ok("not re-sent immediately", "cmds" not in reply and reply.get("accepted") == 1)
        publish(client, envelope([dev.reading(5)], acks=[queued["id"]]))
        stored = ctx.state(dev)["commands"][0]
        ctx.check.ok("ack in the next publish recorded on the backend", stored["acked_ms"] is not None)

        before = client.pingresps
        try:
            client.ping()
            problem = ""
        except mqttws.MqttWsError as e:
            problem = str(e)
        ctx.check.eq("PINGREQ answered with one PINGRESP", (client.pingresps - before, problem), (1, ""))

        # A device speaks for itself only.
        forged = protocol.encode_envelope(other.device_id, [dev.reading(0)], sent_ts=now_ms())
        client.send_publish(mqttws.telemetry_topic(other.device_id), forged)
        code, reason = client.wait_closed()
        ctx.check.eq(
            "publishing to another device's topic closes the connection (4003)",
            code,
            mqttws.CLOSE_NOT_AUTHORIZED,
        )
        ctx.check.ok("the close frame says why", "another device" in reason, repr(reason))
        ctx.check.ok("nothing was stored for the other device", ctx.state(other)["exists"] is False)
    finally:
        client.close()

    # State belongs to the device, not the connection: a new one carries on. MqttUplink keeps
    # the connection across reconnects and applies the device-side delivery rule.
    def counts(reply_or_messages: Any) -> tuple[Any, Any]:
        reply = reply_or_messages[0].json() if reply_or_messages else {}
        return reply.get("accepted"), reply.get("duplicate")

    link = mqttws.MqttUplink(url, dev.device_id, dev.secret, dev.kid)
    try:
        batch = envelope([dev.reading(5), dev.reading(6)])
        ctx.check.eq(
            "after reconnecting, the backend still knows what it has", counts(link.publish(batch)), (1, 1)
        )

        # The link dies with no DISCONNECT and no close frame. The PUBACK for that batch can no
        # longer be relied on, so the next connection publishes it again before anything new.
        before = ctx.state(dev)
        link.abort()
        ctx.check.ok("after a dropped connection, the acknowledged batch is published again", link.connect())
        ctx.check.eq("the repeat is acknowledged and counted as duplicates", counts(link.recovered), (0, 2))
        after = ctx.state(dev)
        c0, c1 = before["summary"]["counters"], after["summary"]["counters"]
        ctx.check.eq(
            "the repeat changed nothing but the duplicate count",
            (c1["accepted"], c1["duplicate"] - c0["duplicate"], after["summary"]["max_seq"]),
            (c0["accepted"], 2, before["summary"]["max_seq"]),
        )
        ctx.check.eq(
            "stored readings are unchanged",
            [(e["seq"], e["temp_c"]) for e in after["window"]],
            [(e["seq"], e["temp_c"]) for e in before["window"]],
        )
        ctx.check.eq(
            "a new reading after the repeat is accepted",
            counts(link.publish(envelope([dev.reading(7)]))),
            (1, 0),
        )

        # One connection per device, and the newest wins as soon as it is accepted. The older
        # one is told so (4004), and an uplink that is told so stops rather than taking the
        # connection back.
        rival = mqttws.MqttWsClient(url)
        try:
            rival.open(mqttws.handshake_headers(dev.secret, dev.device_id, dev.kid))
            stopped: tuple[int, str] | None = None
            try:
                link.publish(envelope([dev.reading(8)]))
            except mqttws.UplinkStopped as e:
                stopped = (e.code, e.reason)
            ctx.check.eq(
                "a newer connection for the device closes the older one (4004)",
                stopped and stopped[0],
                mqttws.CLOSE_TAKEN_OVER,
            )
            try:
                link.publish(envelope([dev.reading(8)]))
                retried = "published"
            except mqttws.UplinkStopped:
                retried = "stopped"
            ctx.check.eq(
                "the older uplink stops instead of reconnecting",
                (retried, link.connections),
                ("stopped", 2),
            )
        finally:
            rival.close()
        link.resume()
        ctx.check.eq(
            "resumed, it publishes the reading that was refused",
            counts(link.publish(envelope([dev.reading(8)]))),
            (1, 0),
        )
        closed = link.close()
        ctx.check.eq("DISCONNECT ends the connection with a normal close", closed and closed[0], 1000)
        ctx.check.eq("two repeats, three connections", (link.republished, link.connections), (2, 3))
    finally:
        link.abort()


def s_disabled(ctx: Context) -> None:
    """An operator disables a device in the registry: 403 after the cache TTL, no deploy."""
    dev = ctx.device("disabled")
    dev.send([dev.reading(0)])
    ctx.api.call("PATCH", f"/v1/devices/{dev.device_id}", {"enabled": False})
    deadline = time.time() + 45
    status, reply = 0, {}
    seq = 1
    while time.time() < deadline:
        status, reply = dev.send([dev.reading(seq)])
        seq += 1
        if status == 403:
            break
        time.sleep(2)
    ctx.check.eq(
        "disabled device -> 403 device_disabled within 45 s",
        (status, reply.get("error")),
        (403, "device_disabled"),
    )


def s_watchdog(ctx: Context) -> None:
    """Heartbeat watchdog: the actor's own alarm marks a silent device offline. (slow)"""
    original = {k: ctx.config[k] for k in ("expected_interval_s", "offline_after_missed")}
    dev = ctx.device("watchdog")
    try:
        ctx.api.put_config({"expected_interval_s": 1, "offline_after_missed": 2})
        print("      note  waiting 17 s for ingest to pick up the new config from KV")
        # The heartbeat settings are fleet-wide, so this reaches every device on the backend.
        print("      note  fleet-wide setting: until it is restored (about 60 s from now, counting the")
        print("            config cache), a real device reporting slower than every 7 s shows as offline")
        time.sleep(17)
        dev.send([dev.reading(0)])
        st = ctx.state(dev)
        ctx.check.ok("online after reporting", st["summary"]["online"] is True)
        ctx.check.ok("watchdog alarm armed", st["watchdog_ms"] is not None)
        print("      note  going silent for 12 s (deadline is 2 x 1 s + 5 s grace)")
        time.sleep(12)
        st = ctx.state(dev)
        ctx.check.ok("marked offline by the alarm, with nothing calling in", st["summary"]["online"] is False)
        ctx.check.ok(
            "device_offline event recorded", any(e["type"] == "device_offline" for e in st["events"])
        )
        d = ctx.api.diagnose(dev.device_id)
        ctx.check.ok(
            "diagnosis names the device, not the backend",
            d["layer"] in ("device", "sim", "network"),
            f"layer={d['layer']}",
        )
        dev.send([dev.reading(1)])
        ctx.check.ok("back online on the next reading", ctx.state(dev)["summary"]["online"] is True)
    finally:
        ctx.api.put_config(original)


SCENARIOS: dict[str, Callable[[Context], None]] = {
    "normal": s_normal,
    "duplicates": s_duplicates,
    "reorder": s_reorder,
    "gap": s_gap,
    "burst": s_burst,
    "malformed": s_malformed,
    "badauth": s_badauth,
    "skew": s_skew,
    "epoch": s_epoch,
    "overtemp": s_overtemp,
    "powerloss": s_powerloss,
    "commands": s_commands,
    "mqtt": s_mqtt,
}
# Each waits on a cache TTL or an alarm, so they are opt-in: `sim all --slow`.
SLOW_SCENARIOS: dict[str, Callable[[Context], None]] = {
    "rotate": s_rotate,
    "disabled": s_disabled,
    "watchdog": s_watchdog,
}


# ---------------------------------------------------------------------------
# stream: a pretend device for people without hardware
# ---------------------------------------------------------------------------


def stream(args: argparse.Namespace, api: FleetApi, ingest_url: str) -> int:
    device_id = args.device_id or "sim-demo"
    if not device_id.startswith("sim-"):
        raise ValueError(
            "simulated devices must be named sim-...; that is how made-up data stays recognisable"
        )
    secret = api.provision(
        device_id, sim_card_id=args.sim_card or None, label="simulator stream (synthetic data)"
    )["secret"]
    dev = SimDevice(ingest_url, device_id, secret)
    sensor = Synthetic(seed=args.seed)
    epoch = int(time.time())
    started = time.time()
    seq = 0
    print(f"streaming synthetic readings as {device_id} every {args.interval:g}s (Ctrl-C to stop)")
    try:
        while args.duration is None or time.time() - started < args.duration:
            elapsed = time.time() - started
            hot = (
                args.overtemp_at is not None
                and args.overtemp_at <= elapsed < args.overtemp_at + args.event_length
            )
            sensor.on_mains = not (
                args.powerloss_at is not None
                and args.powerloss_at <= elapsed < args.powerloss_at + args.event_length
            )
            values = sensor.read()
            if hot:
                values["temp_c"] = round(values["temp_c"] + 20, 2)
            status, reply = dev.send([{"seq": seq, "ts": now_ms(), **values}], epoch=epoch)
            flags = " ".join(reply.get("alerts", []))
            print(
                f"  seq={seq:<5d} temp={values['temp_c']:5.2f}C mains={'on ' if values['on_mains'] else 'OFF'} -> {status} {flags}"
            )
            seq += 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        dev.close()
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def add_parser(sub: argparse._SubParsersAction) -> None:
    names = [*SCENARIOS, *SLOW_SCENARIOS]
    p = sub.add_parser(
        "sim",
        help="simulate devices: `sim stream` for a pretend device, `sim all` for the end-to-end checks",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "scenario",
        choices=["all", "stream", "list", *names],
        metavar="scenario",
        help=f"all | stream | list | {' | '.join(names)}",
    )
    p.add_argument(
        "--slow", action="store_true", help=f"with `all`: also run {', '.join(SLOW_SCENARIOS)} (about 90 s)"
    )
    p.add_argument("--keep", action="store_true", help="do not delete the simulated devices afterwards")
    p.add_argument("--quiet", action="store_true", help="print failures only")
    p.add_argument("--ingest-url", help="overrides INGEST_URL")
    stream_group = p.add_argument_group("stream options")
    stream_group.add_argument("--device-id", help="default sim-demo")
    stream_group.add_argument("--sim-card", metavar="SIM_CARD_ID", help="map the pretend device to a SIM")
    stream_group.add_argument("--interval", type=float, default=2.0)
    stream_group.add_argument("--duration", type=float, help="seconds; default: until interrupted")
    stream_group.add_argument(
        "--overtemp-at", type=float, metavar="S", help="start an over-temperature excursion S seconds in"
    )
    stream_group.add_argument(
        "--powerloss-at", type=float, metavar="S", help="start a mains outage S seconds in"
    )
    stream_group.add_argument(
        "--event-length", type=float, default=20.0, help="how long injected events last (default 20 s)"
    )
    stream_group.add_argument("--seed", type=int, default=1)
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    if args.scenario == "list":
        for name, fn in {**SCENARIOS, **SLOW_SCENARIOS}.items():
            print(f"{name:11s} {(fn.__doc__ or '').strip()}")
        return 0
    ingest_url = args.ingest_url or os.environ.get("INGEST_URL", "")
    if not ingest_url:
        raise ValueError("INGEST_URL is not set")
    api = FleetApi(os.environ.get("FLEET_API_URL", ""), os.environ.get("FLEET_ADMIN_TOKEN", ""))
    if args.scenario == "stream":
        return stream(args, api, ingest_url)

    if args.scenario == "all":
        chosen = {**SCENARIOS, **(SLOW_SCENARIOS if args.slow else {})}
    else:
        chosen = {args.scenario: {**SCENARIOS, **SLOW_SCENARIOS}[args.scenario]}

    run_id = secrets.token_hex(3)
    print(f"simulator run {run_id} against {ingest_url}")
    failed: list[str] = []
    total = 0
    for name, fn in chosen.items():
        checks = Checks(verbose=not args.quiet)
        ctx = Context(api, ingest_url, checks, run_id, args.keep)
        print(f"  {name}: {(fn.__doc__ or '').strip()}")
        try:
            fn(ctx)
        except Exception as e:
            checks.ok("scenario ran to completion", False, f"{type(e).__name__}: {e}")
        finally:
            ctx.cleanup()
        total += checks.count
        if checks.failures:
            failed.append(name)
        print(
            f"    -> {'FAILED' if checks.failures else 'passed'} ({checks.count - len(checks.failures)}/{checks.count} checks)"
        )
    print()
    if failed:
        print(f"FAILED: {', '.join(failed)}")
        return 1
    print(f"{len(chosen)} scenario{'s' if len(chosen) != 1 else ''} passed ({total} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(run(argparse.Namespace(scenario="list")))
