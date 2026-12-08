"""Wireless benchmark harness. Methodology and results: BENCHMARK.md.

    fieldlink bench run     execute a plan, write raw per-request data
    fieldlink bench probe   find how long an idle keep-alive connection survives
    fieldlink bench idle    control run: send nothing, record what the SIM bills anyway
    fieldlink bench report  turn raw data into percentiles and a cost table

The question it answers: over a Telnyx SIM, how many bytes does one telemetry
report really cost, and how does that depend on (a) how connections are used
and (b) how many readings share a request?

Two independent measurements are taken, because either alone can mislead:

  device side  bytes this process wrote to and read from the TCP socket, per
               request (see transport.py for exactly what that includes)
  SIM side     the SIM's billed data counter from the Telnyx Wireless API,
               read through the fleet API before and after

Everything the harness observes goes into the run directory as it happens:

    meta.json        environment, plan, operator notes, route checks
    requests.jsonl   one line per request, never aggregated or filtered
    sim.jsonl        every SIM counter reading, with the time it was taken
    summary.json     written by `bench report`; derived, reproducible from the above

Benchmark traffic is sent as its own device (default ``bench-01``) in a fresh
sequence epoch, so it never collides with a real device's seq numbers and is
recognisable on the backend.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import ssl
import sys
import time
from pathlib import Path
from typing import Any

from . import netpath, protocol, sensors
from .admin import ApiError, FleetApi
from .transport import MODES, TransportError, Uplink

DEFAULT_PLAN: dict[str, Any] = {
    "description": "connection strategy x batch size",
    "pace_s": 1.0,
    "cells": [
        {"name": "fresh-b1", "mode": "fresh", "batch": 1, "requests": 200},
        {"name": "resume-b1", "mode": "resume", "batch": 1, "requests": 200},
        {"name": "keepalive-b1", "mode": "keepalive", "batch": 1, "requests": 200},
        {"name": "fresh-b10", "mode": "fresh", "batch": 10, "requests": 50},
        {"name": "keepalive-b10", "mode": "keepalive", "batch": 10, "requests": 50},
        {"name": "fresh-b50", "mode": "fresh", "batch": 50, "requests": 30},
        {"name": "keepalive-b50", "mode": "keepalive", "batch": 50, "requests": 30},
    ],
}

REPORT_INTERVALS_S = (10, 60, 300, 900, 3600)
SECONDS_PER_MONTH = 30 * 24 * 3600


def percentile(sorted_values: list[float], p: float) -> float | None:
    """Nearest-rank percentile: always a value that was actually observed."""
    if not sorted_values:
        return None
    rank = max(1, math.ceil(p / 100 * len(sorted_values)))
    return sorted_values[rank - 1]


def _iso(t: float | None = None) -> str:
    t = time.time() if t is None else t
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


def _append(path: Path, record: dict[str, Any]) -> None:
    with path.open("a") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


class Session:
    """Shared setup for run / probe / idle: output directory, bench device, SIM reads."""

    def __init__(self, args: argparse.Namespace, kind: str):
        self.args = args
        self.ingest_url = args.ingest_url or os.environ.get("INGEST_URL", "")
        if not self.ingest_url:
            raise ValueError("INGEST_URL is not set")
        self.gateways = tuple(args.cellular_gateway or [netpath.IPHONE_HOTSPOT_GATEWAY])
        self.route_start = netpath.default_route()
        self.on_cellular_router = self.route_start.is_cellular(self.gateways)
        if not self.on_cellular_router and not args.allow_non_cellular:
            raise ValueError(
                f"default route is {self.route_start}, not the cellular router ({', '.join(self.gateways)}). "
                "A benchmark over any other path measures the wrong network. Join the hotspot, or pass "
                "--allow-non-cellular to exercise the harness (the run is then labelled as such)."
            )

        self.run_id = args.run_id or time.strftime(f"%Y%m%dT%H%M%SZ-{kind}", time.gmtime())
        self.out = Path(args.out) / self.run_id
        self.out.mkdir(parents=True, exist_ok=False)

        self.api: FleetApi | None = None
        self.api_calls = 0  # the harness's own requests over the link under test
        self.path_violations = 0
        self.device_id = args.device_id
        self.secret = ""
        self.kid = "k1"
        admin_url, admin_token = os.environ.get("FLEET_API_URL", ""), os.environ.get("FLEET_ADMIN_TOKEN", "")
        if admin_url and admin_token:
            self.api = FleetApi(admin_url, admin_token)
            self.api_calls += 1
            provisioned = self.api.provision(
                self.device_id, sim_card_id=args.sim or None, label="benchmark harness"
            )
            self.secret = provisioned["secret"]
            self.kid = (provisioned.get("device") or {}).get("kid", "k1")
        elif getattr(args, "as_real_device", False):
            self.device_id = os.environ.get("DEVICE_ID", "")
            self.secret = os.environ.get("DEVICE_SECRET", "")
            self.kid = os.environ.get("DEVICE_KID", "k1")
            if not (self.device_id and self.secret):
                raise ValueError("--as-real-device needs DEVICE_ID and DEVICE_SECRET")
            print(
                f"note: sending benchmark traffic as the real device {self.device_id}. Its readings on the "
                "backend will include synthetic back-dated ones under a new sequence epoch, and SIM-side "
                "usage will not be recorded.",
                file=sys.stderr,
            )
        else:
            # Never fall back to the real device's identity by default: the
            # benchmark opens a new sequence epoch and sends back-dated copies of
            # one reading, which would land in that device's history.
            raise ValueError(
                "set FLEET_API_URL + FLEET_ADMIN_TOKEN so the benchmark can register its own device "
                f"('{self.device_id}'). To send as DEVICE_ID instead, and accept benchmark traffic in "
                "that device's data, pass --as-real-device."
            )

        self.sim_available = False
        first = self.sim_snapshot("start")
        self.sim_available = first is not None

        notes = dict(pair.split("=", 1) for pair in (args.note or []) if "=" in pair)
        self.meta: dict[str, Any] = {
            "run_id": self.run_id,
            "kind": kind,
            "started": _iso(),
            "path": "cellular-router"
            if self.on_cellular_router
            else "NOT-CELLULAR (harness exercise only; not a result)",
            "route_start": {"gateway": self.route_start.gateway, "interface": self.route_start.interface},
            "expected_gateways": list(self.gateways),
            "ingest_url": self.ingest_url,
            "device_id": self.device_id,
            "sim_side_recorded": self.sim_available,
            "host": {
                "system": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "python": platform.python_version(),
                "openssl": ssl.OPENSSL_VERSION,
            },
            # Things the harness cannot observe; the operator records them (see BENCHMARK.md).
            "operator_notes": notes,
        }
        if self.sim_available:
            self.meta["network_seen_start"] = self.network_view()
        self.write_meta()

    def network_view(self) -> list[dict[str, Any]] | dict[str, str]:
        """The SIM's latest connectivity log entries: radio technology, serving network, APN.

        This is the mobile network's own record, so it documents the environment
        without relying on what the operator typed. Best effort: a failure is
        recorded, never fatal.
        """
        assert self.api is not None
        self.api_calls += 1
        try:
            return self.api.sim_sessions(self.device_id, 5).get("sessions", [])
        except (ApiError, OSError) as e:
            return {"error": str(e)}

    def uplink(self, mode: str) -> Uplink:
        """An uplink for benchmark traffic. On a cellular run every connection it
        opens is IPv4 and is checked to be leaving through the router, so a
        request cannot be measured over another path and filed under this one."""
        if not self.on_cellular_router:
            return Uplink(self.ingest_url, mode, timeout=30)
        return Uplink(
            self.ingest_url,
            mode,
            timeout=30,
            ipv4_only=True,
            on_connect=lambda sock: netpath.verify_socket(sock, self.gateways),
        )

    def write_meta(self) -> None:
        (self.out / "meta.json").write_text(json.dumps(self.meta, indent=2) + "\n")

    def sim_snapshot(self, label: str) -> dict[str, Any] | None:
        """Read the SIM's billed-data counter (live, not cached) and log it with the time taken."""
        if self.api is None:
            return None
        self.api_calls += 1
        try:
            sim = self.api.call("GET", f"/v1/devices/{self.device_id}?sim=fresh").get("sim")
        except ApiError as e:
            _append(self.out / "sim.jsonl", {"t": _iso(), "label": label, "error": str(e)})
            return None
        if not sim:
            return None
        record = {
            "t": _iso(),
            "label": label,
            "consumed_mb": sim.get("consumed_mb"),
            "limit_mb": sim.get("limit_mb"),
            "status": sim.get("status"),
            "live_data_session": sim.get("live_data_session"),
        }
        _append(self.out / "sim.jsonl", record)
        return record

    def settle(self, seconds: float, every: float = 30.0) -> None:
        """Keep reading the SIM counter after traffic stops: it is updated with a delay."""
        if not self.sim_available or seconds <= 0:
            return
        print(f"watching the SIM counter for {seconds:.0f} s after the run (it lags the traffic)")
        deadline = time.time() + seconds
        while time.time() < deadline:
            time.sleep(min(every, max(0.0, deadline - time.time())))
            snap = self.sim_snapshot("settle")
            if snap:
                print(f"  {snap['t']}  consumed {snap['consumed_mb']} MB")

    def finish(self) -> None:
        route_end = netpath.default_route()
        self.meta["finished"] = _iso()
        self.meta["route_end"] = {"gateway": route_end.gateway, "interface": route_end.interface}
        self.meta["route_changed_during_run"] = route_end != self.route_start
        # Requests refused locally because their connection was not leaving through the cellular router.
        self.meta["path_violations"] = self.path_violations
        if self.sim_available:
            self.meta["network_seen_end"] = self.network_view()
        # The SIM counter also saw these: each is a separate HTTPS connection over the same link.
        self.meta["harness_api_calls"] = self.api_calls
        self.write_meta()
        print(f"raw data: {self.out}")


def _payload_reading(sensor: sensors.Sensor) -> dict[str, Any]:
    return protocol.round_reading(sensor.read())


def _send(uplink: Uplink, session: Session, body: str) -> dict[str, Any]:
    headers = {"authorization": protocol.auth_header(session.secret, session.device_id, session.kid, body)}
    record: dict[str, Any] = {"t": _iso(), "body_bytes": len(body)}
    try:
        res = uplink.post("/v1/telemetry", body.encode(), headers)
    except TransportError as e:
        record.update({"ok": False, "error": str(e), "stage": e.stage})
        if e.stage == "path":
            session.path_violations += 1
        return record
    record.update(
        {
            "ok": res.status == 200,
            "status": res.status,
            "wire_up": res.wire_up,
            "wire_down": res.wire_down,
            "t_dns_ms": _r(res.t_dns_ms),
            "t_connect_ms": _r(res.t_connect_ms),
            "t_tls_ms": _r(res.t_tls_ms),
            "t_ttfb_ms": _r(res.t_ttfb_ms),
            "t_total_ms": _r(res.t_total_ms),
            "new_connection": res.new_connection,
            "session_reused": res.session_reused,
            "tls_version": res.tls_version,
            "retried": res.retried,
        }
    )
    return record


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 2)


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def cmd_run(args: argparse.Namespace) -> int:
    plan = json.loads(Path(args.plan).read_text()) if args.plan else DEFAULT_PLAN
    for cell in plan["cells"]:
        if cell["mode"] not in MODES or not 1 <= cell["batch"] <= protocol.MAX_READINGS_PER_ENVELOPE:
            raise ValueError(f"bad cell in plan: {cell}")
    if args.requests:
        for cell in plan["cells"]:
            cell["requests"] = min(cell["requests"], args.requests)
    pace = float(args.pace if args.pace is not None else plan.get("pace_s", 1.0))

    session = Session(args, "run")
    sensor = sensors.load(args.sensor)
    session.meta.update({"plan": plan, "pace_s": pace, "payload_sensor": sensor.describe()})
    session.write_meta()

    epoch = int(time.time())
    seq = 0
    requests_path = session.out / "requests.jsonl"
    try:
        for cell in plan["cells"]:
            name, mode, batch, count = cell["name"], cell["mode"], cell["batch"], cell["requests"]
            route = netpath.default_route()
            if session.on_cellular_router and not route.is_cellular(session.gateways):
                raise ValueError(
                    f"route changed to {route} before cell {name}; stopping so the data stays clean"
                )
            session.sim_snapshot(f"before:{name}")
            print(f"{name}: {count} requests, mode={mode}, batch={batch}")
            uplink = session.uplink(mode)
            failures = 0
            try:
                for i in range(count):
                    started = time.monotonic()
                    base = _payload_reading(sensor)
                    now = int(time.time() * 1000)
                    readings = [
                        {"seq": seq + k, "ts": now - (batch - 1 - k) * 10_000, **base} for k in range(batch)
                    ]
                    seq += batch
                    body = protocol.encode_envelope(session.device_id, readings, epoch=epoch, sent_ts=now)
                    record = {
                        "cell": name,
                        "mode": mode,
                        "batch": batch,
                        "i": i,
                        **_send(uplink, session, body),
                    }
                    _append(requests_path, record)
                    failures += 0 if record["ok"] else 1
                    time.sleep(max(0.0, pace - (time.monotonic() - started)))
            finally:
                uplink.close()
            # Connection teardown (close_notify) is on the wire but belongs to no single request.
            _append(
                requests_path,
                {
                    "cell": name,
                    "mode": mode,
                    "batch": batch,
                    "i": None,
                    "kind": "cell_totals",
                    "t": _iso(),
                    "lifetime_up": uplink.total_up,
                    "lifetime_down": uplink.total_down,
                    "connections_opened": uplink.connections_opened,
                    "failures": failures,
                },
            )
            session.sim_snapshot(f"after:{name}")
            if cell.get("settle_s") or args.cell_settle:
                session.settle(float(cell.get("settle_s") or args.cell_settle))
    except KeyboardInterrupt:
        session.meta["interrupted"] = True
    finally:
        session.sim_snapshot("end")
        session.settle(args.settle)
        session.finish()
    return 0


# ---------------------------------------------------------------------------
# probe: idle keep-alive survival
# ---------------------------------------------------------------------------


def cmd_probe(args: argparse.Namespace) -> int:
    """For each idle gap: send, wait, send again on the same connection. Did it survive?"""
    gaps = [float(g) for g in args.gaps.split(",")]
    session = Session(args, "probe")
    session.meta["gaps_s"] = gaps
    session.write_meta()
    sensor = sensors.load(args.sensor)
    epoch = int(time.time())
    seq = 0
    path = session.out / "requests.jsonl"

    def one(uplink: Uplink, gap: float, phase: str) -> dict[str, Any]:
        nonlocal seq
        now = int(time.time() * 1000)
        body = protocol.encode_envelope(
            session.device_id, [{"seq": seq, "ts": now, **_payload_reading(sensor)}], epoch=epoch, sent_ts=now
        )
        seq += 1
        record = {
            "cell": f"idle-{gap:g}s",
            "mode": "keepalive",
            "batch": 1,
            "gap_s": gap,
            "phase": phase,
            **_send(uplink, session, body),
        }
        _append(path, record)
        return record

    try:
        for gap in gaps:
            for trial in range(args.trials):
                uplink = session.uplink("keepalive")
                try:
                    one(uplink, gap, "open")
                    print(f"idle {gap:g}s (trial {trial + 1}/{args.trials}) ...", end=" ", flush=True)
                    time.sleep(gap)
                    after = one(uplink, gap, "after_idle")
                    survived = (
                        after.get("ok") and not after.get("new_connection") and not after.get("retried")
                    )
                    print(
                        "connection survived"
                        if survived
                        else f"connection gone ({after.get('error') or 'reopened'})"
                    )
                finally:
                    uplink.close()
    except KeyboardInterrupt:
        session.meta["interrupted"] = True
    finally:
        session.finish()
    return 0


# ---------------------------------------------------------------------------
# idle: control run
# ---------------------------------------------------------------------------


def cmd_idle(args: argparse.Namespace) -> int:
    """Send nothing for a while. Whatever the SIM counter moves by is traffic that is not ours."""
    session = Session(args, "idle")
    if not session.sim_available:
        raise ValueError(
            "the idle control needs SIM-side usage: set FLEET_API_URL + FLEET_ADMIN_TOKEN and pass --sim"
        )
    session.meta["duration_s"] = args.duration
    session.write_meta()
    print(f"idle control: sending no telemetry for {args.duration:.0f} s")
    try:
        session.settle(args.duration, every=args.every)
    except KeyboardInterrupt:
        session.meta["interrupted"] = True
    finally:
        session.sim_snapshot("end")
        session.finish()
    return 0


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def summarize_run(run_dir: Path) -> dict[str, Any]:
    meta = json.loads((run_dir / "meta.json").read_text())
    rows = _read_jsonl(run_dir / "requests.jsonl")
    sims = [s for s in _read_jsonl(run_dir / "sim.jsonl") if s.get("consumed_mb") is not None]
    requests = [r for r in rows if r.get("kind") != "cell_totals"]
    totals = {r["cell"]: r for r in rows if r.get("kind") == "cell_totals"}

    cells: list[dict[str, Any]] = []
    for name in dict.fromkeys(r["cell"] for r in requests):
        mine = [r for r in requests if r["cell"] == name]
        ok = [r for r in mine if r.get("ok")]
        batch = mine[0]["batch"]
        cell: dict[str, Any] = {
            "cell": name,
            "mode": mine[0]["mode"],
            "batch": batch,
            "requests": len(mine),
            "ok": len(ok),
            "failed": len(mine) - len(ok),
            "retried_on_new_connection": sum(1 for r in ok if r.get("retried")),
            "new_connections": sum(1 for r in ok if r.get("new_connection")),
            "tls_resumed": sum(1 for r in ok if r.get("session_reused")),
        }
        if "gap_s" in mine[0]:
            after = [r for r in mine if r.get("phase") == "after_idle"]
            cell["gap_s"] = mine[0]["gap_s"]
            cell["trials"] = len(after)
            cell["survived"] = sum(
                1 for r in after if r.get("ok") and not r.get("new_connection") and not r.get("retried")
            )
        if ok:
            for key, label in (("wire_up", "up"), ("wire_down", "down")):
                values = sorted(r[key] for r in ok)
                cell[f"bytes_{label}_p50"] = percentile(values, 50)
                cell[f"bytes_{label}_mean"] = round(sum(values) / len(values), 1)
            per_request = sorted(r["wire_up"] + r["wire_down"] for r in ok)
            cell["bytes_total_p50"] = percentile(per_request, 50)
            cell["bytes_total_mean"] = round(sum(per_request) / len(per_request), 1)
            cell["bytes_per_reading_mean"] = round(cell["bytes_total_mean"] / batch, 1)
            cell["body_bytes_mean"] = round(sum(r["body_bytes"] for r in ok) / len(ok), 1)
            cell["payload_share"] = round(cell["body_bytes_mean"] / cell["bytes_total_mean"], 4)
            latencies = sorted(r["t_total_ms"] for r in ok)
            cell["latency_ms"] = {
                "n": len(latencies),
                "min": latencies[0],
                "p50": percentile(latencies, 50),
                "p95": percentile(latencies, 95),
                # With fewer than 100 samples the 99th percentile is just the maximum; say so instead.
                "p99": percentile(latencies, 99) if len(latencies) >= 100 else None,
                "max": latencies[-1],
            }
            handshakes = sorted(r["t_tls_ms"] for r in ok if r.get("t_tls_ms") is not None)
            if handshakes:
                cell["tls_handshake_ms_p50"] = percentile(handshakes, 50)
        if name in totals:
            t = totals[name]
            cell["device_bytes_lifetime"] = t["lifetime_up"] + t["lifetime_down"]
            before = next((s for s in sims if s["label"] == f"before:{name}"), None)
            after = next((s for s in sims if s["label"] == f"after:{name}"), None)
            if before and after:
                cell["sim_delta_mb_immediate"] = round(after["consumed_mb"] - before["consumed_mb"], 4)
        cells.append(cell)

    summary: dict[str, Any] = {
        "run_id": meta["run_id"],
        "kind": meta["kind"],
        "path": meta["path"],
        "started": meta.get("started"),
        "finished": meta.get("finished"),
        "interrupted": bool(meta.get("interrupted")),
        "route_changed_during_run": meta.get("route_changed_during_run"),
        "path_violations": meta.get("path_violations"),
        "harness_api_calls": meta.get("harness_api_calls"),
        "complete": "finished" in meta,
        "operator_notes": meta.get("operator_notes", {}),
        "network_seen": _network_summary(meta),
        "cells": cells,
    }
    device_total = sum(t["lifetime_up"] + t["lifetime_down"] for t in totals.values())
    if device_total:
        summary["device_bytes_total"] = device_total
        summary["device_mb_total"] = round(device_total / 1e6, 4)
    if len(sims) >= 2:
        first, last = sims[0], sims[-1]
        summary["sim"] = {
            "first": first,
            "last": last,
            "delta_mb": round(last["consumed_mb"] - first["consumed_mb"], 4),
            "readings": len(sims),
            "distinct_values": len({s["consumed_mb"] for s in sims}),
        }
        if device_total and summary["sim"]["delta_mb"] > 0:
            # How many bytes the SIM was billed for each byte this process saw on its socket.
            summary["sim_to_device_ratio"] = round(summary["sim"]["delta_mb"] * 1e6 / device_total, 3)
    return summary


def cost_table(
    cells: list[dict[str, Any]], usd_per_mb: float | None, overhead_ratio: float
) -> list[dict[str, Any]]:
    """Project measured bytes per report onto reporting intervals.

    One report per interval, one reading per report (the batch-1 cells), device-side
    bytes multiplied by ``overhead_ratio`` (SIM-billed bytes per device-side byte; 1.0
    if it was not measured). Decimal megabytes (1 MB = 10^6 bytes).
    """
    rows = []
    for cell in cells:
        if cell.get("batch") != 1 or "bytes_total_mean" not in cell or "gap_s" in cell:
            continue
        for interval in REPORT_INTERVALS_S:
            reports = SECONDS_PER_MONTH / interval
            mb = cell["bytes_total_mean"] * overhead_ratio * reports / 1e6
            rows.append(
                {
                    "cell": cell["cell"],
                    "mode": cell["mode"],
                    "interval_s": interval,
                    "reports_per_month": round(reports),
                    "mb_per_month": round(mb, 2),
                    "usd_per_month": None if usd_per_mb is None else round(mb * usd_per_mb, 4),
                }
            )
    return rows


def _md_table(headers: list[str], rows: list[list[Any]]) -> str:
    def fmt(v: Any) -> str:
        if v is None:
            return "n/a"
        if isinstance(v, float):
            return f"{v:,.1f}" if abs(v) >= 100 else f"{v:,.2f}".rstrip("0").rstrip(".")
        if isinstance(v, int) and not isinstance(v, bool):
            return f"{v:,}"
        return str(v)

    out = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" if i == 0 else "---:" for i in range(len(headers))) + "|",
    ]
    out.extend("| " + " | ".join(fmt(v) for v in row) + " |" for row in rows)
    return "\n".join(out)


def _network_summary(meta: dict[str, Any]) -> str | None:
    """One line from the SIM's connectivity log: every distinct (radio, network, APN) seen around the run."""
    seen: list[str] = []
    for key in ("network_seen_start", "network_seen_end"):
        rows = meta.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            parts = [
                row.get("rat"),
                row.get("plmn") and f"PLMN {row['plmn']}",
                row.get("apn") and f"APN {row['apn']}",
            ]
            text = ", ".join(p for p in parts if p)
            if text and text not in seen:
                seen.append(text)
    return "; ".join(seen) or None


def render_markdown(
    summary: dict[str, Any],
    costs: list[dict[str, Any]],
    usd_per_mb: float | None,
    rate_source: str | None,
    ratio: float,
) -> str:
    lines = [f"### Run `{summary['run_id']}` ({summary['kind']})", ""]
    lines.append(f"- Path: **{summary['path']}**")
    lines.append(
        f"- Started {summary['started']}, "
        + (f"finished {summary['finished']}" if summary.get("complete", True) else "**never finished**")
        + (" (interrupted)" if summary["interrupted"] else "")
    )
    if not summary.get("complete", True):
        lines.append(
            "- **This run stopped without closing its records** (the process died or lost its link). "
            "What follows is partial, and whether the route held to the end was not recorded."
        )
    if summary.get("route_changed_during_run"):
        lines.append("- **The default route changed during this run.** Treat the data as contaminated.")
    if summary.get("path_violations"):
        lines.append(
            f"- **{summary['path_violations']} request(s) were refused locally** because their connection was "
            "not leaving through the cellular router. They were not sent and are counted as failures."
        )
    if summary.get("network_seen"):
        lines.append(f"- Network, as recorded by Telnyx for this SIM: {summary['network_seen']}")
    for key, value in summary["operator_notes"].items():
        lines.append(f"- {key} (operator note): {value}")
    lines.append("")

    measured = [c for c in summary["cells"] if "bytes_total_mean" in c and "gap_s" not in c]
    if measured:
        lines.append("Bytes on the wire per request (device side; TLS records, both directions):")
        lines.append("")
        lines.append(
            _md_table(
                [
                    "cell",
                    "n ok / sent",
                    "up p50",
                    "down p50",
                    "total mean",
                    "per reading",
                    "JSON body",
                    "body share",
                ],
                [
                    [
                        c["cell"],
                        f"{c['ok']} / {c['requests']}",
                        c["bytes_up_p50"],
                        c["bytes_down_p50"],
                        c["bytes_total_mean"],
                        c["bytes_per_reading_mean"],
                        c["body_bytes_mean"],
                        f"{c['payload_share'] * 100:.1f}%",
                    ]
                    for c in measured
                ],
            )
        )
        lines.append("")
        lines.append("Request latency, ms (connection setup included when one was opened):")
        lines.append("")
        lines.append(
            _md_table(
                ["cell", "n", "min", "p50", "p95", "p99", "max", "TLS handshake p50"],
                [
                    [
                        c["cell"],
                        c["latency_ms"]["n"],
                        c["latency_ms"]["min"],
                        c["latency_ms"]["p50"],
                        c["latency_ms"]["p95"],
                        c["latency_ms"]["p99"] if c["latency_ms"]["p99"] is not None else "n/a (n < 100)",
                        c["latency_ms"]["max"],
                        c.get("tls_handshake_ms_p50"),
                    ]
                    for c in measured
                ],
            )
        )
        lines.append("")

    probes = [c for c in summary["cells"] if "gap_s" in c]
    if probes:
        lines.append("Idle keep-alive survival:")
        lines.append("")
        lines.append(
            _md_table(
                ["idle gap, s", "trials", "connection survived"],
                [[c["gap_s"], c["trials"], c["survived"]] for c in probes],
            )
        )
        lines.append("")

    sim = summary.get("sim")
    if sim:
        lines.append("SIM-side ground truth (Telnyx Wireless API, `current_billing_period_consumed_data`):")
        lines.append("")
        lines.append(f"- first reading {sim['first']['consumed_mb']} MB at {sim['first']['t']}")
        lines.append(f"- last reading {sim['last']['consumed_mb']} MB at {sim['last']['t']}")
        lines.append(
            f"- delta **{sim['delta_mb']} MB** over {sim['readings']} readings ({sim['distinct_values']} distinct values)"
        )
        if "device_mb_total" in summary:
            lines.append(f"- device side counted **{summary['device_mb_total']} MB** over the same period")
        if "sim_to_device_ratio" in summary:
            lines.append(
                f"- ratio SIM / device: **{summary['sim_to_device_ratio']}** (an upper bound, see below)"
            )
            calls = summary.get("harness_api_calls")
            lines.append(
                "- what the SIM delta contains besides the telemetry: "
                + (
                    f"the harness's own {calls} fleet-API calls"
                    if calls
                    else "the harness's own fleet-API calls"
                )
                + " (each a separate HTTPS connection over the same link, not counted on the device side), "
                "and anything else the laptop or phone sent while the run and its settle window lasted. "
                "The idle control measures the second; neither is subtracted here."
            )
            lines.append(
                "- units: the device side is in 10^6-byte megabytes and the SIM counter is taken at face "
                "value. If the platform's megabyte is 2^20 bytes, the ratio shown is 4.9 % low."
            )
        elif sim["delta_mb"] <= 0:
            lines.append(
                "- the counter did not move while it was being watched, so no SIM / device ratio can be "
                "computed from this run (the counter lags; watch longer with --settle, or send more data)"
            )
        lines.append("")
    elif summary["kind"] == "run":
        lines.append(
            "SIM-side usage was not recorded for this run, so there is no ground truth to compare against."
        )
        lines.append("")

    if costs:
        note = f"SIM/device ratio applied: {ratio:g}" + (
            " (measured in this run; it includes the non-telemetry traffic listed above, so it overstates)"
            if ratio != 1.0
            else " (none measured; device-side bytes only)"
        )
        rate = (
            "no rate supplied, so no dollar figures"
            if usd_per_mb is None
            else f"${usd_per_mb:g} per MB ({rate_source or 'source not given'})"
        )
        lines.append(f"Projected monthly data per device, one reading per report. {note}. Rate: {rate}.")
        lines.append("")
        lines.append(
            "A keep-alive row is only achievable at intervals shorter than the idle time a connection "
            "survives on this network (see the probe run); beyond that, every report pays for a new "
            "handshake and the fresh or resume row applies."
        )
        lines.append("")
        lines.append(
            _md_table(
                ["cell", "interval, s", "reports / month", "MB / month", "USD / month"],
                [
                    [
                        r["cell"],
                        r["interval_s"],
                        r["reports_per_month"],
                        r["mb_per_month"],
                        r["usd_per_month"],
                    ]
                    for r in costs
                ],
            )
        )
        lines.append("")
    return "\n".join(lines)


def cmd_report(args: argparse.Namespace) -> int:
    if args.usd_per_mb is not None and not args.rate_source:
        raise ValueError("--usd-per-mb needs --rate-source (where the rate came from and on what date)")
    for raw in args.run_dirs:
        run_dir = Path(raw)
        summary = summarize_run(run_dir)
        ratio = (
            args.overhead_ratio
            if args.overhead_ratio is not None
            else summary.get("sim_to_device_ratio", 1.0)
        )
        costs = cost_table(summary["cells"], args.usd_per_mb, ratio)
        summary["cost_projection"] = {
            "usd_per_mb": args.usd_per_mb,
            "rate_source": args.rate_source,
            "overhead_ratio": ratio,
            "rows": costs,
        }
        (run_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        markdown = render_markdown(summary, costs, args.usd_per_mb, args.rate_source, ratio)
        (run_dir / "summary.md").write_text(markdown + "\n")
        print(markdown)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "bench",
        help="wireless benchmark harness (see BENCHMARK.md)",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bsub = p.add_subparsers(dest="bench_command", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--out", default="bench/results", help="directory for run folders (default bench/results)"
        )
        sp.add_argument("--run-id", help="folder name (default: UTC timestamp)")
        sp.add_argument(
            "--device-id", default="bench-01", help="device the traffic is sent as (default bench-01)"
        )
        sp.add_argument(
            "--sim",
            metavar="SIM_CARD_ID",
            help="sim_card_id of the SIM carrying the traffic; enables SIM-side ground truth",
        )
        sp.add_argument(
            "--sensor",
            default="auto",
            help="where payload values come from (default: this machine's real sensor)",
        )
        sp.add_argument("--ingest-url", help="overrides INGEST_URL")
        sp.add_argument(
            "--cellular-gateway",
            action="append",
            metavar="IP",
            help=f"router LAN address (default {netpath.IPHONE_HOTSPOT_GATEWAY})",
        )
        sp.add_argument(
            "--as-real-device",
            action="store_true",
            help="without FLEET_API_URL + FLEET_ADMIN_TOKEN: send as DEVICE_ID instead of refusing. "
            "Benchmark traffic then lands in that device's data",
        )
        sp.add_argument(
            "--allow-non-cellular",
            action="store_true",
            help="run even if the default route is not the cellular router; the run is labelled NOT-CELLULAR",
        )
        sp.add_argument(
            "--note",
            action="append",
            metavar="key=value",
            help="operator observation to store in meta.json, e.g. --note rat=LTE --note rsrp_dbm=-97",
        )

    run = bsub.add_parser("run", help="execute a plan")
    common(run)
    run.add_argument(
        "--plan", help="JSON plan file (default: built-in connection-strategy x batch-size plan)"
    )
    run.add_argument("--requests", type=int, help="cap requests per cell (for a quick pass)")
    run.add_argument("--pace", type=float, help="seconds between request starts (default from plan: 1.0)")
    run.add_argument(
        "--settle",
        type=float,
        default=600.0,
        help="seconds to keep reading the SIM counter after the run (default 600)",
    )
    run.add_argument(
        "--cell-settle",
        type=float,
        default=0.0,
        help="seconds to wait after each cell so the SIM counter can attribute it",
    )
    run.set_defaults(func=cmd_run)

    probe = bsub.add_parser("probe", help="how long does an idle keep-alive connection survive?")
    common(probe)
    probe.add_argument("--gaps", default="15,30,60,120,300,600", help="idle gaps in seconds, comma separated")
    probe.add_argument("--trials", type=int, default=3)
    probe.set_defaults(func=cmd_probe)

    idle = bsub.add_parser("idle", help="control: send nothing and watch the SIM counter")
    common(idle)
    idle.add_argument("--duration", type=float, default=600.0)
    idle.add_argument("--every", type=float, default=30.0)
    idle.set_defaults(func=cmd_idle)

    report = bsub.add_parser("report", help="summarise one or more run folders")
    report.add_argument("run_dirs", nargs="+")
    report.add_argument(
        "--usd-per-mb", type=float, help="your data rate; without it no dollar figures are produced"
    )
    report.add_argument(
        "--rate-source", help="where --usd-per-mb came from, e.g. 'Telnyx portal, zone 1, 2026-12-08'"
    )
    report.add_argument(
        "--overhead-ratio",
        type=float,
        help="SIM-billed bytes per device-side byte (default: measured in the run, else 1.0)",
    )
    report.set_defaults(func=cmd_report)
