"""The device agent: sample, store, forward.

    sensor ──▶ outbox (SQLite) ──▶ signed HTTPS POST ──▶ backend
                  ▲                       │
                  └── stays until the backend has answered for it

Sampling and sending are decoupled on purpose. Sampling happens on a fixed
schedule whether or not there is a network; sending drains the outbox oldest
first, in batches, whenever the path is usable. A dead zone therefore shows up
on the backend as readings that arrive late with their original timestamps,
not as a hole.

How each kind of answer is handled:

    200                 the backend has taken responsibility: remove from the outbox
                        (readings it named as rejected go to a dead-letter table)
    400 / 413           the request itself is unacceptable: retrying cannot help.
                        A batch is re-sent one reading at a time to find the bad
                        one; a single reading is dead-lettered
    401 / 403           credentials or registry problem: keep everything, back
                        off for a long time, say so loudly. Re-provisioning
                        fixes it and nothing is lost
    429 / 5xx / no      transient: exponential backoff with jitter, honouring
    response            Retry-After
"""

from __future__ import annotations

import json
import random
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any

from . import netpath, protocol
from .sensors import Sensor, SensorError
from .store import Store
from .transport import Result, TransportError, Uplink

BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 300.0
AUTH_BACKOFF_S = 60.0
AUTH_BACKOFF_CAP_S = 900.0
MIN_INTERVAL_S = 1.0
MAX_INTERVAL_S = 3600.0
HANDLED_COMMANDS_KEPT = 50


@dataclass
class AgentConfig:
    ingest_url: str
    device_id: str
    device_secret: str
    kid: str = "k1"
    interval_s: float = 10.0
    batch_max: int = 50
    mode: str = "keepalive"
    require_cellular: bool = False
    cellular_gateways: tuple[str, ...] = (netpath.IPHONE_HOTSPOT_GATEWAY,)
    timeout_s: float = 20.0

    def validate(self) -> None:
        if not protocol.DEVICE_ID_RE.match(self.device_id):
            raise ValueError("DEVICE_ID must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
        if not protocol.SECRET_RE.match(self.device_secret):
            raise ValueError("DEVICE_SECRET must be 64 lowercase hex characters (see `fieldlink provision`)")
        if not protocol.KID_RE.match(self.kid):
            raise ValueError("DEVICE_KID must match ^[a-z0-9]{1,8}$")
        if not 1 <= self.batch_max <= protocol.MAX_READINGS_PER_ENVELOPE:
            raise ValueError(f"batch size must be 1..{protocol.MAX_READINGS_PER_ENVELOPE}")
        if not MIN_INTERVAL_S <= self.interval_s <= MAX_INTERVAL_S:
            raise ValueError(f"interval must be {MIN_INTERVAL_S:g}..{MAX_INTERVAL_S:g} seconds")


class Logger:
    """One JSON object per line, or a compact human line with --log pretty."""

    def __init__(self, pretty: bool = False, stream=None):
        self.pretty = pretty
        self.stream = stream or sys.stdout

    def __call__(self, level: str, evt: str, **fields: Any) -> None:
        if self.pretty:
            clock = time.strftime("%H:%M:%S")
            detail = " ".join(f"{k}={_fmt(v)}" for k, v in fields.items() if v is not None)
            line = f"{clock} {level.upper():5s} {evt:14s} {detail}"
        else:
            line = json.dumps(
                {"ts": _iso_now(), "level": level, "component": "device", "evt": evt}
                | {k: v for k, v in fields.items() if v is not None},
                separators=(",", ":"),
                default=str,
            )
        print(line, file=self.stream, flush=True)


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.2f}".rstrip("0").rstrip(".")
    if isinstance(v, (dict, list)):
        return json.dumps(v, separators=(",", ":"))
    return str(v)


def _iso_now() -> str:
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


class Agent:
    def __init__(
        self,
        config: AgentConfig,
        sensor: Sensor,
        store: Store,
        *,
        uplink: Uplink | None = None,
        log: Logger | None = None,
        clock=time.time,
        monotonic=time.monotonic,
        route=netpath.default_route,
        rng: random.Random | None = None,
    ):
        config.validate()
        self.cfg = config
        self.sensor = sensor
        self.store = store
        self.uplink = uplink or Uplink(config.ingest_url, config.mode, timeout=config.timeout_s)
        self.log = log or Logger()
        self._clock = clock
        self._monotonic = monotonic
        self._route = route
        self._rng = rng or random.Random()
        self._stop = threading.Event()
        self._failures = 0
        self._auth_failures = 0
        self._retry_at = 0.0  # monotonic time before which no send is attempted
        self._isolate = 0  # readings still to be sent one at a time after a rejected batch
        self._blocked_logged = False
        self.interval_s = float(store.get_setting("interval_s", config.interval_s))
        self.stats = {
            "samples": 0,
            "sample_errors": 0,
            "sent": 0,
            "requests": 0,
            "failures": 0,
            "up": 0,
            "down": 0,
        }

    # -- sampling -------------------------------------------------------------------
    def sample(self) -> dict[str, Any] | None:
        try:
            values = self.sensor.read()
        except SensorError as e:
            # No reading is better than an invented one. The gap in `ts` is the record.
            self.stats["sample_errors"] += 1
            self.log("warn", "sample_failed", error=str(e))
            return None
        reading = protocol.round_reading({"ts": int(self._clock() * 1000), **values})
        problem = protocol.reading_error({"seq": 0, **reading})
        if problem:
            self.stats["sample_errors"] += 1
            self.log("warn", "sample_invalid", error=problem, reading=reading)
            return None
        stored = self.store.enqueue(reading)
        self.stats["samples"] += 1
        return stored

    # -- sending --------------------------------------------------------------------
    def _backoff(self, failures: int, base: float, cap: float, floor: float = 0.0) -> float:
        ceiling = min(cap, base * (2 ** min(failures - 1, 16)))
        # "Equal jitter": at least half the ceiling, so retries spread out without
        # a fleet coming back from the same outage all hitting at once.
        return max(floor, ceiling / 2 + self._rng.uniform(0, ceiling / 2))

    def flush(self) -> str:
        """Try to send one batch. Returns what happened:
        empty | sent | waiting | blocked | retry | auth | rejected"""
        if self.store.pending() == 0:
            return "empty"
        if self._monotonic() < self._retry_at:
            return "waiting"

        if self.cfg.require_cellular:
            route = self._route()
            if not route.is_cellular(self.cfg.cellular_gateways):
                if not self._blocked_logged:
                    self.log(
                        "warn",
                        "path_blocked",
                        route=str(route),
                        expected_gateway=list(self.cfg.cellular_gateways),
                        pending=self.store.pending(),
                        note="not sending: default route is not the cellular router",
                    )
                    self._blocked_logged = True
                self.uplink.close()  # never reuse a connection made over another path
                self._retry_at = self._monotonic() + 5
                return "blocked"
            if self._blocked_logged:
                self.log("info", "path_ok", route=str(route), pending=self.store.pending())
                self._blocked_logged = False

        limit = 1 if self._isolate > 0 else self.cfg.batch_max
        batch = self.store.peek(limit)
        seqs = [r["seq"] for r in batch]
        acks = list(self.store.get_setting("acks", []))[: protocol.MAX_ACKS]
        body = protocol.encode_envelope(
            self.cfg.device_id,
            batch,
            epoch=self.store.epoch,
            sent_ts=int(self._clock() * 1000),
            acks=acks,
        )
        headers = {
            "authorization": protocol.auth_header(
                self.cfg.device_secret, self.cfg.device_id, self.cfg.kid, body
            )
        }
        self.store.mark_attempt(seqs)
        self.stats["requests"] += 1
        common = {"n": len(seqs), "seq_min": seqs[0], "seq_max": seqs[-1], "pending": self.store.pending()}

        try:
            res = self.uplink.post("/v1/telemetry", body.encode(), headers)
        except TransportError as e:
            self._failures += 1
            self.stats["failures"] += 1
            delay = self._backoff(self._failures, BACKOFF_BASE_S, BACKOFF_CAP_S)
            self._retry_at = self._monotonic() + delay
            self.log("warn", "send_failed", stage=e.stage, error=str(e), retry_in_s=round(delay, 1), **common)
            return "retry"

        self.stats["up"] += res.wire_up
        self.stats["down"] += res.wire_down
        wire = {
            "status": res.status,
            "rtt_ms": round(res.t_total_ms),
            "wire_up": res.wire_up,
            "wire_down": res.wire_down,
            "new_conn": res.new_connection,
        }
        reply = _json(res.body)

        if res.status == 200:
            return self._on_ok(batch, acks, reply, common, wire)

        if res.status in (400, 413):
            self._failures = 0
            if len(batch) > 1:
                self._isolate = len(batch)
                self.log(
                    "warn", "batch_rejected", error=reply.get("error"), isolating=len(batch), **common, **wire
                )
                return "rejected"
            reason = f"{res.status} {reply.get('error', '')}: {'; '.join(map(str, reply.get('details', [])))}".strip()
            self.store.settle([], {seqs[0]: reason})
            self._isolate = max(0, self._isolate - 1)
            self.log("error", "dead_letter", seq=seqs[0], reason=reason, req_id=reply.get("req_id"), **wire)
            return "rejected"

        if res.status in (401, 403):
            self._auth_failures += 1
            delay = self._backoff(self._auth_failures, AUTH_BACKOFF_S, AUTH_BACKOFF_CAP_S)
            self._retry_at = self._monotonic() + delay
            self.log(
                "error",
                "auth_rejected",
                error=reply.get("error"),
                req_id=reply.get("req_id"),
                retry_in_s=round(delay),
                note="readings are kept; check DEVICE_ID / DEVICE_SECRET / kid, or whether the device was disabled",
                **common,
                **wire,
            )
            return "auth"

        # 429, 5xx, or anything unexpected: treat as transient.
        self._failures += 1
        self.stats["failures"] += 1
        delay = self._backoff(self._failures, BACKOFF_BASE_S, BACKOFF_CAP_S, floor=_retry_after(res))
        self._retry_at = self._monotonic() + delay
        self.log(
            "warn",
            "send_failed",
            stage="http",
            error=reply.get("error"),
            retry_in_s=round(delay, 1),
            **common,
            **wire,
        )
        return "retry"

    def _on_ok(
        self, batch: list[dict[str, Any]], acks: list[str], reply: dict[str, Any], common: dict, wire: dict
    ) -> str:
        self._failures = self._auth_failures = 0
        dead = {
            r["seq"]: str(r.get("reason", "rejected"))
            for r in reply.get("rejected", [])
            if isinstance(r, dict) and isinstance(r.get("seq"), int)
        }
        self.store.settle([r["seq"] for r in batch], dead)
        self.stats["sent"] += len(batch)
        if self._isolate > 0:
            self._isolate -= len(batch)
        if acks:
            remaining = [a for a in self.store.get_setting("acks", []) if a not in acks]
            self.store.set_setting("acks", remaining)
        latest = batch[-1]
        self.log(
            "info",
            "sent",
            **{**common, "pending": self.store.pending()},
            accepted=reply.get("accepted"),
            duplicate=reply.get("duplicate"),
            rejected=len(dead) or None,
            alerts=reply.get("alerts"),
            temp_c=latest.get("temp_c"),
            on_mains=latest.get("on_mains"),
            **wire,
        )
        for seq, reason in dead.items():
            self.log("error", "dead_letter", seq=seq, reason=reason)
        for cmd in reply.get("cmds", []):
            self._handle_command(cmd)
        return "sent"

    # -- downlink -------------------------------------------------------------------
    def _handle_command(self, cmd: Any) -> None:
        if not isinstance(cmd, dict) or not isinstance(cmd.get("id"), str):
            return
        cmd_id, name, args = cmd["id"], cmd.get("name"), cmd.get("args") or {}
        handled: list[str] = self.store.get_setting("handled", [])
        if cmd_id not in handled:
            # Commands are delivered at least once. Apply each id only once.
            result = self._apply_command(name, args)
            self.log("info", "command", id=cmd_id, name=name, args=args, result=result)
            self.store.set_setting("handled", [*handled, cmd_id][-HANDLED_COMMANDS_KEPT:])
        acks: list[str] = self.store.get_setting("acks", [])
        if cmd_id not in acks:
            self.store.set_setting("acks", [*acks, cmd_id])

    def _apply_command(self, name: Any, args: dict[str, Any]) -> str:
        if name == "set_interval":
            seconds = args.get("seconds")
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
                return "ignored: seconds must be a number"
            self.interval_s = float(max(MIN_INTERVAL_S, min(MAX_INTERVAL_S, seconds)))
            self.store.set_setting("interval_s", self.interval_s)
            return f"interval is now {self.interval_s:g}s"
        if name == "ping":
            return "pong"
        # Acknowledged anyway, so the backend stops re-sending something this
        # firmware will never understand.
        return "ignored: unsupported command"

    # -- main loop ------------------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()

    def run(self, max_samples: int | None = None) -> None:
        self.log(
            "info",
            "agent_start",
            device_id=self.cfg.device_id,
            sensor=self.sensor.describe(),
            interval_s=self.interval_s,
            mode=self.cfg.mode,
            require_cellular=self.cfg.require_cellular,
            route=str(self._route()),
            **self.store.stats(),
        )
        next_sample = self._monotonic()
        try:
            while not self._stop.is_set():
                now = self._monotonic()
                if now >= next_sample:
                    self.sample()
                    next_sample += self.interval_s
                    if next_sample < now:  # the machine slept; do not fire a burst of catch-up samples
                        next_sample = now + self.interval_s
                    if (
                        max_samples is not None
                        and self.stats["samples"] + self.stats["sample_errors"] >= max_samples
                    ):
                        self._drain()
                        break
                # Drain: keep sending while batches are going through.
                while not self._stop.is_set() and self.flush() in ("sent", "rejected"):
                    pass
                wake = next_sample
                if self.store.pending() > 0:
                    wake = min(wake, max(self._retry_at, self._monotonic() + 0.2))
                self._stop.wait(max(0.05, wake - self._monotonic()))
        finally:
            self.uplink.close()
            self.log("info", "agent_stop", **self.stats, **self.store.stats())

    def _drain(self, attempts: int = 5) -> None:
        for _ in range(attempts):
            if self.flush() in ("empty", "blocked", "auth"):
                return
            if self._monotonic() < self._retry_at:
                self._stop.wait(self._retry_at - self._monotonic())


def _json(body: bytes) -> dict[str, Any]:
    try:
        value = json.loads(body)
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def _retry_after(res: Result) -> float:
    try:
        return max(0.0, min(BACKOFF_CAP_S, float(res.headers.get("retry-after", "0"))))
    except ValueError:
        return 0.0
