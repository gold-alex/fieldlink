"""Command line entry point: ``python -m fieldlink <command>``.

    doctor      check sensor, network path, backend reachability and credentials
    read        print one sensor reading and exit
    run         run the device agent
    sim         run simulator scenarios against a backend (no hardware needed)
    bench       run the wireless benchmark harness
    provision   register a device and print its secret        (admin token)
    rotate      rotate one device's key                       (admin token)
    diagnose    silent device, broken ingest, or SIM problem? (admin token)
    command     queue a downlink command for a device         (admin token)
    config      show or change thresholds and flags in KV     (admin token)
    sim-action  enable / disable / standby the device's SIM   (admin token)
    state       one device's state as the backend holds it    (admin token)
    sim-sessions  the SIM's recent data sessions, from Telnyx   (admin token)

Configuration comes from the environment, optionally loaded from a ``.env``
file in the current directory or the repository root. Flags override it.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from pathlib import Path

from . import __version__, netpath, protocol
from .admin import ApiError, FleetApi, format_diagnosis, format_sessions, format_state
from .transport import TransportError


def load_dotenv() -> str | None:
    """Load KEY=VALUE lines from the nearest .env without overriding real environment variables."""
    here = Path.cwd()
    # The current directory, its parents, then the checkout this file lives in.
    repo = Path(__file__).resolve().parents[2]
    for folder in dict.fromkeys((here, *here.parents[:2], repo)):
        path = folder / ".env"
        if path.is_file():
            for line in path.read_text().splitlines():
                parsed = parse_env_line(line)
                if parsed:
                    os.environ.setdefault(*parsed)
            return str(path)
    return None


def parse_env_line(line: str) -> tuple[str, str] | None:
    """KEY=VALUE, with optional `export`, quotes, and a trailing ` # comment` on unquoted values."""
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    key, _, value = line.partition("=")
    key, value = key.strip().removeprefix("export ").strip(), value.strip()
    if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
        return key, value[1 : value.find(value[0], 1)]
    # Unquoted: a '#' after whitespace starts a comment, as in a shell.
    for marker in (" #", "\t#"):
        if marker in value:
            value = value.split(marker, 1)[0].rstrip()
    return key, value


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _env_float(name: str, default: float) -> float:
    raw = env(name).strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, not {raw!r}") from None


def default_state_path(device_id: str) -> str:
    return env("FIELDLINK_STATE") or str(Path.home() / ".fieldlink" / f"{device_id or 'device'}.db")


def _api() -> FleetApi:
    return FleetApi(env("FLEET_API_URL"), env("FLEET_ADMIN_TOKEN"))


def _agent_parts(args: argparse.Namespace):
    from . import sensors
    from .agent import Agent, AgentConfig, Logger
    from .store import Store

    cfg = AgentConfig(
        ingest_url=args.ingest_url or env("INGEST_URL"),
        device_id=args.device_id or env("DEVICE_ID"),
        device_secret=env("DEVICE_SECRET"),
        kid=env("DEVICE_KID", "k1"),
        interval_s=args.interval if args.interval is not None else _env_float("REPORT_INTERVAL_S", 10.0),
        interval_explicit=args.interval is not None,
        batch_max=args.batch,
        mode=args.mode,
        require_cellular=args.require_cellular,
        cellular_gateways=tuple(args.cellular_gateway or [netpath.IPHONE_HOTSPOT_GATEWAY]),
    )
    if not cfg.ingest_url:
        raise ValueError("INGEST_URL is not set")
    if args.sensor == "synthetic" and not args.allow_synthetic:
        raise ValueError(
            "the synthetic sensor makes values up; pass --allow-synthetic if that is really what you want "
            "(for exercising the backend without hardware, use `fieldlink sim`)"
        )
    cfg.validate()
    sensor = sensors.load(args.sensor)
    store = Store(args.state or default_state_path(cfg.device_id))
    pretty = args.log == "pretty" or (args.log == "auto" and sys.stdout.isatty())
    return Agent(cfg, sensor, store, log=Logger(pretty=pretty)), store


def cmd_run(args: argparse.Namespace) -> int:
    agent, store = _agent_parts(args)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: agent.stop())
    try:
        agent.run(max_samples=args.count)
    finally:
        store.close()
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    from . import sensors

    sensor = sensors.load(args.sensor)
    try:
        reading = sensor.read()
    except sensors.SensorError as e:
        raise ValueError(f"{sensor.describe()}: {e}") from e
    print(json.dumps({"sensor": sensor.describe(), "reading": reading}, indent=2))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Each check prints one line; exit status is non-zero if any required check failed."""
    from . import sensors
    from .sensors import SensorError
    from .transport import Uplink

    failed = False

    def report(ok: bool | None, name: str, detail: str) -> None:
        nonlocal failed
        failed = failed or ok is False
        print(f"[{ {True: ' ok ', False: 'FAIL', None: 'note'}[ok] }] {name:12s} {detail}")

    try:
        sensor = sensors.load(args.sensor)
        report(True, "sensor", f"{sensor.describe()} -> {json.dumps(sensor.read())}")
    except SensorError as e:
        report(False, "sensor", str(e))

    route = netpath.default_route()
    gateways = tuple(args.cellular_gateway or [netpath.IPHONE_HOTSPOT_GATEWAY])
    if route.is_cellular(gateways):
        report(True, "route", f"{route} (matches the cellular router)")
    else:
        report(
            False if args.require_cellular else None,
            "route",
            f"{route}; expected gateway {', '.join(gateways)}. "
            "Join the phone's hotspot and turn other networks off before a real run.",
        )

    device_id, secret, url = env("DEVICE_ID"), env("DEVICE_SECRET"), args.ingest_url or env("INGEST_URL")
    report(bool(protocol.DEVICE_ID_RE.match(device_id)), "device id", device_id or "DEVICE_ID is not set")
    report(
        bool(protocol.SECRET_RE.match(secret)),
        "secret",
        "DEVICE_SECRET has the right format (64 hex). Whether it is the right secret shows on the "
        "first send: a wrong one gets 401"
        if protocol.SECRET_RE.match(secret)
        else "DEVICE_SECRET missing or not 64 hex chars",
    )
    if not url:
        report(False, "backend", "INGEST_URL is not set")
    elif args.require_cellular and not route.is_cellular(gateways):
        report(False, "backend", "not contacted: --require-cellular is set and the route check failed")
    else:
        guard = (
            {"ipv4_only": True, "on_connect": lambda sock: netpath.verify_socket(sock, gateways)}
            if args.require_cellular
            else {}
        )
        uplink = Uplink(url, "fresh", timeout=15, **guard)
        try:
            res = uplink.request("GET", "/health")
            report(
                res.status == 200,
                "backend",
                f"GET {url}/health -> {res.status} in {res.t_total_ms:.0f} ms "
                f"({res.tls_version or 'no TLS'}, {res.wire_up} B up / {res.wire_down} B down on the wire)",
            )
        except TransportError as e:
            report(False, "backend", f"{url}: {e}")
        finally:
            uplink.close()
    return 1 if failed else 0


def cmd_provision(args: argparse.Namespace) -> int:
    res = _api().provision(args.device_id, args.sim, args.label)
    device = res["device"]
    print(
        f"# device {device['device_id']} registered (kid {device['kid']}, key generation {device['key_gen']})",
        file=sys.stderr,
    )
    print(
        f"# SIM: {device.get('sim_card_id') or 'none mapped; pass --sim <sim_card_id> to enable SIM diagnosis'}",
        file=sys.stderr,
    )
    print("# add these to .env on the device:", file=sys.stderr)
    print(f"DEVICE_ID={device['device_id']}")
    print(f"DEVICE_KID={device['kid']}")
    print(f"DEVICE_SECRET={res['secret']}")
    return 0


def cmd_rotate(args: argparse.Namespace) -> int:
    res = _api().rotate(args.device_id)
    print(f"# key generation is now {res['device']['key_gen']}. {res.get('note', '')}", file=sys.stderr)
    print(f"DEVICE_SECRET={res['secret']}")
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    d = _api().diagnose(args.device_id)
    print(json.dumps(d, indent=2) if args.json else format_diagnosis(d))
    return 0 if d.get("verdict") == "healthy" else 2


def cmd_command(args: argparse.Namespace) -> int:
    print(json.dumps(_api().command(args.device_id, args.name, _pairs(args.args)), indent=2))
    return 0


def _pairs(pairs: list[str]) -> dict[str, object]:
    """key=value arguments, with values read as JSON where they parse (60 -> 60, true -> True)."""
    parsed: dict[str, object] = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep:
            raise ValueError(f"expected key=value, got {pair!r}")
        try:
            parsed[key] = json.loads(raw)
        except ValueError:
            parsed[key] = raw
    return parsed


def cmd_config(args: argparse.Namespace) -> int:
    """Show the fleet config, or change fields: `config temp_high_c=8 temp_clear_c=6`."""
    api = _api()
    changes = _pairs(args.changes)
    flags = {k.removeprefix("flags."): changes.pop(k) for k in [k for k in changes if k.startswith("flags.")]}
    if flags:
        changes["flags"] = flags
    result = api.put_config(changes) if changes else api.get_config()
    print(json.dumps(result["config"], indent=2))
    if changes:
        print("# stored in KV; ingest picks it up within 15 s, no deploy", file=sys.stderr)
    return 0


def cmd_state(args: argparse.Namespace) -> int:
    """The device's actor state as the backend holds it right now."""
    res = _api().device(args.device_id)
    print(json.dumps(res, indent=2) if args.json else format_state(res))
    return 0


def cmd_sim_sessions(args: argparse.Namespace) -> int:
    res = _api().sim_sessions(args.device_id, args.limit)
    print(json.dumps(res, indent=2) if args.json else format_sessions(res))
    return 0


def cmd_sim_action(args: argparse.Namespace) -> int:
    print(json.dumps(_api().sim_action(args.device_id, args.action), indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fieldlink", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--version", action="version", version=f"fieldlink {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def sensor_arg(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--sensor",
            default=env("FIELDLINK_SENSOR", "auto"),
            help="auto | macos_battery | linux_sysfs | synthetic",
        )

    def path_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--require-cellular",
            action="store_true",
            help="refuse to send unless the default route is the cellular router",
        )
        sp.add_argument(
            "--cellular-gateway",
            action="append",
            metavar="IP",
            help=f"router LAN address (default {netpath.IPHONE_HOTSPOT_GATEWAY}, an iPhone hotspot)",
        )
        sp.add_argument("--ingest-url", help="overrides INGEST_URL")

    run = sub.add_parser("run", help="run the device agent")
    sensor_arg(run)
    path_args(run)
    run.add_argument("--device-id", help="overrides DEVICE_ID")
    run.add_argument(
        "--interval",
        type=float,
        default=None,
        help="seconds between samples (default REPORT_INTERVAL_S, else 10). Given here, it also "
        "replaces an interval stored by an earlier `set_interval` command",
    )
    run.add_argument(
        "--batch", type=int, default=50, help="most readings per request when draining a backlog (default 50)"
    )
    run.add_argument(
        "--mode",
        default="keepalive",
        choices=["fresh", "resume", "keepalive"],
        help="connection strategy (see BENCHMARK.md)",
    )
    run.add_argument("--count", type=int, help="stop after this many samples")
    run.add_argument("--state", help="path of the device state database")
    run.add_argument("--log", default="auto", choices=["auto", "json", "pretty"])
    run.add_argument("--allow-synthetic", action="store_true", help=argparse.SUPPRESS)
    run.set_defaults(func=cmd_run)

    read = sub.add_parser("read", help="print one sensor reading")
    sensor_arg(read)
    read.set_defaults(func=cmd_read)

    doctor = sub.add_parser("doctor", help="check sensor, route, credentials and backend")
    sensor_arg(doctor)
    path_args(doctor)
    doctor.set_defaults(func=cmd_doctor)

    from . import bench, sim

    sim.add_parser(sub)
    bench.add_parser(sub)

    prov = sub.add_parser("provision", help="register a device, print its credentials")
    prov.add_argument("device_id")
    prov.add_argument(
        "--sim",
        metavar="SIM_CARD_ID",
        help="Telnyx sim_card_id (UUID) of the SIM this device reports through",
    )
    prov.add_argument("--label")
    prov.set_defaults(func=cmd_provision)

    rot = sub.add_parser("rotate", help="rotate one device's key")
    rot.add_argument("device_id")
    rot.set_defaults(func=cmd_rotate)

    diag = sub.add_parser("diagnose", help="why is this device quiet?")
    diag.add_argument("device_id")
    diag.add_argument("--json", action="store_true")
    diag.set_defaults(func=cmd_diagnose)

    cmd = sub.add_parser(
        "command", help="queue a downlink command, e.g. `command dev1 set_interval seconds=60`"
    )
    cmd.add_argument("device_id")
    cmd.add_argument("name")
    cmd.add_argument("args", nargs="*", metavar="key=value")
    cmd.set_defaults(func=cmd_command)

    conf = sub.add_parser(
        "config", help="show or change fleet config in KV, e.g. `config temp_high_c=8 flags.watchdog=false`"
    )
    conf.add_argument("changes", nargs="*", metavar="key=value")
    conf.set_defaults(func=cmd_config)

    sa = sub.add_parser("sim-action", help="change the state of the device's SIM")
    sa.add_argument("device_id")
    sa.add_argument("action", choices=["enable", "disable", "standby"])
    sa.set_defaults(func=cmd_sim_action)

    st = sub.add_parser(
        "state", help="print the device's actor state (latest reading, window, alerts, seq tracking)"
    )
    st.add_argument("device_id")
    st.add_argument(
        "--json", action="store_true", help="the full snapshot, including window, events and commands"
    )
    st.set_defaults(func=cmd_state)

    ss = sub.add_parser(
        "sim-sessions",
        help="what the mobile network saw: registrations and data sessions with radio technology, network and APN",
    )
    ss.add_argument("device_id")
    ss.add_argument("--limit", type=int, default=20)
    ss.add_argument("--json", action="store_true")
    ss.set_defaults(func=cmd_sim_sessions)
    return p


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except (ValueError, ApiError, TransportError) as e:
        print(f"fieldlink: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
