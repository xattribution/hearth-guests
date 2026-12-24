"""Tests for the rate limits, the LAN address check and APK storage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from hearth_guests.apk import ApkError, ApkStore
from hearth_guests.const import ACTION_BURST, ACTION_RATE, APK_MAX_CHUNK, APK_MAX_SIZE
from hearth_guests.netcheck import (
    home_networks,
    is_lan_address,
    is_lan_host,
    is_this_machine,
    names_host,
    url_host,
)
from hearth_guests.ratelimit import ActionLimiter, BadTokenLimiter


class FakeClock:
    """A controllable monotonic clock."""

    def __init__(self) -> None:
        """Start at zero."""
        self.now = 0.0

    def __call__(self) -> float:
        """Current time."""
        return self.now


# --- rate limit --------------------------------------------------------------------------


def test_limiter_blocks_after_ten_failures() -> None:
    """Ten failures in ten minutes block for fifteen minutes."""
    clock = FakeClock()
    limiter = BadTokenLimiter(clock=clock)
    for _ in range(9):
        assert limiter.record_failure("10.0.0.5") is False
        clock.now += 10
    assert not limiter.is_blocked("10.0.0.5")
    assert limiter.record_failure("10.0.0.5") is True
    assert limiter.is_blocked("10.0.0.5")
    assert not limiter.is_blocked("10.0.0.6")
    clock.now += 15 * 60 - 1
    assert limiter.is_blocked("10.0.0.5")
    clock.now += 1
    assert not limiter.is_blocked("10.0.0.5")
    # The counter starts over after a block.
    assert limiter.record_failure("10.0.0.5") is False


def test_limiter_window_slides() -> None:
    """Failures older than the window do not count."""
    clock = FakeClock()
    limiter = BadTokenLimiter(clock=clock)
    for _ in range(9):
        limiter.record_failure("ip")
    clock.now += 10 * 60 + 1
    for _ in range(9):
        assert limiter.record_failure("ip") is False
    assert not limiter.is_blocked("ip")


def test_limiter_memory_is_bounded() -> None:
    """Many distinct sources do not grow memory without bound."""
    clock = FakeClock()
    limiter = BadTokenLimiter(clock=clock)
    for i in range(10_000):
        limiter.record_failure(f"ip{i}")
    assert len(limiter._failures) <= 4096  # noqa: SLF001


def test_actions_have_a_burst_then_a_steady_rate() -> None:
    """A pass can tap quickly; a script runs into the steady rate, and only that pass does."""
    clock = FakeClock()
    limiter = ActionLimiter(clock=clock)
    assert all(limiter.allow("sam") for _ in range(ACTION_BURST))
    assert not limiter.allow("sam")
    assert limiter.allow("alex")
    clock.now += 1
    assert [limiter.allow("sam") for _ in range(int(ACTION_RATE) + 1)] == [
        *[True] * int(ACTION_RATE),
        False,
    ]
    # Waiting longer never saves up more than the burst.
    clock.now += 24 * 3600
    assert sum(limiter.allow("sam") for _ in range(ACTION_BURST * 2)) == ACTION_BURST
    limiter.forget("sam")
    limiter.forget("nobody")


# --- LAN check ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "remote",
    [
        "192.168.1.20",
        "10.1.2.3",
        "172.16.0.9",
        "127.0.0.1",
        "169.254.10.10",
        "::1",
        "fe80::1%eth0",
        "fd00::1234",
        "::ffff:192.168.1.20",
        "[fd00::1]",
    ],
)
def test_lan_addresses(remote: str) -> None:
    """Private, link-local and loopback addresses are LAN."""
    assert is_lan_address(remote)


@pytest.mark.parametrize(
    "remote",
    [
        None,
        "",
        "8.8.8.8",
        "100.64.1.1",  # CGNAT / Tailscale: not LAN
        "2001:4860:4860::8888",
        "::ffff:8.8.8.8",
        "0.0.0.0",
        "224.0.0.1",
        "not-an-ip",
        "192.168.1.20:8123",
        # Not reachable as such, but anyone on the internet can come from the first two.
        "2002:808:808::1",  # 6to4
        "2001:0:808:808::1",  # Teredo
        "198.18.0.1",
        "192.0.2.10",
        "240.0.0.1",
    ],
)
def test_non_lan_addresses(remote: str | None) -> None:
    """Public, unparseable and missing addresses are not LAN."""
    assert not is_lan_address(remote)


# 2000::/16 is global unicast space nobody has been given.
HOME = "2000:0:0:a::5"


def _adapter(*ipv6: tuple[str, int], enabled: bool = True) -> dict:
    """An adapter as the network integration describes it."""
    return {
        "name": "eth0",
        "enabled": enabled,
        "ipv4": [{"address": "192.168.1.5", "network_prefix": 24}],
        "ipv6": [
            {"address": a, "flowinfo": 0, "scope_id": 0, "network_prefix": p} for a, p in ipv6
        ],
    }


def test_public_ipv6_on_the_home_network_is_lan() -> None:
    """A phone on the home Wi-Fi often comes from a public address with the home's prefix."""
    home = home_networks([_adapter(("fe80::1", 64), (HOME, 64))])
    assert is_lan_address("2000:0:0:a:1234::9", home)
    assert is_lan_address("2000:0:0:a:1234::9%wlan0", home)
    # The same address is a stranger's without the home's networks, and other prefixes always
    # are: the neighbor's, and one of the same provider's.
    assert not is_lan_address("2000:0:0:a:1234::9")
    assert not is_lan_address("2000:0:0:b::9", home)
    assert not is_lan_address("2001:4860:4860::8888", home)
    assert not is_lan_address("8.8.8.8", home)
    assert not is_lan_address(None, home)


@pytest.mark.parametrize(
    "host",
    [
        "192.168.1.5:8123",
        "10.0.0.5",
        "127.0.0.1:8123",
        "[fd00::5]:8123",
        "[fe80::1%25eth0]:8123",
        "[2000:0:0:a::5]:8123",
        "homeassistant.local:8123",
        "HomeAssistant.Local.",
        "ha.lan",
        "ha.home.arpa",
        "homeassistant:8123",
        "localhost",
        "homeassistant.fritz.box:8123",
        "homeassistant.attlocal.net:8123",
        "homeassistant.speedport.ip:8123",
        "ha.intranet",
    ],
)
def test_lan_hosts(host: str) -> None:
    """Local addresses, and names that only exist on a local network."""
    assert is_lan_host(host, home_networks([_adapter((HOME, 64))]))


@pytest.mark.parametrize(
    "host",
    [
        None,
        "",
        ":8123",
        "home.example.com",
        "abcdef.ui.nabu.casa",
        "tunnel.example.net:443",
        "203.0.113.9:8123",
        "[2000:0:0:b::5]:8123",
        "192.168.1.5.example.com",
        "local.example.com",
        "evil.example.com#.local.example.com",
        "attlocal.net.example.com",
        "myfritz.box",
    ],
)
def test_hosts_that_are_not_lan(host: str | None) -> None:
    """External, cloud and tunnel addresses, however the request got here."""
    assert not is_lan_host(host, home_networks([_adapter((HOME, 64))]))


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://home.example.com", "home.example.com"),
        ("https://home.example.com:8123/", "HOME.example.com.:443"),
        ("HTTP://Home.Example.com/lovelace?x=1", "home.example.com"),
        (" https://user@home.example.com ", "home.example.com"),
        ("http://203.0.113.9:8123", "203.0.113.9"),
        ("http://[2000:0:0:b:0::5]:8123", "[2000:0:0:b::5]:8123"),
    ],
)
def test_a_url_names_its_host(url: str, host: str) -> None:
    """However the address was written down and whatever port or case the browser sends."""
    assert names_host(host, [None, url_host(url)])
    assert not names_host("tunnel.example.net", [None, url_host(url)])


@pytest.mark.parametrize(
    "url", [None, "", "home.example.com", "ftp://home.example.com", "https://", "http://[::1", "//x"]
)
def test_urls_without_a_host(url: str | None) -> None:
    """Nothing to match, and an empty Host header doesn't match that either."""
    assert url_host(url) is None
    assert not names_host("", [url_host(url)])
    assert not names_host(None, [url_host(url)])


def test_this_machine() -> None:
    """Loopback, Home Assistant's own addresses and its add-ons; not a phone on the Wi-Fi."""
    adapters = [_adapter((HOME, 64)), {"name": "lo", "enabled": False}]
    for remote in ("127.0.0.1", "::1", "192.168.1.5", "::ffff:192.168.1.5", HOME):
        assert is_this_machine(remote, adapters)
    for addon in ("172.30.33.4", "fd0c:ac1e:2100::4"):
        assert is_this_machine(addon, adapters)
    # Who can't be told apart isn't taken for a guest.
    assert is_this_machine(None, adapters)
    for remote in ("192.168.1.57", "192.168.1.1", "2000:0:0:a::99", "172.17.0.2"):
        assert not is_this_machine(remote, adapters)


def test_only_real_home_networks_count() -> None:
    """Disabled adapters and prefixes wider than one link are not the home."""
    assert home_networks([_adapter((HOME, 64), enabled=False)]) == ()
    assert home_networks([_adapter((HOME, 48), (HOME, 56), (HOME, 0))]) == ()
    assert home_networks([_adapter(("not-an-ip", 64)), {"name": "lo", "enabled": True}]) == ()
    # An address of its own says nothing about who else is on the link.
    assert not is_lan_address("2000:0:0:a::9", home_networks([_adapter((HOME, 128))]))


# --- APK store ---------------------------------------------------------------------------


def _apk(size: int) -> bytes:
    body = bytes(i % 251 for i in range(size - 2))
    return b"PK" + body


def _upload(store: ApkStore, data: bytes, chunk: int) -> dict:
    result: dict = {}
    for offset in range(0, len(data), chunk):
        result = store.write_chunk(
            offset=offset,
            total=len(data),
            version_code=42,
            version_name="1.2.3",
            data=data[offset : offset + chunk],
        )
    return result


def test_apk_chunked_upload(tmp_path: Path) -> None:
    """A chunked upload lands atomically with metadata."""
    store = ApkStore(tmp_path / "hg")
    assert store.load_meta() is None
    data = _apk(10_000)
    result = _upload(store, data, 3000)
    digest = hashlib.sha256(data).hexdigest()
    assert result["done"] is True
    assert result["received"] == 10_000
    assert result["sha256"] == digest
    assert store.apk_path.read_bytes() == data
    meta = store.load_meta()
    assert meta is not None
    assert {k: meta[k] for k in ("version_name", "version_code", "size", "sha256")} == {
        "version_name": "1.2.3",
        "version_code": 42,
        "size": 10_000,
        "sha256": digest,
    }
    assert "uploaded_at" in meta
    assert not (tmp_path / "hg" / "hearth.apk.part").exists()
    assert json.loads((tmp_path / "hg" / "hearth.apk.json").read_text())["size"] == 10_000


def test_apk_intermediate_chunks_report_received(tmp_path: Path) -> None:
    """Intermediate chunks return {received}."""
    store = ApkStore(tmp_path)
    data = _apk(100)
    assert store.write_chunk(
        offset=0, total=100, version_code=1, version_name="1", data=data[:40]
    ) == {"received": 40}


def test_apk_rejects_gaps_and_mismatches(tmp_path: Path) -> None:
    """Chunks must continue the upload in progress."""
    store = ApkStore(tmp_path)
    data = _apk(100)
    with pytest.raises(ApkError) as err:
        store.write_chunk(offset=40, total=100, version_code=1, version_name="1", data=data[40:])
    assert err.value.code == "bad_offset"
    store.write_chunk(offset=0, total=100, version_code=1, version_name="1", data=data[:40])
    with pytest.raises(ApkError) as err:
        store.write_chunk(offset=50, total=100, version_code=1, version_name="1", data=data[50:])
    assert (err.value.code, err.value.received) == ("bad_offset", 40)
    with pytest.raises(ApkError) as err:
        store.write_chunk(offset=40, total=100, version_code=2, version_name="1", data=data[40:])
    assert err.value.code == "bad_offset"
    with pytest.raises(ApkError) as err:
        store.write_chunk(offset=40, total=100, version_code=1, version_name="1", data=data[40:] + b"x")
    assert err.value.code == "too_large"
    # Restarting at 0 works.
    assert _upload(store, data, 60)["done"] is True


def test_apk_rejects_non_zip_and_oversize(tmp_path: Path) -> None:
    """The file must start with PK, and sizes are bounded."""
    store = ApkStore(tmp_path)
    with pytest.raises(ApkError) as err:
        store.write_chunk(offset=0, total=4, version_code=1, version_name="1", data=b"MZ\x00\x00")
    assert err.value.code == "not_apk"
    with pytest.raises(ApkError) as err:
        store.write_chunk(
            offset=0, total=APK_MAX_SIZE + 1, version_code=1, version_name="1", data=b"PK"
        )
    assert err.value.code == "too_large"
    with pytest.raises(ApkError) as err:
        store.write_chunk(
            offset=0,
            total=APK_MAX_SIZE,
            version_code=1,
            version_name="1",
            data=b"PK" + bytes(APK_MAX_CHUNK),
        )
    assert err.value.code == "chunk_too_large"
    with pytest.raises(ApkError) as err:
        store.write_chunk(offset=0, total=4, version_code=1, version_name="", data=b"PK00")
    assert err.value.code == "bad_request"
    assert store.load_meta() is None


def test_apk_replacement_keeps_old_until_done(tmp_path: Path) -> None:
    """A new upload does not disturb the shared APK until it completes."""
    store = ApkStore(tmp_path)
    first = _apk(50)
    _upload(store, first, 50)
    second = _apk(80)
    store.write_chunk(offset=0, total=80, version_code=2, version_name="2", data=second[:30])
    assert store.apk_path.read_bytes() == first
    assert store.load_meta()["version_code"] == 42
    store.write_chunk(offset=30, total=80, version_code=2, version_name="2", data=second[30:])
    assert store.apk_path.read_bytes() == second
    assert store.load_meta()["version_code"] == 2
