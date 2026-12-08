"""Operator-side client for the fleet API (provisioning, diagnosis, commands).

These calls are made from the operator's machine with the admin token, not by
the device with its device secret, so they use plain ``urllib`` and are not
part of any byte accounting.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from typing import Any


class ApiError(Exception):
    def __init__(self, status: int, body: Any):
        super().__init__(f"fleet API answered {status}: {body}" if status else str(body))
        self.status = status
        self.body = body


class FleetApi:
    def __init__(self, base_url: str, admin_token: str, timeout: float = 20.0):
        if not base_url:
            raise ValueError("FLEET_API_URL is not set")
        if not admin_token:
            raise ValueError("FLEET_ADMIN_TOKEN is not set")
        self.base_url = base_url.rstrip("/")
        self.token = admin_token
        self.timeout = timeout

    def call(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={
                "authorization": f"Bearer {self.token}",
                "content-type": "application/json",
                "user-agent": "fieldlink-admin/1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = raw.decode(errors="replace")[:300]
            raise ApiError(e.code, parsed) from e
        except (OSError, http.client.HTTPException) as e:
            # No answer at all (DNS, refused, timed out, link dropped). Callers
            # already handle ApiError; a traceback from urllib helps nobody.
            reason = getattr(e, "reason", None) or e
            raise ApiError(0, f"no response from {self.base_url}: {reason}") from e
        try:
            return json.loads(raw)
        except ValueError:
            return raw.decode(errors="replace")

    def provision(
        self, device_id: str, sim_card_id: str | None = None, label: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if sim_card_id:
            body["sim_card_id"] = sim_card_id
        if label:
            body["label"] = label
        return self.call("POST", f"/v1/devices/{device_id}/provision", body)

    def rotate(self, device_id: str) -> dict[str, Any]:
        return self.call("POST", f"/v1/devices/{device_id}/rotate")

    def device(self, device_id: str) -> dict[str, Any]:
        return self.call("GET", f"/v1/devices/{device_id}")

    def delete(self, device_id: str) -> dict[str, Any]:
        return self.call("DELETE", f"/v1/devices/{device_id}")

    def diagnose(self, device_id: str, fresh_canary: bool = True) -> dict[str, Any]:
        return self.call(
            "GET", f"/v1/devices/{device_id}/diagnose" + ("?canary=fresh" if fresh_canary else "")
        )

    def fleet(self) -> dict[str, Any]:
        return self.call("GET", "/v1/fleet")

    def command(self, device_id: str, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.call("POST", f"/v1/devices/{device_id}/commands", {"name": name, "args": args or {}})

    def sim_action(self, device_id: str, action: str) -> dict[str, Any]:
        return self.call("POST", f"/v1/devices/{device_id}/sim/{action}")

    def sim_sessions(self, device_id: str, limit: int = 20) -> dict[str, Any]:
        return self.call("GET", f"/v1/devices/{device_id}/sim/sessions?limit={int(limit)}")

    def get_config(self) -> dict[str, Any]:
        return self.call("GET", "/v1/config")

    def put_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        return self.call("PUT", "/v1/config", patch)


def format_state(res: dict[str, Any]) -> str:
    """The device's actor state, short enough to read on one screen."""
    s = res.get("summary") or {}
    if not res.get("exists"):
        return f"{s.get('device_id')}: registered, but its actor has not received a reading yet"
    latest, window, rate, counters = (s.get(k) or {} for k in ("latest", "window", "rate", "counters"))
    reading = ", ".join(
        f"{k}={latest[k]}"
        for k in (
            "seq",
            "temp_c",
            "on_mains",
            "humidity_pct",
            "pressure_hpa",
            "battery_pct",
            "current_ma",
            "voltage_mv",
        )
        if k in latest
    )
    alerts = ", ".join(s.get("alerts_active") or []) or "none"
    pending = [c for c in res.get("commands") or [] if c.get("acked_ms") is None]
    lines = [
        f"{s.get('device_id')}: {'online' if s.get('online') else 'OFFLINE'}, last seen {s.get('staleness_s')} s ago",
        f"  latest reading   {reading or '-'}",
        f"  sequence         epoch {s.get('epoch')}, max_seq {s.get('max_seq')}, gaps open {s.get('gaps_open')}",
        f"  window           {window.get('count')} readings, temp {window.get('temp_min_c')} to {window.get('temp_max_c')} C,"
        f" ingest lag p50 {window.get('lag_p50_ms')} ms / p95 {window.get('lag_p95_ms')} ms",
        f"  rate             {rate.get('readings_last_min')} readings in the last complete minute",
        f"  alerts active    {alerts}",
        "  counters         "
        + ", ".join(
            f"{k} {counters.get(k)}"
            for k in ("accepted", "late", "duplicate", "stale_epoch", "rejected", "lost")
            if k in counters
        ),
        f"  commands pending {len(pending)}",
        f"  recent events    {len(res.get('events') or [])} (full detail: --json)",
    ]
    refused = s.get("last_rejected")
    if isinstance(refused, dict):
        # Only shown when it has happened: the reason a reading or request was turned away.
        lines.insert(-2, f"  last refusal     {refused.get('reason')}")
    return "\n".join(lines)


def format_sessions(res: dict[str, Any]) -> str:
    """The SIM's connectivity log as a table: what the mobile network saw, newest first."""
    rows = res.get("sessions") or []
    if not rows:
        return f"{res.get('sim_card_id')}: the network has no connectivity log entries for this SIM yet"
    cols = [
        ("at", "seen by network"),
        ("type", "type"),
        ("state", "state"),
        ("rat", "radio"),
        ("plmn", "network"),
        ("apn", "apn"),
        ("ipv4", "ip"),
    ]
    table = [[label for _, label in cols]] + [[str(r.get(key) or "-") for key, _ in cols] for r in rows]
    widths = [max(len(line[i]) for line in table) for i in range(len(cols))]
    lines = [f"SIM {res.get('sim_card_id')} (device {res.get('device_id')})"]
    lines += [
        "  " + "  ".join(cell.ljust(w) for cell, w in zip(line, widths, strict=True)).rstrip()
        for line in table
    ]
    return "\n".join(lines)


def format_diagnosis(d: dict[str, Any]) -> str:
    """Render a diagnosis for a terminal: verdict first, then the evidence behind it."""
    lines = [
        f"{d.get('device_id', '?')}: {str(d.get('verdict', '?')).upper()}  "
        f"(layer: {d.get('layer')}, confidence: {d.get('confidence')})",
        f"  {d.get('summary', '')}",
        "",
    ]
    for e in d.get("evidence", []):
        mark = {True: "ok ", False: "BAD", None: " ? "}.get(e.get("ok"), " ? ")
        lines.append(f"  [{mark}] {e.get('check', ''):24s} {e.get('detail', '')}")
    for w in d.get("warnings", []):
        lines.append(f"  warning: {w}")
    steps = d.get("next_steps", [])
    if steps:
        lines.append("")
        lines.append("  next:")
        lines.extend(f"    - {s}" for s in steps)
    return "\n".join(lines)
