"""Shared assertions for MCP tool results."""

from __future__ import annotations

import json
from typing import Any


def result_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    content = getattr(result, "content", None) or []
    parts: list[str] = []
    for block in content:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
    if parts:
        return "\n".join(parts)
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return json.dumps(structured, ensure_ascii=False)
    return str(result)


def result_is_error(result: Any) -> bool:
    return bool(getattr(result, "is_error", False))
