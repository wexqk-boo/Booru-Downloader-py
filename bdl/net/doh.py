"""DNS-over-HTTPS resolver for aiohttp.

The local resolver on this machine blocks the booru CDNs (``img4.gelbooru.com``,
``api-cdn.rule34.xxx``), so media downloads failed. DoH sidesteps that: the name
is resolved through Cloudflare, the connection goes to the returned IP, while
TLS/SNI keep the original hostname.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import socket
import time
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver

LOG = logging.getLogger(__name__)

DOH_URL = "https://cloudflare-dns.com/dns-query"
CACHE_TTL = 300.0
QUERY_TIMEOUT = 4.0
FAILURE_THRESHOLD = 3
COOLDOWN = 120.0
_SOCKS_SCHEMES = frozenset({"socks4", "socks4a", "socks5", "socks5h"})
_LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain"})
_SOCKS_WARNED = False


def is_socks_proxy(proxy: str | None) -> bool:
    if not proxy:
        return False
    try:
        return urlsplit(proxy).scheme.lower() in _SOCKS_SCHEMES
    except ValueError:
        return False


def build_connector(
    proxy: str | None,
    resolver: DoHResolver,
    *,
    limit: int = 24,
    limit_per_host: int = 0,
) -> tuple[aiohttp.BaseConnector, str | None]:
    """Build an aiohttp connector supporting HTTP and optional SOCKS proxies.

    Returns ``(connector, session_proxy)``. When ``aiohttp-socks`` handles a
    SOCKS URL, ``session_proxy`` is ``None`` because the connector owns routing.
    """
    global _SOCKS_WARNED
    clean_proxy = proxy or None
    if is_socks_proxy(clean_proxy):
        try:
            from aiohttp_socks import ProxyConnector
        except ImportError:
            if not _SOCKS_WARNED:
                _SOCKS_WARNED = True
                LOG.warning(
                    "SOCKS proxy (%s) requires 'aiohttp-socks' (pip install aiohttp-socks); connecting directly",
                    urlsplit(clean_proxy or "").scheme,
                )
            clean_proxy = None
        else:
            kwargs: dict[str, Any] = {"limit": limit, "ttl_dns_cache": 300}
            if limit_per_host > 0:
                kwargs["limit_per_host"] = limit_per_host
            return ProxyConnector.from_url(clean_proxy, **kwargs), None

    import sys

    connector_kwargs: dict[str, Any] = {
        "limit": limit,
        "ttl_dns_cache": 300,
        "resolver": resolver,
    }
    if limit_per_host > 0:
        connector_kwargs["limit_per_host"] = limit_per_host
    if sys.version_info < (3, 12, 7):
        connector_kwargs["enable_cleanup_closed"] = True
    return aiohttp.TCPConnector(**connector_kwargs), clean_proxy


class DoHResolver(AbstractResolver):
    """Cloudflare DoH resolver with per-host locks, caching and system DNS fallback."""

    def __init__(self, doh_url: str = DOH_URL, proxy: str | None = None) -> None:
        self._doh_url = doh_url
        #: Honour ``PROXY_URL`` here too: when the boards are only reachable
        #: through a proxy, cloudflare-dns.com usually is as well, and asking
        #: for it directly just burns the timeout before every single resolve.
        self._proxy = proxy or None
        self._cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        #: Per-host locks so resolving 12 different boards runs concurrently
        #: while duplicate lookups for the same CDN host still deduplicate.
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._session: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()
        #: Consecutive DoH failures and the time we may ask again. Guarded by
        #: the event loop only: every reader runs on the same loop.
        self._failures = 0
        self._retry_at = 0.0

    def _lock_for(self, host: str) -> asyncio.Lock:
        lock = self._host_locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            self._host_locks[host] = lock
        return lock

    def _in_cooldown(self) -> bool:
        return self._failures >= FAILURE_THRESHOLD and time.monotonic() < self._retry_at

    def _note_result(self, ok: bool) -> None:
        if ok:
            self._failures = 0
            return
        self._failures += 1
        if self._failures == FAILURE_THRESHOLD:
            self._retry_at = time.monotonic() + COOLDOWN
            LOG.warning(
                "DoH failed %d times in a row; skipping it for %.0f s and using system DNS",
                self._failures,
                COOLDOWN,
            )
        elif self._failures > FAILURE_THRESHOLD:
            self._retry_at = time.monotonic() + COOLDOWN

    async def _get_session(self) -> aiohttp.ClientSession:
        async with self._session_lock:
            if self._session is None or self._session.closed:
                proxy = self._proxy
                connector: aiohttp.BaseConnector | None = None
                if is_socks_proxy(proxy):
                    try:
                        from aiohttp_socks import ProxyConnector
                    except ImportError:
                        proxy = None
                    else:
                        connector = ProxyConnector.from_url(proxy)
                        proxy = None
                self._session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=QUERY_TIMEOUT),
                    connector=connector,
                    proxy=proxy,
                )
            return self._session

    async def resolve(self, host: str, port: int = 0, family: int = 0) -> list[dict[str, Any]]:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            actual = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
            return [{"hostname": host, "host": host, "port": port, "family": actual, "proto": 0, "flags": 0}]

        key = host.lower()
        if key in _LOCAL_NAMES:
            addresses = await self._system(host)
            records = [
                {"hostname": host, "host": ip_str, "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}
                for ip_str in addresses
            ]
            return self._adapt(records, host, port, family)

        cached = self._cache.get(key)
        if cached and cached[0] > time.monotonic():
            return self._adapt(cached[1], host, port, family)

        async with self._lock_for(key):
            cached = self._cache.get(key)
            if cached and cached[0] > time.monotonic():
                return self._adapt(cached[1], host, port, family)

            addresses = [] if self._in_cooldown() else await self._query(host)
            if not addresses:
                LOG.info("DoH has no record for %s, falling back to system DNS", host)
                addresses = await self._system(host)

            records = [
                {"hostname": host, "host": ip, "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}
                for ip in addresses
            ]
            if records:
                self._cache[key] = (time.monotonic() + CACHE_TTL, records)
            return self._adapt(records, host, port, family)

    async def _query(self, host: str) -> list[str]:
        params = {"name": host, "type": "A"}
        headers = {"accept": "application/dns-json"}
        try:
            session = await self._get_session()
            async with session.get(self._doh_url, params=params, headers=headers) as response:
                if response.status != 200:
                    LOG.warning("DoH returned HTTP %s", response.status)
                    self._note_result(False)
                    return []
                data = json.loads(await response.text())
        except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError) as exc:
            LOG.warning("DoH is unavailable: %s", exc)
            self._note_result(False)
            return []

        self._note_result(True)
        return [answer["data"] for answer in data.get("Answer", []) if answer.get("type") == 1 and answer.get("data")]

    @staticmethod
    async def _system(host: str) -> list[str]:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None, family=socket.AF_INET)
        except OSError:
            return []
        return sorted({info[4][0] for info in infos})

    @staticmethod
    def _adapt(records: list[dict[str, Any]], host: str, port: int, family: int) -> list[dict[str, Any]]:
        # Always report the address's real family, never the requested one:
        # an IPv4 address passed into an IPv6 socket fails to connect.
        adapted: list[dict[str, Any]] = []
        for record in records:
            ip = record.get("host", "")
            actual = socket.AF_INET6 if ":" in ip else socket.AF_INET
            adapted.append({**record, "hostname": host, "port": port, "family": actual})
        return adapted

    async def close(self) -> None:
        self._cache.clear()
        self._host_locks.clear()
        self._failures = 0
        self._retry_at = 0.0
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None
