"""Operator-side client for the fleet API (provisioning, diagnosis, commands).

These calls are made from the operator's machine with the admin token, not by
the device with its device secret, so they use plain ``urllib`` and are not
part of any byte accounting.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class ApiError(Exception):
    def __init__(self, status: int, body: Any):
        super().__init__(f"fleet API answered {status}: {body}")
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

    def get_config(self) -> dict[str, Any]:
        return self.call("GET", "/v1/config")

    def put_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        return self.call("PUT", "/v1/config", patch)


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
