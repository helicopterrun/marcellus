"""Is this request from the home network? Fails closed.

Used to keep sensitive routes (the microphone history) off anything that
reaches Marcellus through a tunnel or reverse proxy that names a public
client. The rule: the socket peer must be a loopback, private or link-local
address, AND every client address any forwarding header names must be too.
Forwarding headers are client-controlled, so they can only ever REMOVE
access here, never grant it.

Known limit: a tunnel or proxy that sits on the LAN and adds no forwarding
header at all looks exactly like a LAN client. Nothing in the request can
tell them apart; keep such a proxy from forwarding to these routes.

Python's `ipaddress.is_private` is also true for documentation, benchmark
and reserved ranges, and false for nothing we want here, so the allowed
networks are listed explicitly. 100.64.0.0/10 (carrier-grade NAT, which is
also what Tailscale hands out) is deliberately not LAN.
"""

from __future__ import annotations

import ipaddress
import re

from starlette.requests import Request

_IPAddr = ipaddress.IPv4Address | ipaddress.IPv6Address

_LAN_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "127.0.0.0/8",  # loopback
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",  # link-local
        "::1/128",  # loopback
        "fc00::/7",  # unique local
        "fe80::/10",  # link-local
    )
)

#: Headers whose every value is a comma-separated list of client addresses.
_LIST_HEADERS = ("x-forwarded-for", "x-real-ip", "cf-connecting-ip", "true-client-ip")
_FOR_PARAM = re.compile(r'(?i)(?:^|[;,\s])for\s*=\s*("[^"]*"|[^;,\s]*)')


def _parse(token: str) -> _IPAddr | None:
    """One address as it appears in a header: optional quotes, brackets,
    port and zone id; IPv4-mapped IPv6 is unwrapped. None if unparseable."""
    t = token.strip().strip('"').strip()
    if not t:
        return None
    if t.startswith("["):
        end = t.find("]")
        if end < 0:
            return None
        rest = t[end + 1 :]
        if rest and not re.fullmatch(r":\d{1,5}", rest):
            return None
        t = t[1:end]
    elif t.count(":") == 1:  # ip:port (a bare IPv6 address has several)
        host, _, port = t.partition(":")
        if not port.isdigit():
            return None
        t = host
    t = t.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(t)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _is_lan(addr: _IPAddr) -> bool:
    return any(addr in net for net in _LAN_NETWORKS if net.version == addr.version)


def _token_is_lan(token: str) -> bool:
    addr = _parse(token)
    return addr is not None and _is_lan(addr)


def is_lan_request(request: Request) -> bool:
    client = request.scope.get("client")
    if not client or not client[0] or not _token_is_lan(str(client[0])):
        return False
    for name in _LIST_HEADERS:
        for value in request.headers.getlist(name):
            entries = value.split(",")
            if not all(_token_is_lan(e) for e in entries):
                return False
    for value in request.headers.getlist("forwarded"):
        if not value.strip():
            return False
        for m in _FOR_PARAM.finditer(value):
            if not _token_is_lan(m.group(1)):
                return False
    return True
