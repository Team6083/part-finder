"""Outbound HTTP for lookups, with the SSRF guard.

Every request goes through `http_get` / `http_post`, which use a session that

* ignores proxy and CA-bundle environment variables and ~/.netrc (`trust_env=False`), and
* when the guard is on (server mode), connects only to public IP addresses. The check runs
  on the addresses the socket is actually opened to, so a DNS answer that changes between
  a check and the connect cannot redirect the request. TLS still verifies the certificate
  and sends SNI for the hostname, because only the socket creation is replaced.

The host allowlist and redirect handling live in parsers.py; this module is the IP half.
"""
from __future__ import annotations

import ipaddress
import socket

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError


class BlockedAddress(ValueError):
    """The host resolves only to addresses the server must not connect to."""


_guard_enabled = False

# Forms that carry another address or reach it through a gateway. None is needed to reach
# a store, so they are refused whole instead of being unwrapped.
_TUNNEL_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "64:ff9b::/96",     # NAT64
    "64:ff9b:1::/48",   # local-use NAT64
    "2002::/16",        # 6to4
    "2001::/32",        # Teredo
))


def set_guard(enabled: bool) -> None:
    global _guard_enabled
    _guard_enabled = enabled


def is_public_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether the server may connect to ip: globally routable unicast only."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:  # ::ffff:10.0.0.1 is 10.0.0.1
            return is_public_address(ip.ipv4_mapped)
        if any(ip in net for net in _TUNNEL_NETWORKS):
            return False
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified or not ip.is_global
    )


def _ip(address: str):
    # getaddrinfo may append an IPv6 zone id ("fe80::1%eth0").
    return ipaddress.ip_address(address.split("%", 1)[0])


def create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, socket_options=None):
    """urllib3.util.connection.create_connection, refusing non-public addresses.

    Resolves, validates every candidate, then connects to the validated address itself.
    """
    host, port = address
    host = host.strip("[]")
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    last_error: OSError | None = None
    blocked = 0
    for family, socktype, proto, _canon, sockaddr in infos:
        if _guard_enabled and not is_public_address(_ip(sockaddr[0])):
            blocked += 1
            continue
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            for opt in socket_options or ():
                sock.setsockopt(*opt)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as e:
            last_error = e
            if sock is not None:
                sock.close()
    if blocked and last_error is None:
        raise BlockedAddress("destination address not allowed")
    raise last_error or OSError("no usable address")


class _NewConnMixin:
    def _new_conn(self):
        try:
            return create_connection(
                (self._dns_host, self.port), self.timeout,
                source_address=self.source_address, socket_options=self.socket_options,
            )
        except socket.gaierror as e:
            raise NameResolutionError(self.host, self, e) from e
        except TimeoutError as e:
            raise ConnectTimeoutError(
                self, f"Connection to {self.host} timed out. (connect timeout={self.timeout})") from e
        except BlockedAddress:
            raise
        except OSError as e:
            raise NewConnectionError(self, f"Failed to establish a new connection: {e}") from e


class _Connection(_NewConnMixin, HTTPConnection):
    pass


class _SecureConnection(_NewConnMixin, HTTPSConnection):
    pass


class _Pool(HTTPConnectionPool):
    ConnectionCls = _Connection


class _SecurePool(HTTPSConnectionPool):
    ConnectionCls = _SecureConnection


class _Adapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _Pool, "https": _SecurePool}


_adapter = _Adapter()


def _session() -> requests.Session:
    # One session per call: no cookies carried from one lookup to the next. The adapter, and
    # so the connection pool, is shared.
    s = requests.Session()
    s.trust_env = False
    s.mount("http://", _adapter)
    s.mount("https://", _adapter)
    return s


def http_get(url, **kwargs):
    return _session().get(url, **kwargs)


def http_post(url, **kwargs):
    return _session().post(url, **kwargs)
