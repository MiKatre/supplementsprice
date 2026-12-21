"""Outbound URL validation and domain-boundary helpers to guard against SSRF."""

import ipaddress
import socket
from collections.abc import Iterable
from urllib.parse import urljoin, urlsplit

ALLOWED_SCHEMES = frozenset({"http", "https"})


class UnsafeURLError(ValueError):
    """Raised when a URL violates outbound scheme, host, or IP address policy."""


def _has_control_chars(s: str) -> bool:
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in s)


def _has_whitespace(s: str) -> bool:
    return any(c.isspace() for c in s)


def _split_url(url: str):
    try:
        return urlsplit(url)
    except ValueError:
        return None


def is_http_url(url: str) -> bool:
    """True when url is a clean http(s) URL without control characters, whitespace, backslashes, or credentials."""
    if not isinstance(url, str) or not url or url != url.strip() or _has_control_chars(url):
        return False
    parsed = _split_url(url)
    if parsed is None:
        return False
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return False
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or "\\" in parsed.netloc
        or _has_whitespace(parsed.netloc)
    ):
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    return bool(parsed.hostname)


def safe_http_url(url: str | None) -> str | None:
    """Return stripped URL when it is a safe http(s) URL, else None."""
    if not isinstance(url, str):
        return None
    u = url.strip()
    return u if is_http_url(u) else None


def safe_urljoin(base: str, ref: str) -> str | None:
    """Join base and ref safely, returning None on malformed bracketed URLs or non-strings."""
    if not isinstance(base, str) or not isinstance(ref, str):
        return None
    try:
        return urljoin(base, ref)
    except ValueError:
        return None


def extract_host(url_or_host: str) -> str:
    """Return normalized lowercase hostname without trailing dot, or empty string."""
    if not isinstance(url_or_host, str) or not url_or_host.strip() or _has_control_chars(url_or_host):
        return ""
    raw = url_or_host.strip()
    if "://" not in raw:
        clean = raw.strip("[]").split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(clean)
            if isinstance(ip, ipaddress.IPv6Address):
                return str(ip).lower()
        except ValueError:
            pass
    parsed = _split_url(raw if "://" in raw else f"//{raw}")
    if parsed is None or "\\" in parsed.netloc or _has_whitespace(parsed.netloc):
        return ""
    host = parsed.hostname or ""
    return host.rstrip(".").lower()


def base_domain(url_or_host: str) -> str:
    """Return normalized host with a single leading www. removed when a subdomain remains."""
    host = extract_host(url_or_host)
    if host.startswith("www.") and "." in host[4:]:
        return host[4:]
    return host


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
    if url != url.strip() or _has_control_chars(url):
        raise UnsafeURLError(f"Invalid whitespace or control character in URL: {url!r}")
    parsed = _split_url(url)
    if parsed is None:
        raise UnsafeURLError(f"Malformed URL: {url!r}")
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UnsafeURLError(f"Disallowed URL scheme {scheme!r} in {url}")
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or "\\" in parsed.netloc
        or _has_whitespace(parsed.netloc)
    ):
        raise UnsafeURLError(f"Disallowed authority syntax in {url}")
    try:
        port = parsed.port
    except ValueError as e:
        raise UnsafeURLError(f"Invalid port in {url}") from e
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        raise UnsafeURLError(f"Missing host in {url}")
    if allowed_hosts is not None and not host_matches(url, allowed_hosts):
        raise UnsafeURLError(f"Host {host!r} outside allowed domain boundary for {url}")

    # Direct IP literal check before DNS resolution (normalize IDNA first to block Unicode-dot octal IPv4).
    clean_host = host.split("%", 1)[0]
    if not clean_host.isascii():
        try:
            clean_host = clean_host.encode("idna").decode("ascii").rstrip(".")
        except UnicodeError as e:
            raise UnsafeURLError(f"Invalid IDNA host {host!r} in {url}") from e
    try:
        ip = ipaddress.ip_address(clean_host)
    except ValueError:
        ip = None
    if ip is not None:
        if not _is_public_ip(ip):
            raise UnsafeURLError(f"Blocked non-global IP {ip} for {url}")
        return url

    try:
        packed = socket.inet_aton(clean_host)
    except OSError:
        packed = None
    if packed is not None:
        legacy_ip = ipaddress.IPv4Address(packed)
        raise UnsafeURLError(f"Blocked non-canonical IPv4 literal {clean_host!r} ({legacy_ip}) for {url}")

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
