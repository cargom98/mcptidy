"""Redact URLs and credential-like substrings from upstream error text."""

from __future__ import annotations

import re

REDACTED = "[redacted]"
REDACTED_URL = "[redacted-url]"

_URL_RE = re.compile(
    r"""(?ix)
    \b(?:https?|wss?|file)://
    [^\s'"<>]+
    """
)
_BEARER_RE = re.compile(r"(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._\-+/=]+")
_HEADER_RE = re.compile(
    r"""(?ix)
    \b(
        authorization
        | proxy-authorization
        | cookie
        | set-cookie
        | x-api-key
        | api-key
        | x-auth-token
        | x-access-token
    )
    \s*[:=]\s*
    (?:bearer\s+|basic\s+)?
    [^\s,;]+
    """
)
_ASSIGN_RE = re.compile(
    r"""(?ix)
    \b(
        password
        | passwd
        | secret
        | token
        | api[_-]?key
        | access[_-]?token
        | refresh[_-]?token
        | client[_-]?secret
        | auth[_-]?token
    )
    \s*[:=]\s*
    [^\s,;]+
    """
)
_FLAG_EQ_RE = re.compile(
    r"""(?ix)
    (?<!\S)
    (--?(?:
        api[_-]?key
        | apikey
        | api[_-]?token
        | access[_-]?token
        | refresh[_-]?token
        | auth[_-]?token
        | token
        | secret
        | client[_-]?secret
        | password
        | passwd
        | authorization
        | bearer
        | key
        | private[_-]?key
        | header
        | h
    ))
    =
    [^\s,;]+
    """
)
_FLAG_VALUE_RE = re.compile(
    r"""(?ix)
    (?<!\S)
    (--?(?:
        api[_-]?key
        | apikey
        | api[_-]?token
        | access[_-]?token
        | refresh[_-]?token
        | auth[_-]?token
        | token
        | secret
        | client[_-]?secret
        | password
        | passwd
        | authorization
        | bearer
        | key
        | private[_-]?key
        | header
        | h
    ))
    \s+
    (?:
        (?:authorization|proxy-authorization|cookie|x-api-key|api-key|x-auth-token|x-access-token)
        \s*:\s*
    )?
    (?:bearer\s+|basic\s+)?
    [^\s,;]+
    """
)
_QUERY_RE = re.compile(
    r"""(?ix)
    ([?&])
    (
        api[_-]?key
        | apikey
        | api[_-]?token
        | access[_-]?token
        | refresh[_-]?token
        | auth[_-]?token
        | token
        | secret
        | client[_-]?secret
        | password
        | passwd
        | authorization
        | key
    )
    =
    [^&\s'"<>]+
    """
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_GITHUB_PAT_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")
_OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_TRAILING_PUNCT_RE = re.compile(r"[)\].,;:]+$")


def redact_upstream_error(message: str | None) -> str:
    """Return error text with URLs and credential-like values replaced."""

    if message is None:
        return ""
    text = str(message)
    if not text:
        return ""
    text = _URL_RE.sub(_replace_url, text)
    text = _QUERY_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}={REDACTED}", text)
    text = _HEADER_RE.sub(lambda match: f"{match.group(1)}: {REDACTED}", text)
    text = _BEARER_RE.sub(lambda match: f"{match.group(1)}{REDACTED}", text)
    text = _ASSIGN_RE.sub(lambda match: f"{match.group(1)}={REDACTED}", text)
    text = _FLAG_EQ_RE.sub(lambda match: f"{match.group(1)}={REDACTED}", text)
    text = _FLAG_VALUE_RE.sub(lambda match: f"{match.group(1)} {REDACTED}", text)
    text = _JWT_RE.sub(REDACTED, text)
    text = _GITHUB_PAT_RE.sub(REDACTED, text)
    text = _OPENAI_KEY_RE.sub(REDACTED, text)
    return text


def _replace_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    trimmed = _TRAILING_PUNCT_RE.sub("", raw)
    suffix = raw[len(trimmed) :]
    return f"{REDACTED_URL}{suffix}"
