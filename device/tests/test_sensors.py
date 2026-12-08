import platform
import plistlib

import pytest

from fieldlink import netpath, sensors
from fieldlink.sensors import SensorError, macos_battery
from fieldlink.sensors.linux_sysfs import LinuxSysfs
from fieldlink.sensors.synthetic import Synthetic


def plist(**fields):
    return plistlib.dumps([fields])


def test_macos_battery_parses_a_discharging_pack():
    # Values as read from a MacBook Pro on battery.
    reading = macos_battery.parse(
        plist(
            Temperature=3064,
            Voltage=12297,
            Amperage=-791,
            CurrentCapacity=94,
            MaxCapacity=100,
            ExternalConnected=False,
        )
    )
    assert reading == {
        "temp_c": 30.64,
        "on_mains": False,
        "battery_pct": 94.0,
        "current_ma": -791,
        "voltage_mv": 12297,
    }


def test_macos_battery_handles_unsigned_wraparound_and_mah_capacity():
    reading = macos_battery.parse(
        plist(
            Temperature=2950,
            Amperage=2**64 - 1500,
            CurrentCapacity=4100,
            MaxCapacity=5000,
            ExternalConnected=True,
        )
    )
    assert reading["current_ma"] == -1500
    assert reading["battery_pct"] == 82.0
    assert reading["on_mains"] is True
    assert "voltage_mv" not in reading


@pytest.mark.parametrize("payload", [b"", plistlib.dumps([]), b"not a plist", plist(Voltage=12000)])
def test_macos_battery_errors_are_sensor_errors(payload):
    with pytest.raises(SensorError):
        macos_battery.parse(payload)


@pytest.mark.skipif(platform.system() != "Darwin", reason="needs a Mac")
def test_macos_battery_reads_this_machine_if_it_has_a_battery():
    try:
        reading = macos_battery.MacBattery().read()
    except SensorError:
        pytest.skip("no battery (desktop Mac or CI runner)")
    assert -20 < reading["temp_c"] < 80
    assert isinstance(reading["on_mains"], bool)


def sysfs(tmp_path, temp="48312", supplies=None):
    zone = tmp_path / "class" / "thermal" / "thermal_zone0"
    zone.mkdir(parents=True)
    (zone / "temp").write_text(temp + "\n")
    for name, files in (supplies or {}).items():
        folder = tmp_path / "class" / "power_supply" / name
        folder.mkdir(parents=True)
        for key, value in files.items():
            (folder / key).write_text(str(value) + "\n")
    return LinuxSysfs(root=str(tmp_path))


def test_linux_bare_board_reports_temperature_and_assumes_mains(tmp_path):
    assert sysfs(tmp_path).read() == {"temp_c": 48.31, "on_mains": True}


def test_linux_with_ups_hat_on_battery(tmp_path):
    sensor = sysfs(
        tmp_path,
        supplies={
            "AC": {"type": "Mains", "online": 0},
            "BAT0": {
                "type": "Battery",
                "capacity": 76,
                "current_now": 512000,
                "voltage_now": 3987000,
                "status": "Discharging",
            },
        },
    )
    assert sensor.read() == {
        "temp_c": 48.31,
        "on_mains": False,
        "battery_pct": 76.0,
        "current_ma": 512,
        "voltage_mv": 3987,
    }


def test_linux_any_external_supply_online_counts_as_mains(tmp_path):
    sensor = sysfs(
        tmp_path, supplies={"AC": {"type": "Mains", "online": 0}, "USB": {"type": "USB", "online": 1}}
    )
    assert sensor.read()["on_mains"] is True


def test_linux_battery_only_uses_charge_status(tmp_path):
    sensor = sysfs(tmp_path, supplies={"BAT0": {"type": "Battery", "capacity": 50, "status": "Discharging"}})
    assert sensor.read()["on_mains"] is False


def test_linux_missing_thermal_zone_is_a_sensor_error(tmp_path):
    with pytest.raises(SensorError):
        LinuxSysfs(root=str(tmp_path)).read()


def test_synthetic_is_deterministic_and_schema_valid():
    from fieldlink import protocol

    a, b = Synthetic(seed=3), Synthetic(seed=3)
    readings = [a.read() for _ in range(50)]
    assert readings == [b.read() for _ in range(50)]
    assert all(protocol.reading_error({"seq": i, "ts": 1, **r}) is None for i, r in enumerate(readings))
    assert "SYNTHETIC" in a.describe()


def test_load_rejects_unknown_drivers():
    with pytest.raises(SensorError):
        sensors.load("thermocouple9000")


def test_route_parsers():
    mac = "   route to: default\n    gateway: 172.20.10.1\n  interface: en0\n      flags: <UP,GATEWAY>\n"
    assert netpath.parse_macos(mac) == netpath.Route("172.20.10.1", "en0")
    assert netpath.parse_macos("route: writing to routing socket: not in table\n") == netpath.Route(
        None, None
    )
    linux = "default via 172.20.10.1 dev wlan0 proto dhcp src 172.20.10.4 metric 600\ndefault via 192.168.1.1 dev eth0 metric 700\n"
    assert netpath.parse_linux(linux) == netpath.Route("172.20.10.1", "wlan0")
    assert netpath.parse_linux("") == netpath.Route(None, None)


def test_cellular_route_check():
    assert netpath.Route("172.20.10.1", "en0").is_cellular()
    assert not netpath.Route("10.0.0.1", "en0").is_cellular()
    assert not netpath.Route(None, None).is_cellular()
    assert netpath.Route("192.168.8.1", "eth0").is_cellular(("192.168.8.1",))
