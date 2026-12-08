"""The cellular guard: parsing the default route, and checking a live connection against it."""

import socket

import pytest

from fieldlink import netpath
from fieldlink.netpath import PathError, Route, verify_socket


def test_macos_and_linux_route_output_is_parsed():
    mac = "   route to: default\\ndestination: default\\n    gateway: 172.20.10.1\\n  interface: en7\\n".replace(
        "\\n", "\n"
    )
    assert netpath.parse_macos(mac) == Route("172.20.10.1", "en7")
    linux = "default via 172.20.10.1 dev wlan0 proto dhcp src 172.20.10.4 metric 600\n"
    assert netpath.parse_linux(linux) == Route("172.20.10.1", "wlan0")
    assert netpath.parse_linux("") == Route(None, None)
    assert Route("172.20.10.1", "en7").is_cellular()
    assert not Route("192.168.1.1", "en0").is_cellular()


@pytest.fixture
def connected():
    """A real TCP connection on loopback: its source address is 127.0.0.1."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client = socket.create_connection(listener.getsockname())
    yield client
    client.close()
    listener.close()


def test_a_connection_from_the_address_that_reaches_the_gateway_passes(connected):
    # Loopback stands in for the hotspot: the "router" is 127.0.0.1 and is reached from 127.0.0.1.
    verify_socket(connected, ("127.0.0.1",), lambda: Route("127.0.0.1", "lo0"))


def test_a_connection_is_refused_when_the_default_route_is_not_the_cellular_router(connected):
    with pytest.raises(PathError, match="default route"):
        verify_socket(connected, ("172.20.10.1",), lambda: Route("192.168.1.1", "en0"))
    with pytest.raises(PathError, match="default route"):
        verify_socket(connected, ("172.20.10.1",), lambda: Route(None, None))


def test_a_connection_leaving_from_another_address_is_refused(connected, monkeypatch):
    # The default route says "phone", but this connection was captured by something
    # else (a VPN, a more specific route): its source is not the hotspot-side address.
    monkeypatch.setattr(netpath, "source_address_towards", lambda gateway: "172.20.10.4")
    with pytest.raises(PathError, match=r"leaves from 127\.0\.0\.1"):
        verify_socket(connected, ("172.20.10.1",), lambda: Route("172.20.10.1", "en7"))


def test_an_ipv6_connection_is_refused_outright():
    try:
        listener = socket.socket(socket.AF_INET6)
        listener.bind(("::1", 0))
    except OSError:
        pytest.skip("no IPv6 loopback on this machine")
    listener.listen(1)
    client = socket.create_connection(listener.getsockname()[:2])
    try:
        with pytest.raises(PathError, match="not IPv4"):
            verify_socket(client, ("172.20.10.1",), lambda: Route("172.20.10.1", "en7"))
    finally:
        client.close()
        listener.close()


def test_source_address_towards_sends_nothing_and_survives_no_route():
    assert netpath.source_address_towards("127.0.0.1") == "127.0.0.1"
    assert netpath.source_address_towards("not an address") is None
