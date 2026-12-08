"""The operator-facing formatters: what the demo and the field notes are read from."""

from fieldlink.admin import format_sessions, format_state
from fieldlink.bench import _network_summary


def test_sessions_table_lists_what_the_network_saw():
    out = format_sessions(
        {
            "device_id": "d1",
            "sim_card_id": "sim-1",
            "sessions": [
                {"at": "2026-01-01T00:00:05Z", "type": "data", "state": "start", "rat": "LTE", "plmn": "310-260",
                 "apn": "data00.telnyx", "ipv4": "100.64.0.7"},
                {"at": "2026-01-01T00:00:00Z", "type": "registration", "rat": "LTE", "plmn": "310-260"},
            ],
        }
    )  # fmt: skip
    lines = out.splitlines()
    assert lines[0] == "SIM sim-1 (device d1)"
    assert lines[1].split() == ["seen", "by", "network", "type", "state", "radio", "network", "apn", "ip"]
    assert lines[2].split() == [
        "2026-01-01T00:00:05Z",
        "data",
        "start",
        "LTE",
        "310-260",
        "data00.telnyx",
        "100.64.0.7",
    ]
    # missing fields are shown as "-", not dropped
    assert lines[3].split() == ["2026-01-01T00:00:00Z", "registration", "-", "LTE", "310-260", "-", "-"]


def test_sessions_says_so_when_the_log_is_empty():
    assert "no connectivity log entries" in format_sessions({"sim_card_id": "sim-1", "sessions": []})


def test_state_summary_fits_one_screen_and_names_active_alerts():
    out = format_state(
        {
            "exists": True,
            "summary": {
                "device_id": "d1", "online": True, "staleness_s": 0.2, "epoch": 7, "max_seq": 5, "gaps_open": 1,
                "latest": {"seq": 5, "temp_c": 30.5, "on_mains": False},
                "window": {"count": 6, "temp_min_c": 30.1, "temp_max_c": 30.5, "lag_p50_ms": 2, "lag_p95_ms": 5},
                "rate": {"readings_last_min": 3},
                "alerts_active": ["over_temp", "power_lost"],
                "counters": {"accepted": 6, "late": 1, "duplicate": 2, "rejected": 0, "lost": 0},
            },
            "commands": [{"id": "c1", "acked_ms": None}, {"id": "c2", "acked_ms": 5}],
            "events": [{}, {}],
        }
    )  # fmt: skip
    assert out.splitlines()[0] == "d1: online, last seen 0.2 s ago"
    assert "seq=5, temp_c=30.5, on_mains=False" in out
    assert "epoch 7, max_seq 5, gaps open 1" in out
    assert "alerts active    over_temp, power_lost" in out
    assert "commands pending 1" in out
    assert len(out.splitlines()) <= 10


def test_state_for_a_device_that_never_reported():
    assert "has not received a reading yet" in format_state({"exists": False, "summary": {"device_id": "d1"}})


def test_state_latest_reading_names_bme280_fields_only_when_present():
    summary = {"device_id": "d1", "online": True}
    bme280 = {"seq": 3, "temp_c": 22.61, "humidity_pct": 33.1, "pressure_hpa": 836.9}
    out = format_state({"exists": True, "summary": {**summary, "latest": bme280}})
    assert "humidity_pct=33.1" in out
    assert "pressure_hpa=836.9" in out
    without = {"seq": 4, "temp_c": 22.61}
    out = format_state({"exists": True, "summary": {**summary, "latest": without}})
    assert "humidity_pct" not in out
    assert "pressure_hpa" not in out


def test_network_summary_merges_start_and_end_and_survives_errors():
    row = {"rat": "LTE", "plmn": "310-260", "apn": "data00.telnyx"}
    meta = {"network_seen_start": [row, row], "network_seen_end": [{**row, "rat": "NR"}]}
    assert (
        _network_summary(meta) == "LTE, PLMN 310-260, APN data00.telnyx; NR, PLMN 310-260, APN data00.telnyx"
    )
    assert _network_summary({"network_seen_start": {"error": "502"}}) is None
    assert _network_summary({}) is None


def test_state_shows_the_last_refusal_only_when_there_was_one():
    summary = {
        "device_id": "d1",
        "online": True,
        "counters": {"accepted": 0, "stale_epoch": 4, "rejected": 1},
    }
    quiet = format_state({"exists": True, "summary": summary})
    assert "last refusal" not in quiet and "stale_epoch 4" in quiet
    refused = {**summary, "last_rejected": {"at_ms": 1, "reason": "schema: v must be 1"}}
    assert "  last refusal     schema: v must be 1" in format_state({"exists": True, "summary": refused})
