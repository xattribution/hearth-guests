"""LAN check for guest endpoints: who is asking, and by which address.

Pure Python, no Home Assistant imports. The Nabu Casa cloud check, the adapter list and the
internal URL need Home Assistant and live in views.py, and the addresses the owner chose live in
hub.py; this module only classifies addresses.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import ipaddress
from typing import Any
from urllib.parse import urlsplit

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

# Names that only ever lead somewhere on a local network: the internet's DNS doesn't have them,
# or a router's maker keeps them for the devices behind its routers (the last line).
LAN_SUFFIXES = (
    *(".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain"),
    *(".intranet", ".private", ".corp"),
    *(".fritz.box", ".attlocal.net", ".speedport.ip"),
)

# Where Home Assistant OS runs its add-ons. No phone is ever on it.
ADDON_NETWORKS = (
    ipaddress.ip_network("172.30.32.0/23"),
    ipaddress.ip_network("fd0c:ac1e:2100::/48"),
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


def _hostname(host: str | None) -> str:
    """The lower-case name or address in a Host header, without port, brackets or final dot.

    An address comes out as Python writes it, so that two spellings of one compare equal.
    """
    host = (host or "").strip().lower()
    if host.startswith("["):
        host = host[1:].partition("]")[0]
    elif host.count(":") == 1:
        host = host.partition(":")[0]
    host = host.rstrip(".")
    address = _parse(host)
    return host if address is None else str(address)


def url_host(url: str | None) -> str | None:
    """The host in an http(s) address, as `names_host` compares it; None when it has none."""
    try:
        parts = urlsplit((url or "").strip())
        host = _hostname(parts.netloc.rpartition("@")[2])
    except ValueError:
        return None
    return host if host and parts.scheme in ("http", "https") else None


def is_lan_host(
    host: str | None, home: Iterable[ipaddress.IPv6Network] = ()
) -> bool:
    """True when a Host header can only be a local address: a LAN or `home` one, or a local name.

    A tunnel (ssh -R, frp, a container's port proxy) connects from a local address whoever is
    at the other end, but the browser at that end still says which address it opened. Any other
    name may be the internet's too, and is the home's only when the owner says so (`names_host`).
    """
    name = _hostname(host)
    if not name:
        return False
    if _parse(name) is not None:
        return is_lan_address(name, home)
    return "." not in name or name.endswith(LAN_SUFFIXES)


def names_host(host: str | None, hosts: Iterable[str | None]) -> bool:
    """True when a Host header names one of `hosts` (from `url_host`)."""
    name = _hostname(host)
    return bool(name) and name in hosts


def is_this_machine(
    remote: str | None, adapters: Iterable[Mapping[str, Any]]
) -> bool:
    """True when a connection comes from the machine Home Assistant runs on, add-ons included.

    That is where a tunnel that ends on it connects from, and where no guest's phone is.
    """
    address = _parse(remote)
    if address is None or address.is_loopback:
        return True
    if any(address in network for network in ADDON_NETWORKS):
        return True
    return any(
        address == _parse(item.get("address"))
        for adapter in adapters
        for item in (*(adapter.get("ipv4") or ()), *(adapter.get("ipv6") or ()))
    )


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
