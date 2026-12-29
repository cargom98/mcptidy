"""Validate MCP HTTP URLs and classify hosts for probe redirect checks."""

from __future__ import annotations

import ipaddress
import socket
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

AddressType = Literal["public", "loopback", "link_local", "private"]

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_METHOD_PRESERVING_REDIRECTS = frozenset({307, 308})
MAX_PROBE_REDIRECTS = 5


def strip_url_userinfo(url: str) -> str:
    """Return `url` without username or password."""

    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    hostname = parts.hostname or ""
    netloc = _format_netloc(hostname, parts.port)
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def redact_url_for_display(url: str) -> str:
    """Return a URL safe to put in errors: userinfo removed, query values hidden."""

    raw = str(url)
    try:
        stripped = strip_url_userinfo(raw)
        parts = urlsplit(stripped)
    except Exception:
        return "[redacted-url]"
    if not parts.query:
        return stripped
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    redacted = [(name, "[redacted]" if value else value) for name, value in pairs]
    query = urlencode(redacted, safe="[]")
    hostname = parts.hostname or ""
    netloc = _format_netloc(hostname, parts.port) if hostname else parts.netloc
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def validate_mcp_http_url(url: str, *, server_name: str | None = None) -> str:
    """Return a sanitized HTTP(S) MCP URL, or raise ValueError.

    Only ``http`` and ``https`` are allowed. Plain HTTP is accepted only for
    loopback hosts. Userinfo is stripped.
    """

    label = f"Server {server_name!r} " if server_name is not None else ""
    raw = str(url).strip()
    shown = redact_url_for_display(raw)
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError(f"{label}has unsupported URL {shown!r}")
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(f"{label}has unsupported URL {shown!r}: only http and https are allowed")
    if not parts.hostname:
        raise ValueError(f"{label}has unsupported URL {shown!r}: missing host")
    sanitized = strip_url_userinfo(raw)
    sanitized_parts = urlsplit(sanitized)
    host = sanitized_parts.hostname or ""
    if scheme == "http" and not is_loopback_host(host):
        raise ValueError(
            f"{label}URL {redact_url_for_display(sanitized)!r} must use HTTPS unless the host is loopback "
            "(127.0.0.1, localhost, or ::1)"
        )
    return sanitized


def is_loopback_host(host: str) -> bool:
    return address_type_for_host(host) == "loopback"


def address_type_for_host(host: str) -> AddressType:
    """Classify a host. Names are not resolved, so all but localhost count as public."""

    cleaned = host.rstrip(".").lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned == "localhost" or cleaned.endswith(".localhost"):
        return "loopback"
    try:
        address = ipaddress.ip_address(cleaned if ":" in cleaned else socket.inet_aton(cleaned))
    except (OSError, ValueError):
        return "public"
    if address.is_loopback:
        return "loopback"
    if address.is_link_local:
        return "link_local"
    return "public" if address.is_global else "private"


def address_type_for_url(url: str) -> AddressType:
    host = urlsplit(url).hostname or ""
    return address_type_for_host(host)


def probe_redirect_target(current_url: str, location: str, *, configured_url: str) -> str | None:
    """Return the next probe URL when a redirect is safe to follow, else None.

    Hops must stay on the configured origin (or upgrade HTTP to HTTPS on the
    same host with default ports), keep http/https, omit credentials, and pass
    the same HTTPS-or-loopback and public/loopback address checks the MCP SDK
    applies to discovered URLs.
    """

    if not location:
        return None
    try:
        joined = urljoin(current_url, location)
        parts = urlsplit(joined)
        if parts.username is not None or parts.password is not None:
            return None
        nxt = validate_mcp_http_url(joined)
    except ValueError:
        return None
    if not _within_origin(current_url, nxt):
        return None
    configured_type = address_type_for_url(configured_url)
    next_type = address_type_for_url(nxt)
    if next_type not in {"public", configured_type}:
        return None
    if urlsplit(nxt).scheme != "https" and next_type != "loopback":
        return None
    return nxt


def redirect_keeps_method(status_code: int) -> bool:
    return status_code in _METHOD_PRESERVING_REDIRECTS


def is_redirect_status(status_code: int) -> bool:
    return status_code in _REDIRECT_STATUSES


def _within_origin(current_url: str, next_url: str) -> bool:
    current = urlsplit(current_url)
    nxt = urlsplit(next_url)
    current_host = (current.hostname or "").lower()
    next_host = (nxt.hostname or "").lower()
    if (
        current.scheme.lower() == nxt.scheme.lower()
        and current_host == next_host
        and _effective_port(current) == _effective_port(nxt)
    ):
        return True
    return (
        current_host == next_host
        and current.scheme.lower() == "http"
        and current.port is None
        and nxt.scheme.lower() == "https"
        and nxt.port is None
    )


def _effective_port(parts) -> int | None:
    if parts.port is not None:
        return parts.port
    if parts.scheme.lower() == "https":
        return 443
    if parts.scheme.lower() == "http":
        return 80
    return None


def _format_netloc(hostname: str, port: int | None) -> str:
    host = f"[{hostname}]" if ":" in hostname else hostname
    if port is None:
        return host
    return f"{host}:{port}"
