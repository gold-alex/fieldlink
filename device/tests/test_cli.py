"""Command-line plumbing: .env parsing, argument defaults, and errors that must not be tracebacks."""

import argparse
import urllib.error

import pytest

from fieldlink import __main__ as cli
from fieldlink import bench
from fieldlink.admin import ApiError, FleetApi


@pytest.mark.parametrize(
    "line, expected",
    [
        ("INGEST_URL=https://host", ("INGEST_URL", "https://host")),
        ("INGEST_URL=https://host  # the ingest function", ("INGEST_URL", "https://host")),
        ("export DEVICE_ID=d1", ("DEVICE_ID", "d1")),
        ('LABEL="kitchen # 2"  # quoted, so the hash inside is kept', ("LABEL", "kitchen # 2")),
        ("TOKEN='a b'", ("TOKEN", "a b")),
        ("URL=https://host/#fragment", ("URL", "https://host/#fragment")),
        ("REPORT_INTERVAL_S=", ("REPORT_INTERVAL_S", "")),
        ("# a comment", None),
        ("", None),
        ("no equals sign", None),
    ],
)
def test_env_lines(line, expected):
    assert cli.parse_env_line(line) == expected


def test_a_blank_interval_in_the_environment_does_not_break_every_command(monkeypatch):
    monkeypatch.setenv("REPORT_INTERVAL_S", "")
    args = cli.build_parser().parse_args(["run"])
    assert args.interval is None
    assert cli._env_float("REPORT_INTERVAL_S", 10.0) == 10.0
    monkeypatch.setenv("REPORT_INTERVAL_S", "soon")
    with pytest.raises(ValueError, match="REPORT_INTERVAL_S must be a number"):
        cli._env_float("REPORT_INTERVAL_S", 10.0)


def test_only_the_flag_marks_the_interval_as_explicit(monkeypatch):
    monkeypatch.setenv("REPORT_INTERVAL_S", "30")
    assert cli.build_parser().parse_args(["run"]).interval is None
    assert cli.build_parser().parse_args(["run", "--interval", "5"]).interval == 5.0


def test_a_fleet_api_that_cannot_be_reached_is_an_api_error_not_a_traceback(monkeypatch):
    def unreachable(*args, **kwargs):
        raise urllib.error.URLError("nodename nor servname provided")

    monkeypatch.setattr("urllib.request.urlopen", unreachable)
    with pytest.raises(ApiError, match=r"no response from https://api\.test: nodename") as e:
        FleetApi("https://api.test", "token").call("GET", "/v1/fleet")
    assert e.value.status == 0

    def timed_out(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr("urllib.request.urlopen", timed_out)
    with pytest.raises(ApiError, match="timed out"):
        FleetApi("https://api.test", "token").call("GET", "/v1/fleet")


def bench_args(tmp_path, **over):
    base = {
        "ingest_url": "http://127.0.0.1:9",
        "cellular_gateway": None,
        "allow_non_cellular": True,
        "run_id": "r1",
        "out": str(tmp_path),
        "device_id": "bench-01",
        "sim": None,
        "note": None,
        "as_real_device": False,
    }
    return argparse.Namespace(**{**base, **over})


def test_the_benchmark_does_not_borrow_the_real_devices_identity_unasked(tmp_path, monkeypatch):
    for name in ("FLEET_API_URL", "FLEET_ADMIN_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEVICE_ID", "mbp-field-01")
    monkeypatch.setenv("DEVICE_SECRET", "ab" * 32)
    with pytest.raises(ValueError, match="--as-real-device"):
        bench.Session(bench_args(tmp_path), "run")

    session = bench.Session(bench_args(tmp_path, run_id="r2", as_real_device=True), "run")
    assert (session.device_id, session.kid) == ("mbp-field-01", "k1")


def test_a_cellular_benchmark_run_pins_every_connection_to_the_router(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_API_URL", "")
    monkeypatch.setenv("DEVICE_ID", "d1")
    monkeypatch.setenv("DEVICE_SECRET", "ab" * 32)
    args = bench_args(tmp_path, as_real_device=True)
    off = bench.Session(args, "run")
    assert off.uplink("fresh").on_connect is None  # a harness exercise: labelled NOT-CELLULAR, unguarded

    monkeypatch.setattr(bench.netpath, "default_route", lambda: bench.netpath.Route("172.20.10.1", "en7"))
    on = bench.Session(
        bench_args(tmp_path, run_id="r2", as_real_device=True, allow_non_cellular=False), "run"
    )
    guarded = on.uplink("keepalive")
    assert guarded.ipv4_only is True and guarded.on_connect is not None
