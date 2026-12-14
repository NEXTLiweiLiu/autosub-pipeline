"""DNS-over-HTTPS fallback for networks with poisoned system DNS.

Some networks return unrelated or unreachable IP addresses for blocked
domains while the real addresses still work. This module resolves the host
through DoH, verifies which address completes a TLS handshake for the real
hostname, and returns that address so it can be pinned for HTTP and Chromium.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

DOH_URL = "https://doh.pub/dns-query"
DOH_TIMEOUT = 5.0
_DOH_TTL = 600.0
_DOH_FAILURE_TTL = 30.0
_PIN_TTL = 300.0
_PIN_FAILURE_TTL = 15.0
_SYSTEM_PROBE_TIMEOUT = 1.2
_DOH_PROBE_TIMEOUT = 2.0

# Cloudflare edge addresses that usually route customer zones by SNI.
# They are only tried after both system DNS and DoH fail TLS verification.
CLOUDFLARE_FALLBACK_IPS = (
    "104.16.0.1",
    "104.17.0.1",
    "104.18.0.1",
    "104.19.0.1",
    "104.20.0.1",
    "104.21.0.1",
    "172.66.0.1",
)

_lock = threading.Lock()
_doh_cache: dict[str, tuple[float, list[str]]] = {}
_pin_cache: dict[tuple[str, int], tuple[float, str | None]] = {}


def _is_ipv4(value: str) -> bool:
    try:
        ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return True


def _normalize_host(host: str) -> str:
    return (host or "").strip().lower().rstrip(".")


def clear_cache() -> None:
    with _lock:
        _doh_cache.clear()
        _pin_cache.clear()


def system_ips(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return []
    return list(dict.fromkeys(info[4][0] for info in infos if _is_ipv4(info[4][0])))


def doh_ips(host: str, timeout: float = DOH_TIMEOUT, *, refresh: bool = False) -> list[str]:
    host = _normalize_host(host)
    now = time.monotonic()
    if not refresh:
        with _lock:
            cached = _doh_cache.get(host)
            if cached and now < cached[0]:
                return list(cached[1])
    query = urllib.parse.urlencode({"name": host, "type": "A"})
    request = urllib.request.Request(
        f"{DOH_URL}?{query}",
        headers={"accept": "application/dns-json", "user-agent": "autosub/1.0"},
    )
    ips: list[str] = []
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8", errors="replace"))
        for answer in data.get("Answer", []):
            value = str(answer.get("data") or "")
            if answer.get("type") == 1 and _is_ipv4(value):
                ips.append(value)
        ips = list(dict.fromkeys(ips))
    except Exception as exc:
        log.debug("DoH lookup failed for %s: %s", host, exc)
    ttl = _DOH_TTL if ips else _DOH_FAILURE_TTL
    with _lock:
        _doh_cache[host] = (now + ttl, ips)
    return ips


def proxy_for_url(url: str) -> str | None:
    parts = urllib.parse.urlsplit(url)
    host = _normalize_host(parts.hostname or "")
    if not host or host in ("localhost", "127.0.0.1", "::1"):
        return None
    try:
        if urllib.request.proxy_bypass(host):
            return None
    except Exception:
        pass
    proxies = urllib.request.getproxies()
    proxy = proxies.get(parts.scheme.lower()) or proxies.get("all")
    if not proxy:
        return None
    proxy = str(proxy).strip()
    if "://" not in proxy:
        proxy = "http://" + proxy
    return proxy


def _tls_ok(ip: str, host: str, port: int, timeout: float) -> bool:
    try:
        sock = socket.create_connection((ip, port), timeout=timeout)
    except OSError:
        return False
    try:
        context = ssl.create_default_context()
        with context.wrap_socket(sock, server_hostname=host):
            return True
    except (OSError, ssl.SSLError, ValueError):
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def pinned_ip_for_host(host: str, port: int = 443) -> str | None:
    host = _normalize_host(host)
    if not host or host == "localhost" or _is_ipv4(host):
        return None
    key = (host, int(port))
    now = time.monotonic()
    with _lock:
        cached = _pin_cache.get(key)
        if cached and now < cached[0]:
            return cached[1]

    pinned: str | None = None
    system = system_ips(host)
    system_ok = any(
        _tls_ok(ip, host, port, _SYSTEM_PROBE_TIMEOUT) for ip in system[:3]
    )
    if system_ok:
        with _lock:
            _pin_cache[key] = (now + _PIN_TTL, None)
        return None

    for refresh in (False, True):
        doh = doh_ips(host, refresh=refresh)
        for ip in doh[:3]:
            if _tls_ok(ip, host, port, _DOH_PROBE_TIMEOUT):
                pinned = ip
                break
        if pinned:
            break

    if not pinned:
        for ip in CLOUDFLARE_FALLBACK_IPS:
            if _tls_ok(ip, host, port, _DOH_PROBE_TIMEOUT):
                pinned = ip
                break

    ttl = _PIN_TTL if pinned else _PIN_FAILURE_TTL
    with _lock:
        _pin_cache[key] = (now + ttl, pinned)
    if pinned:
        log.info("System DNS for %s appears unusable; pinned address %s", host, pinned)
    return pinned


def pinned_ip_for_url(url: str) -> str | None:
    if proxy_for_url(url):
        return None
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https":
        return None
    host = _normalize_host(parts.hostname or "")
    if not host:
        return None
    return pinned_ip_for_host(host, parts.port or 443)
