"""Outbound URL validation and domain-boundary helpers to guard against SSRF."""

import ipaddress
import socket
from collections.abc import Iterable
from urllib.parse import urlsplit

ALLOWED_SCHEMES = frozenset({"http", "https"})


class UnsafeURLError(ValueError):
    """Raised when a URL violates outbound scheme, host, or IP address policy."""


def is_http_url(url: str) -> bool:
    """True when url is a non-empty http(s) URL without control characters or credentials."""
    if not isinstance(url, str) or not url or any(c in url for c in ("\r", "\n", "\x00")):
        return False
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    return bool(parsed.hostname)


def extract_host(url_or_host: str) -> str:
    """Return normalized lowercase hostname without trailing dot, or empty string."""
    if not isinstance(url_or_host, str) or not url_or_host.strip():
        return ""
    raw = url_or_host.strip()
    parsed = urlsplit(raw) if "://" in raw else urlsplit(f"//{raw}")
    host = parsed.hostname or ""
    return host.rstrip(".").lower()


def base_domain(url_or_host: str) -> str:
    """Return normalized host with a single leading www. removed."""
    return extract_host(url_or_host).removeprefix("www.")


def host_matches(url_or_host: str, allowed_hosts: str | Iterable[str]) -> bool:
    """True when url_or_host equals an allowed domain or is a dot-prefixed subdomain of it."""
    host = extract_host(url_or_host)
    if not host:
        return False
    if isinstance(allowed_hosts, str):
        allowed_hosts = (allowed_hosts,)
    for allowed in allowed_hosts:
        if not allowed:
            continue
        domain = base_domain(allowed)
        if domain and (host == domain or host.endswith("." + domain)):
            return True
    return False


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not ip.is_multicast
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _check_ip_str(ip_str: str, url: str) -> None:
    clean = ip_str.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError as e:
        raise UnsafeURLError(f"Invalid IP address {ip_str!r} for {url}") from e
    if not _is_public_ip(ip):
        raise UnsafeURLError(f"Blocked non-global IP {ip} for {url}")


def validate_url(
    url: str,
    *,
    allowed_hosts: str | Iterable[str] | None = None,
    resolver=None,
) -> str:
    """Validate that url is an http(s) URL without credentials resolving only to public IPs."""
    if not isinstance(url, str) or not url.strip():
        raise UnsafeURLError("Empty URL")
    if any(c in url for c in ("\r", "\n", "\x00")):
        raise UnsafeURLError(f"Control character in URL: {url!r}")
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UnsafeURLError(f"Disallowed URL scheme {scheme!r} in {url}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise UnsafeURLError(f"Embedded credentials are not allowed in {url}")
    try:
        port = parsed.port
    except ValueError as e:
        raise UnsafeURLError(f"Invalid port in {url}") from e
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        raise UnsafeURLError(f"Missing host in {url}")
    if allowed_hosts is not None and not host_matches(host, allowed_hosts):
        raise UnsafeURLError(f"Host {host!r} outside allowed domain boundary for {url}")

    clean_host = host.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(clean_host)
    except ValueError:
        ip = None
    if ip is not None:
        if not _is_public_ip(ip):
            raise UnsafeURLError(f"Blocked non-global IP {ip} for {url}")
        return url

    resolve = resolver or socket.getaddrinfo
    target_port = port or (443 if scheme == "https" else 80)
    try:
        infos = resolve(host, target_port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise UnsafeURLError(f"DNS resolution failed for {host!r}: {e}") from e
    if not infos:
        raise UnsafeURLError(f"DNS resolution returned no addresses for {host!r}")
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        _check_ip_str(sockaddr[0], url)
    return url
