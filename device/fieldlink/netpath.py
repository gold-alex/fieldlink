"""Which way out is this machine using right now?

The challenge requires telemetry to travel over the cellular link, with Wi-Fi
to any other network off. On a device with a single modem that is true by
construction. On a laptop behind a phone hotspot it is easy to get wrong
without noticing: the laptop quietly rejoins the home network and everything
keeps working, over the wrong path.

So the agent can be told ``--require-cellular``. Before every send it looks at
the default route and refuses to transmit unless the gateway is one of the
expected cellular gateways. Readings stay in the outbox and go out when the
path is right again.

An iPhone's Personal Hotspot always hands out 172.20.10.0/28 with the phone at
172.20.10.1, over Wi-Fi, USB and Bluetooth alike, which makes it a reliable
fingerprint. For another router, pass its LAN address with
``--cellular-gateway``.

The default route is only a statement about IPv4, and only about the moment it
was read. So when the guard is on, the transport also resolves IPv4 addresses
only (macOS picks its IPv6 default route separately, and it can still point at
home Wi-Fi), and every new connection is checked again after it is made:
``verify_socket`` confirms that the connection's own source address is the one
this machine holds on the link to the cellular gateway. A connection that
would leave any other way is closed before a byte of telemetry is written.

This is a local check of the first hop only. It proves the laptop is sending
through the phone; it cannot prove the phone is on cellular rather than its own
Wi-Fi. The two things that do prove it are on the phone (Wi-Fi off in Settings)
and on the SIM (its data counter moving and a live data session, both read
from the Telnyx Wireless API). The README's connectivity section walks through both.
"""

from __future__ import annotations

import contextlib
import platform
import re
import socket
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

IPHONE_HOTSPOT_GATEWAY = "172.20.10.1"


@dataclass(frozen=True)
class Route:
    gateway: str | None
    interface: str | None

    def is_cellular(self, gateways: tuple[str, ...] = (IPHONE_HOTSPOT_GATEWAY,)) -> bool:
        return self.gateway is not None and self.gateway in gateways

    def __str__(self) -> str:
        return f"gateway {self.gateway or 'none'} via {self.interface or 'none'}"


def parse_macos(output: str) -> Route:
    gateway = re.search(r"^\s*gateway:\s*(\S+)", output, re.M)
    interface = re.search(r"^\s*interface:\s*(\S+)", output, re.M)
    return Route(gateway.group(1) if gateway else None, interface.group(1) if interface else None)


def parse_linux(output: str) -> Route:
    # "default via 172.20.10.1 dev wlan0 proto dhcp src 172.20.10.4 metric 600"
    # The first line is the route in use (lowest metric is listed first).
    for line in output.splitlines():
        if line.startswith("default"):
            gateway = re.search(r"\bvia (\S+)", line)
            interface = re.search(r"\bdev (\S+)", line)
            return Route(gateway.group(1) if gateway else None, interface.group(1) if interface else None)
    return Route(None, None)


def default_route() -> Route:
    """The current default route, or Route(None, None) if there is none or it cannot be read."""
    try:
        if platform.system() == "Darwin":
            out = subprocess.run(
                ["/sbin/route", "-n", "get", "default"], capture_output=True, text=True, timeout=5
            ).stdout
            return parse_macos(out)
        out = subprocess.run(
            ["ip", "-4", "route", "show", "default"], capture_output=True, text=True, timeout=5
        ).stdout
        return parse_linux(out)
    except (OSError, subprocess.SubprocessError):
        return Route(None, None)


def source_address_towards(address: str) -> str | None:
    """The local address this machine would use to reach ``address``. Sends nothing."""
    try:
        with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as probe:
            probe.connect((address, 9))  # UDP connect only picks a route; no packet leaves
            return probe.getsockname()[0]
    except OSError:
        return None


class PathError(Exception):
    """A connection exists, but it is not going out through the cellular router."""


def verify_socket(
    sock: socket.socket,
    gateways: tuple[str, ...] = (IPHONE_HOTSPOT_GATEWAY,),
    route: Callable[[], Route] = default_route,
) -> None:
    """Raise PathError unless ``sock`` leaves through one of the cellular gateways.

    Two facts are combined. The default route's gateway is one of ``gateways``,
    so that gateway is a neighbour on some interface; and the socket's source
    address is the address this machine holds on that same interface. A
    connection that a VPN, a more specific route or a second network captured
    has a different source address and fails here.
    """
    if sock.family != socket.AF_INET:
        raise PathError("connection is not IPv4, so the default-route check says nothing about it")
    current = route()
    if not current.is_cellular(gateways):
        raise PathError(f"default route is {current}, not the cellular router")
    expected = source_address_towards(current.gateway or "")
    local = sock.getsockname()[0]
    if expected is None or local != expected:
        raise PathError(
            f"connection leaves from {local}, but the cellular router {current.gateway} is reached from {expected}"
        )
