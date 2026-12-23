"""Detect HTTP OAuth challenges even when MCP clients wrap 401/403 responses."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

AUTH_STATUS_CODES = frozenset({401, 403})

_STATUS_RE = re.compile(r"\b(401|403)\b")
_AUTH_PHRASE_RE = re.compile(
    r"unauthorized|www-authenticate|authentication required|invalid_token|insufficient_scope",
    re.IGNORECASE,
)
_ORIGIN_REJECT_RE = re.compile(r"invalid origin", re.IGNORECASE)
_TRANSPORT_TYPE_NAMES = frozenset(
    {
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "TimeoutException",
        "NetworkError",
        "ProxyError",
        "UnsupportedProtocol",
    }
)

_PROBE_PAYLOAD = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "mcptidy", "version": "0"},
    },
}


def iter_exceptions(exc: BaseException | None) -> Iterator[BaseException]:
    """Yield `exc` and every nested group member, cause, and context."""

    seen: set[int] = set()
    stack: list[BaseException] = []
    if exc is not None:
        stack.append(exc)
    while stack:
        current = stack.pop()
        marker = id(current)
        if marker in seen:
            continue
        seen.add(marker)
        yield current
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)


def _header_map(headers: Any) -> Mapping[str, str] | None:
    if headers is None:
        return None
    if isinstance(headers, Mapping):
        return headers
    getter = getattr(headers, "get", None)
    if callable(getter):
        return headers
    return None


def _www_authenticate(source: Any) -> str | None:
    headers = _header_map(getattr(source, "headers", None))
    if headers is None:
        return None
    try:
        value = headers.get("WWW-Authenticate") or headers.get("www-authenticate")
    except Exception:
        return None
    if value is None or value == "":
        return None
    return str(value)


def _status_code(exc: BaseException) -> int | None:
    for attr in ("status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    if response is not None:
        value = getattr(response, "status_code", None)
        if isinstance(value, int):
            return value
    return None


def _is_origin_rejection(status: int | None, text: str, www_authenticate: str | None) -> bool:
    return status == 403 and not www_authenticate and bool(_ORIGIN_REJECT_RE.search(text))


def exception_indicates_http_auth(exc: BaseException) -> bool:
    """Return True when the exception tree itself carries a 401/403 auth challenge."""

    for item in iter_exceptions(exc):
        text = str(item)
        status = _status_code(item)
        www = _www_authenticate(item) or _www_authenticate(getattr(item, "response", None))
        if _is_origin_rejection(status, text, www):
            continue
        if status in AUTH_STATUS_CODES:
            return True
        if www:
            return True
        if _ORIGIN_REJECT_RE.search(text):
            continue
        if _STATUS_RE.search(text) or _AUTH_PHRASE_RE.search(text):
            return True
    return False


def exception_indicates_transport_failure(exc: BaseException) -> bool:
    """Return True for connect/DNS/timeout failures that must not trigger OAuth."""

    for item in iter_exceptions(exc):
        if type(item).__name__ in _TRANSPORT_TYPE_NAMES:
            return True
        if isinstance(item, (ConnectionError, TimeoutError)):
            return True
        if isinstance(item, OSError) and getattr(item, "errno", None) in {111, 61, 101, 110, 113}:
            # ECONNREFUSED, ETIMEDOUT, ENETUNREACH, EHOSTUNREACH across POSIX variants.
            return True
    return False


def response_requires_auth(status_code: int, headers: Any = None, body: str | bytes | None = None) -> bool:
    """Classify a raw HTTP response as an OAuth/auth challenge."""

    www = None
    mapped = _header_map(headers)
    if mapped is not None:
        try:
            raw = mapped.get("WWW-Authenticate") or mapped.get("www-authenticate")
        except Exception:
            raw = None
        if raw:
            www = str(raw)
    if isinstance(body, bytes):
        text = body.decode("utf-8", errors="replace")
    else:
        text = body or ""
    if _is_origin_rejection(status_code, text, www):
        return False
    if status_code in AUTH_STATUS_CODES:
        return True
    return bool(www)


async def probe_http_auth_challenge(
    url: str,
    *,
    timeout: float = 5.0,
    headers: Mapping[str, str] | None = None,
) -> bool:
    """POST an MCP initialize and return True when the server answers 401/403."""

    import httpx

    from mcptidy.urls import (
        MAX_PROBE_REDIRECTS,
        is_redirect_status,
        probe_redirect_target,
        redirect_keeps_method,
        validate_mcp_http_url,
    )

    try:
        current = validate_mcp_http_url(url)
    except ValueError:
        return False
    configured = current
    request_headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }
    if headers:
        request_headers.update(headers)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            for _ in range(MAX_PROBE_REDIRECTS + 1):
                response = await client.post(current, headers=request_headers, json=_PROBE_PAYLOAD)
                if not is_redirect_status(response.status_code):
                    return response_requires_auth(response.status_code, response.headers, response.content)
                if not redirect_keeps_method(response.status_code):
                    return False
                location = response.headers.get("location") or response.headers.get("Location")
                nxt = probe_redirect_target(current, location or "", configured_url=configured)
                if nxt is None:
                    return False
                current = nxt
    except httpx.HTTPError:
        return False
    except OSError:
        return False
    return False


async def http_auth_challenge(
    exc: BaseException,
    url: str | None,
    *,
    timeout: float = 5.0,
    headers: Mapping[str, str] | None = None,
) -> bool:
    """Decide whether a failed HTTP MCP connect is an auth challenge.

    mcp 2.x Streamable HTTP turns both 401 and 500 into the same wrapped
    ``MCPError: Server returned an error response``, so a follow-up probe is
    required when the exception tree has no status code.
    """

    if exception_indicates_http_auth(exc):
        return True
    if exception_indicates_transport_failure(exc):
        return False
    if not url:
        return False
    return await probe_http_auth_challenge(url, timeout=timeout, headers=headers)
