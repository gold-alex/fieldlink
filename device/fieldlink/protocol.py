"""Telemetry wire protocol v1: envelope building, validation and request signing.

The JSON Schema in ``schema/telemetry.v1.schema.json`` is the source of truth.
This module is the device-side mirror of ``edge/shared/src/protocol.ts`` and
``edge/shared/src/auth.ts``; ``tests/test_protocol.py`` holds both to the same
vectors in ``schema/vectors/`` so the two implementations cannot drift apart
silently.

Signing, in one place:

    device_secret = HMAC_SHA256(master_key, "tlm1:device:" + device_id + ":" + key_gen)   (done by the backend)
    signature     = HMAC_SHA256(bytes.fromhex(device_secret), "TLM1\\n" + device_id + "\\n" + kid + "\\n" + body)
    Authorization: TLM1 <device_id>:<kid>:<base64url(signature), no padding>

The signature covers the exact bytes sent as the body, so the body is
serialised once and that same string is both signed and transmitted.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
from typing import Any

SCHEMA_VERSION = 1
MAX_BODY_BYTES = 64 * 1024
MAX_READINGS_PER_ENVELOPE = 100
MAX_ACKS = 32
MAX_EPOCH = 4294967295
MAX_SAFE_INTEGER = 2**53 - 1
AUTH_SCHEME = "TLM1"

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
COMMAND_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}\Z")
KID_RE = re.compile(r"^[a-z0-9]{1,8}\Z")
SECRET_RE = re.compile(r"^[0-9a-f]{64}\Z")

ENVELOPE_KEYS = frozenset({"v", "device_id", "epoch", "sent_ts", "acks", "readings"})
READING_KEYS = frozenset(
    {
        "seq",
        "ts",
        "temp_c",
        "on_mains",
        "humidity_pct",
        "pressure_hpa",
        "battery_pct",
        "current_ma",
        "voltage_mv",
    }
)

# name -> (min, max, required)
NUMERIC_RANGES: dict[str, tuple[float, float, bool]] = {
    "temp_c": (-90, 200, True),
    "humidity_pct": (0, 100, False),
    "pressure_hpa": (300, 1100, False),
    "battery_pct": (0, 100, False),
    "current_ma": (-100000, 100000, False),
    "voltage_mv": (0, 1000000, False),
}


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------


def derive_device_secret(master_key: str, device_id: str, key_gen: int) -> str:
    """What the backend does at provisioning time. Devices never hold a master key;
    this exists for tests and for the cross-language vectors."""
    return hmac.new(
        master_key.encode(), f"tlm1:device:{device_id}:{key_gen}".encode(), hashlib.sha256
    ).hexdigest()


def sign(device_secret_hex: str, device_id: str, kid: str, body: str | bytes) -> bytes:
    """Sign the body exactly as it will be transmitted (UTF-8 bytes)."""
    raw = body.encode() if isinstance(body, str) else body
    message = f"{AUTH_SCHEME}\n{device_id}\n{kid}\n".encode() + raw
    return hmac.new(bytes.fromhex(device_secret_hex), message, hashlib.sha256).digest()


def auth_header(device_secret_hex: str, device_id: str, kid: str, body: str | bytes) -> str:
    sig = base64.urlsafe_b64encode(sign(device_secret_hex, device_id, kid, body)).rstrip(b"=").decode()
    return f"{AUTH_SCHEME} {device_id}:{kid}:{sig}"


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def encode_envelope(
    device_id: str,
    readings: list[dict[str, Any]],
    *,
    epoch: int = 0,
    sent_ts: int | None = None,
    acks: list[str] | None = None,
) -> str:
    """Serialise an envelope compactly. Bytes cost money on a SIM: no whitespace."""
    env: dict[str, Any] = {"v": SCHEMA_VERSION, "device_id": device_id}
    if epoch:
        env["epoch"] = epoch
    if sent_ts is not None:
        env["sent_ts"] = sent_ts
    if acks:
        env["acks"] = acks
    env["readings"] = readings
    return json.dumps(env, separators=(",", ":"), allow_nan=False)


def round_reading(reading: dict[str, Any]) -> dict[str, Any]:
    """Drop precision the sensor does not have. 21.340000000000003 is 13 wasted bytes."""
    out = dict(reading)
    if isinstance(out.get("temp_c"), float):
        out["temp_c"] = round(out["temp_c"], 2)
    for key in ("humidity_pct", "pressure_hpa", "battery_pct", "current_ma", "voltage_mv"):
        value = out.get(key)
        if isinstance(value, float):
            if key in ("current_ma", "voltage_mv"):
                out[key] = round(value)
            else:
                out[key] = round(value, 1)
    return out


# ---------------------------------------------------------------------------
# Validation (same rules as the server; used before queueing and in tests)
# ---------------------------------------------------------------------------


def _is_uint(x: Any, maximum: int = MAX_SAFE_INTEGER) -> bool:
    if isinstance(x, bool):
        return False
    if isinstance(x, float):
        return x.is_integer() and 0 <= x <= maximum
    return isinstance(x, int) and 0 <= x <= maximum


def reading_error(r: Any) -> str | None:
    """Why this reading would be rejected, or None if it is valid."""
    if not isinstance(r, dict):
        return "reading must be an object"
    for key in r:
        if key not in READING_KEYS:
            return f"unknown field '{key}'"
    if not _is_uint(r.get("seq")):
        return "seq must be a non-negative integer"
    if not _is_uint(r.get("ts")):
        return "ts must be a non-negative integer (unix ms)"
    if "on_mains" in r and not isinstance(r["on_mains"], bool):
        return "on_mains must be a boolean"
    for name, (lo, hi, required) in NUMERIC_RANGES.items():
        if name not in r:
            if required:
                return f"{name} is required"
            continue
        v = r[name]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return f"{name} must be a number"
        if v < lo or v > hi:
            return f"{name} out of range [{lo}, {hi}]"
    return None


def parse_envelope(body: str) -> dict[str, Any]:
    """Validate a body the way the ingest function does.

    Returns ``{"ok": True, "envelope": {...}, "rejected": [...]}`` or
    ``{"ok": False, "error": "malformed_json" | "schema", "details": [...]}``.
    """
    try:
        raw = json.loads(body)
    except (ValueError, RecursionError):
        return {"ok": False, "error": "malformed_json", "details": ["body is not valid JSON"]}
    if not isinstance(raw, dict):
        return {"ok": False, "error": "schema", "details": ["body must be a JSON object"]}

    obj = raw
    if "readings" not in obj:
        # Flat single-reading form.
        obj = {k: v for k, v in raw.items() if k in ENVELOPE_KEYS}
        flat = {k: v for k, v in raw.items() if k not in ENVELOPE_KEYS}
        # No reading fields at all is an empty envelope, not one invalid reading.
        obj["readings"] = [flat] if flat else []

    details: list[str] = []
    for key in obj:
        if key not in ENVELOPE_KEYS:
            details.append(f"unknown field '{key}'")
    v = obj.get("v")
    if isinstance(v, bool) or v != SCHEMA_VERSION:
        details.append(f"v must be {SCHEMA_VERSION}")
    device_id = obj.get("device_id")
    if not isinstance(device_id, str) or not DEVICE_ID_RE.match(device_id):
        details.append("device_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    if "epoch" in obj and not _is_uint(obj["epoch"], MAX_EPOCH):
        details.append(f"epoch must be an integer in [0, {MAX_EPOCH}]")
    if "sent_ts" in obj and not _is_uint(obj["sent_ts"]):
        details.append("sent_ts must be a non-negative integer (unix ms)")
    if "acks" in obj:
        acks = obj["acks"]
        if (
            not isinstance(acks, list)
            or len(acks) > MAX_ACKS
            or not all(isinstance(a, str) and COMMAND_ID_RE.match(a) for a in acks)
        ):
            details.append(f"acks must be an array of at most {MAX_ACKS} command ids")
    readings = obj.get("readings")
    if not isinstance(readings, list):
        details.append("readings must be an array")
    elif not 1 <= len(readings) <= MAX_READINGS_PER_ENVELOPE:
        details.append(f"readings must contain 1..{MAX_READINGS_PER_ENVELOPE} items")
    if details:
        return {"ok": False, "error": "schema", "details": details[:10]}

    good: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for index, r in enumerate(readings):  # type: ignore[arg-type]
        reason = reading_error(r)
        if reason is None:
            good.append(r)
        else:
            seq = r.get("seq") if isinstance(r, dict) and _is_uint(r.get("seq")) else None
            rejected.append({"index": index, "seq": seq, "reason": reason})

    envelope: dict[str, Any] = {
        "v": 1,
        "device_id": device_id,
        "epoch": obj.get("epoch", 0),
        "readings": good,
    }
    if "sent_ts" in obj:
        envelope["sent_ts"] = obj["sent_ts"]
    if "acks" in obj:
        envelope["acks"] = obj["acks"]
    return {"ok": True, "envelope": envelope, "rejected": rejected}
