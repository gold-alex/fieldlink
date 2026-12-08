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

This is a local check of the first hop only. It proves the laptop is sending
through the phone; it cannot prove the phone is on cellular rather than its own
Wi-Fi. The two things that do prove it are on the phone (Wi-Fi off in Settings)
and in the cloud (the source IP the ingest function logs as ``via_ip``, and the
SIM's data counter moving). The README's connectivity section walks through both.
"""

from __future__ import annotations

import platform
import re
import subprocess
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
