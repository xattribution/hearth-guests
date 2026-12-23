"""LAN address check for guest endpoints.

Pure Python, no Home Assistant imports. The Nabu Casa cloud check and the adapter list need
Home Assistant and live in views.py; this module only classifies addresses.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import ipaddress
from typing import Any

# One link is a /64. A shorter prefix is a whole delegation or a provider's network, which
# strangers share.
MIN_HOME_PREFIX = 64

# Spelled out, because `is_private` means "not globally reachable": it also covers 6to4 and
# Teredo (anyone on the internet), test networks and the reserved 240.0.0.0/4.
LAN_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "127.0.0.0/8",
        "fc00::/7",
        "fe80::/10",
        "::1/128",
    )
)

# Set by a proxy: the address is then what the proxy says, not who connected.
FORWARDING_HEADERS = ("Forwarded", "X-Forwarded-For", "X-Real-IP", "Via")


def _parse(remote: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An address, without brackets or zone id; IPv4-mapped IPv6 as its IPv4 address."""
    if not remote:
        return None
    host = remote.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def is_lan_address(
    remote: str | None, home: Iterable[ipaddress.IPv6Network] = ()
) -> bool:
    """True for private, link-local and loopback addresses, and ones inside `home`.

    Unparseable or missing addresses are treated as not on the LAN. IPv4-mapped IPv6
    addresses are judged by their IPv4 address, and IPv6 zone ids ("%eth0") are ignored.
    """
    address = _parse(remote)
    if address is None:
        return False
    return any(address in network for network in (*LAN_NETWORKS, *home))


def home_networks(
    adapters: Iterable[Mapping[str, Any]],
) -> tuple[ipaddress.IPv6Network, ...]:
    """The IPv6 networks Home Assistant's own enabled adapters are on.

    A phone on the home Wi-Fi reaches Home Assistant over IPv6 from a public address, which
    looks like any other on the internet except that it shares the adapter's prefix.
    `adapters` is the network integration's list.
    """
    networks: list[ipaddress.IPv6Network] = []
    for adapter in adapters:
        if not adapter.get("enabled"):
            continue
        for item in adapter.get("ipv6") or ():
            address = _parse(item.get("address"))
            prefix = item.get("network_prefix")
            if (
                not isinstance(address, ipaddress.IPv6Address)
                or not isinstance(prefix, int)
                or not MIN_HOME_PREFIX <= prefix <= 128
            ):
                continue
            networks.append(ipaddress.IPv6Network((address, prefix), strict=False))
    return tuple(networks)
