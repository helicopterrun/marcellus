"""`lan.is_lan_request`: fails closed; forwarding headers only remove access."""

from __future__ import annotations

from typing import Any

import pytest
from starlette.requests import Request

from marcellus.lan import is_lan_request


def req(peer: Any = "10.0.0.5", headers: list[tuple[str, str]] | None = None) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or [])],
    }
    if peer is not None:
        scope["client"] = (peer, 1234)
    return Request(scope)


@pytest.mark.parametrize(
    ("peer", "expected"),
    [
        ("127.0.0.1", True),
        ("127.9.9.9", True),
        ("::1", True),
        ("10.0.0.1", True),
        ("10.255.255.255", True),
        ("172.16.0.1", True),
        ("172.31.255.255", True),
        ("172.15.255.255", False),
        ("172.32.0.1", False),
        ("192.168.0.1", True),
        ("192.168.255.255", True),
        ("169.254.1.1", True),
        ("fe80::1", True),
        ("fe80::1%eth0", True),
        ("febf::1", True),
        ("fec0::1", False),  # deprecated site-local
        ("fc00::1", True),
        ("fd12:3456::1", True),
        ("fe00::1", False),
        ("::ffff:192.168.1.5", True),  # IPv4-mapped
        ("::ffff:127.0.0.1", True),
        ("::ffff:8.8.8.8", False),
        ("::ffff:100.64.0.1", False),
        ("8.8.8.8", False),
        ("1.1.1.1", False),
        ("2001:4860:4860::8888", False),
        ("100.64.0.1", False),  # CGNAT / Tailscale
        ("100.127.255.255", False),
        ("192.0.2.1", False),  # documentation
        ("198.51.100.1", False),
        ("203.0.113.1", False),
        ("2001:db8::1", False),
        ("198.18.0.1", False),  # benchmarking
        ("240.0.0.1", False),
        ("0.0.0.0", False),
        ("255.255.255.255", False),
        ("224.0.0.1", False),
        ("::", False),
        ("testclient", False),
        ("", False),
        ("garbage", False),
        ("10.0.0", False),
        ("10.0.0.1.2", False),
        ("999.1.1.1", False),
    ],
)
def test_peer(peer: str, expected: bool) -> None:
    assert is_lan_request(req(peer)) is expected


def test_no_client() -> None:
    assert is_lan_request(req(None)) is False
    r = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": None})
    assert is_lan_request(r) is False
    r = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": ("", 0)})
    assert is_lan_request(r) is False


@pytest.mark.parametrize(
    "name", ["X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP", "True-Client-IP"]
)
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("192.168.1.9", True),
        ("192.168.1.9:5555", True),
        ("  192.168.1.9  ", True),
        ("10.0.0.2, 192.168.1.9", True),
        ("10.0.0.2,192.168.1.9,127.0.0.1", True),
        ("[fd00::2]", True),
        ("[fd00::2]:443", True),
        ("fd00::2", True),
        ("::ffff:10.0.0.2", True),
        ('"10.0.0.2"', True),
        ("8.8.8.8", False),
        ("8.8.8.8:80", False),
        ("10.0.0.2, 8.8.8.8", False),
        ("8.8.8.8, 10.0.0.2", False),  # the public one is first (the real client)
        ("100.64.0.9", False),
        ("203.0.113.5", False),
        ("[2001:4860::1]:443", False),
        ("::ffff:8.8.8.8", False),
        ("unknown", False),
        ("_hidden", False),
        ("", False),
        (" ", False),
        ("10.0.0.2,", False),  # empty entry
        (",10.0.0.2", False),
        ("10.0.0.2,,10.0.0.3", False),
        ("garbage", False),
        ("10.0.0.2 8.8.8.8", False),
        ("10.0.0.2:abc", False),
        ("[10.0.0.2", False),
        ("[10.0.0.2]x", False),
        ("10.0.0.2:", False),
    ],
)
def test_list_headers(name: str, value: str, expected: bool) -> None:
    assert is_lan_request(req("10.0.0.5", [(name, value)])) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("for=192.168.1.9", True),
        ("for=192.168.1.9;proto=https;by=203.0.113.43", True),
        ('for="[fd00::2]:4711"', True),
        ('for="[fd00::2]"', True),
        ("For=10.0.0.2, for=10.0.0.3", True),
        ("FOR = 10.0.0.2", True),
        ("proto=https;host=example.com", True),  # names no client
        ("for=8.8.8.8", False),
        ("for=10.0.0.2, for=8.8.8.8", False),
        ("for=10.0.0.2;proto=http, for=8.8.8.8;proto=http", False),
        ('for="[2001:4860::1]:4711"', False),
        ("for=unknown", False),
        ("for=_hidden", False),
        ("for=", False),
        ('for=""', False),
        ("for=100.64.0.1", False),
        ("for=garbage", False),
        ("", False),
        ('by="x;for=8.8.8.8"', False),  # smuggled inside a quoted value: still refused
    ],
)
def test_forwarded_header(value: str, expected: bool) -> None:
    assert is_lan_request(req("10.0.0.5", [("Forwarded", value)])) is expected


def test_multiple_and_duplicate_headers_all_checked() -> None:
    both_lan = [("X-Forwarded-For", "10.0.0.2"), ("X-Forwarded-For", "10.0.0.3")]
    assert is_lan_request(req("10.0.0.5", both_lan)) is True
    one_public = [("X-Forwarded-For", "10.0.0.2"), ("X-Forwarded-For", "8.8.8.8")]
    assert is_lan_request(req("10.0.0.5", one_public)) is False
    one_public_first = [("X-Forwarded-For", "8.8.8.8"), ("X-Forwarded-For", "10.0.0.2")]
    assert is_lan_request(req("10.0.0.5", one_public_first)) is False
    mixed = [("X-Forwarded-For", "10.0.0.2"), ("CF-Connecting-IP", "8.8.8.8")]
    assert is_lan_request(req("10.0.0.5", mixed)) is False
    mixed2 = [("Forwarded", "for=10.0.0.2"), ("X-Real-IP", "8.8.8.8")]
    assert is_lan_request(req("10.0.0.5", mixed2)) is False
    fwd_twice = [("Forwarded", "for=10.0.0.2"), ("Forwarded", "for=8.8.8.8")]
    assert is_lan_request(req("10.0.0.5", fwd_twice)) is False
    every = [
        ("X-Forwarded-For", "10.0.0.2"),
        ("Forwarded", "for=10.0.0.2"),
        ("X-Real-IP", "10.0.0.2"),
        ("CF-Connecting-IP", "10.0.0.2"),
        ("True-Client-IP", "10.0.0.2"),
    ]
    assert is_lan_request(req("10.0.0.5", every)) is True


def test_spoofed_private_xff_from_public_peer_is_not_lan() -> None:
    r = req("203.0.113.77", [("X-Forwarded-For", "192.168.1.2")])
    assert is_lan_request(r) is False
    assert is_lan_request(req("8.8.8.8", [("X-Real-IP", "127.0.0.1")])) is False
    assert is_lan_request(req("8.8.8.8", [("Forwarded", "for=10.0.0.1")])) is False


def test_public_xff_from_private_peer_is_not_lan() -> None:
    # A proxy on the LAN reporting a public client: the client is not at home.
    assert is_lan_request(req("192.168.1.2", [("X-Forwarded-For", "8.8.8.8")])) is False
    assert is_lan_request(req("127.0.0.1", [("CF-Connecting-IP", "2001:4860::1")])) is False


def test_unrelated_headers_ignored() -> None:
    others = [("X-Forwarded-Proto", "https"), ("Host", "example.com"), ("X-Other", "8.8.8.8")]
    r = req("10.0.0.5", others)
    assert is_lan_request(r) is True
