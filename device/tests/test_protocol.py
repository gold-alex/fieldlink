"""The Python implementation is held to the same vectors as the TypeScript one."""

import json

import pytest
from conftest import VECTORS

from fieldlink import protocol

ENVELOPES = json.loads((VECTORS / "envelopes.json").read_text())["vectors"]
AUTH = json.loads((VECTORS / "auth.json").read_text())


@pytest.mark.parametrize("vec", ENVELOPES, ids=[v["name"] for v in ENVELOPES])
def test_envelope_vectors(vec):
    parsed = protocol.parse_envelope(json.dumps(vec["body"]))
    if vec["category"] == "valid":
        assert parsed["ok"] is True
        assert parsed["rejected"] == []
    elif vec["category"] == "invalid_envelope":
        assert parsed["ok"] is False
    else:
        assert parsed["ok"] is True
        assert len(parsed["envelope"]["readings"]) == vec["accepted"]
        assert len(parsed["rejected"]) == vec["rejected"]


def test_auth_vectors_match_the_backend_implementation():
    for case in AUTH["cases"]:
        secret = protocol.derive_device_secret(AUTH["master_key"], AUTH["device_id"], case["key_gen"])
        assert secret == case["device_secret"]
        assert (
            protocol.auth_header(secret, AUTH["device_id"], AUTH["kid"], AUTH["body"])
            == case["authorization"]
        )


def test_signing_str_and_bytes_agree():
    secret = "ab" * 32
    body = '{"v":1,"note":"café"}'
    assert protocol.sign(secret, "d1", "k1", body) == protocol.sign(secret, "d1", "k1", body.encode())


def test_encode_envelope_is_compact_and_valid():
    reading = {"seq": 3, "ts": 1765152000000, "temp_c": 21.5, "on_mains": True}
    body = protocol.encode_envelope("d1", [reading], epoch=7, sent_ts=1765152000100, acks=["abc123"])
    assert " " not in body
    parsed = protocol.parse_envelope(body)
    assert parsed["ok"] and parsed["envelope"]["epoch"] == 7 and parsed["envelope"]["acks"] == ["abc123"]
    # Optional envelope fields are omitted, not sent as null or 0.
    minimal = json.loads(protocol.encode_envelope("d1", [reading]))
    assert set(minimal) == {"v", "device_id", "readings"}


def test_encode_envelope_refuses_nan():
    with pytest.raises(ValueError):
        protocol.encode_envelope("d1", [{"seq": 0, "ts": 1, "temp_c": float("nan"), "on_mains": True}])


def test_round_reading_trims_float_noise():
    out = protocol.round_reading(
        {"temp_c": 21.340000000000003, "battery_pct": 93.44444, "current_ma": -790.6, "on_mains": True}
    )
    assert out == {"temp_c": 21.34, "battery_pct": 93.4, "current_ma": -791, "on_mains": True}


def test_round_reading_rounds_humidity_and_pressure():
    out = protocol.round_reading(
        {"temp_c": 20.0, "humidity_pct": 45.5555, "pressure_hpa": 1013.4999, "on_mains": True}
    )
    assert out == {"temp_c": 20.0, "humidity_pct": 45.6, "pressure_hpa": 1013.5, "on_mains": True}


@pytest.mark.parametrize(
    "reading, fragment",
    [
        ({"seq": True, "ts": 1, "temp_c": 20, "on_mains": True}, "seq"),
        ({"seq": 1, "ts": 1.5, "temp_c": 20, "on_mains": True}, "ts"),
        ({"seq": 1, "ts": 1, "temp_c": True, "on_mains": True}, "temp_c"),
        ({"seq": 1, "ts": 1, "temp_c": 20, "on_mains": 1}, "on_mains"),
        ({"seq": 1, "ts": 1, "temp_c": 20, "on_mains": "true"}, "on_mains"),
        ({"seq": 1, "ts": 1, "temp_c": 20, "on_mains": None}, "on_mains"),
        ({"seq": 1, "ts": 1, "temp_c": 20, "on_mains": True, "battery_pct": 101}, "battery_pct"),
        ({"seq": 1, "ts": 1, "temp_c": 20, "humidity_pct": 100.1}, "humidity_pct"),
        ({"seq": 1, "ts": 1, "temp_c": 20, "pressure_hpa": 299.9}, "pressure_hpa"),
        ("not a dict", "object"),
    ],
)
def test_reading_error_names_the_field(reading, fragment):
    assert fragment in protocol.reading_error(reading)


def test_whole_number_floats_are_integers_like_in_json():
    # JSON has one number type: 5.0 and 5 are the same value to the backend.
    assert protocol.reading_error({"seq": 5.0, "ts": 1.0, "temp_c": 20, "on_mains": True}) is None


def test_reading_without_on_mains_is_valid():
    assert (
        protocol.reading_error(
            {"seq": 0, "ts": 1, "temp_c": 20.5, "humidity_pct": 45.5, "pressure_hpa": 1013}
        )
        is None
    )
