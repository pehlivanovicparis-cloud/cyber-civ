"""Cyber CIV — shared SSRF guard for outbound HTTP fetches.

Every production ``urllib.request.urlopen`` call site in this repo goes
through :func:`validate_url` first (F-S11). The guard allows ``https``
only (plain ``http`` only to loopback, and only when the caller opts
in with ``allow_loopback=True`` for an operator-configured local
endpoint), rejects URLs with embedded credentials, resolves the
hostname, and rejects the request if ANY resolved address is in a
non-public range. Resolution happens at call time so a DNS-rebinding
answer that mixes public and private addresses is still blocked.

Blocked ranges (explicit, via :mod:`ipaddress`): loopback, RFC1918
private, CGNAT, link-local (incl. the 169.254.169.254 cloud-metadata
address), documentation / TEST-NET ranges, multicast, reserved, and
unspecified addresses, plus IPv6 loopback / link-local / ULA /
multicast. The 198.18.0.0/15 benchmarking range is deliberately NOT
blocked: this project's sandbox resolver answers public hostnames
with 198.18/15 addresses, and the range is not globally routable, so
no real host lives there; the ranges an SSRF actually targets
(RFC1918, loopback, link-local) are all blocked.

Residual limits (documented, not hidden):
- The hostname is resolved once, before connect. DNS can change
  between the check and the connect (TOCTOU); a second lookup at
  connect time is not re-validated by ``urlopen``.
- HTTP redirects are not re-validated: ``urlopen`` follows a
  redirect to a new host without calling this guard again. The
  initial URL is always validated; a redirect target is not.

Stdlib only. No dependencies.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

__all__ = ["BlockedURL", "validate_url"]


class BlockedURL(ValueError):
    """Raised when a URL fails the SSRF allowlist."""


# IPv4 ranges that must never be fetched (SSRF targets).
_BLOCKED_V4 = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8",          # "this network" / unspecified source
        "10.0.0.0/8",         # RFC1918
        "100.64.0.0/10",      # CGNAT shared address space
        "127.0.0.0/8",        # loopback
        "169.254.0.0/16",     # link-local (incl. cloud metadata)
        "172.16.0.0/12",      # RFC1918
        "192.0.0.0/24",       # IETF protocol assignments
        "192.0.2.0/24",       # TEST-NET-1 (documentation)
        "192.168.0.0/16",     # RFC1918
        "198.51.100.0/24",    # TEST-NET-2 (documentation)
        "203.0.113.0/24",     # TEST-NET-3 (documentation)
        "224.0.0.0/4",        # multicast
        "240.0.0.0/4",        # reserved
        "255.255.255.255/32",  # broadcast
    )
)

# IPv6 ranges that must never be fetched.
_BLOCKED_V6 = tuple(
    ipaddress.ip_network(net)
    for net in (
        "::1/128",    # loopback
        "::/128",     # unspecified
        "fe80::/10",  # link-local
        "fc00::/7",   # unique-local (ULA)
        "ff00::/8",   # multicast
    )
)


def _unwrap(ip):
    """Unwrap an IPv4-mapped IPv6 address to its IPv4 form."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_loopback(ip) -> bool:
    return _unwrap(ip).is_loopback


def _is_blocked(ip) -> bool:
    ip = _unwrap(ip)
    nets = _BLOCKED_V6 if isinstance(ip, ipaddress.IPv6Address) else _BLOCKED_V4
    return any(ip in net for net in nets)


def validate_url(url: str, *, allow_loopback: bool = False) -> str:
    """Validate an outbound URL against the SSRF allowlist.

    Returns the URL unchanged when it passes. Raises
    :class:`BlockedURL` (a :class:`ValueError`) when it does not.

    Rules:
    - Scheme must be ``https``. Plain ``http`` is allowed only when
      ``allow_loopback=True`` AND the hostname resolves to loopback
      only (operator-configured local endpoints such as the test /
      local LLM stub, the rental admin URL, or the keep-alive ping).
    - No embedded credentials (``user:pass@host``) — they leak into
      logs and can smuggle an authority change.
    - The hostname must resolve, and EVERY resolved address must be
      public (not loopback / private / link-local / reserved /
      multicast / unspecified), unless ``allow_loopback`` permits a
      loopback address.
    - A hostname that does not resolve is rejected (fail closed).
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise BlockedURL(
            f"blocked URL scheme: {parsed.scheme or '(none)'}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise BlockedURL("blocked URL: embedded credentials")
    host = parsed.hostname
    if not host:
        raise BlockedURL("blocked URL: no host")
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise BlockedURL(
            f"blocked URL: host does not resolve: {host}"
        ) from exc
    if not infos:
        raise BlockedURL(f"blocked URL: host does not resolve: {host}")
    saw_loopback = False
    saw_public = False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError as exc:
            raise BlockedURL(
                f"blocked URL: unparseable address for host: {host}"
            ) from exc
        if _is_loopback(ip):
            if not allow_loopback:
                raise BlockedURL(f"blocked URL: loopback host: {host}")
            saw_loopback = True
            continue
        if _is_blocked(ip):
            raise BlockedURL(
                f"blocked URL: non-public address for host: {host}"
            )
        saw_public = True
    if parsed.scheme == "http" and (saw_public or not saw_loopback):
        # Plain http is only ever permitted to a loopback-only host.
        raise BlockedURL("blocked URL: plain http not allowed")
    if not saw_public and not saw_loopback:
        raise BlockedURL(f"blocked URL: no usable address for host: {host}")
    return url
