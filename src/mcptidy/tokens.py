"""Token counting for MCP tool definitions.

Uses tiktoken ``o200k_base`` when the encoding can be loaded. Otherwise falls
back to a transparent ``chars/4`` estimate and labels that fallback in output.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

_ENCODER = None
_ENCODER_NAME = "uninitialized"
_ENCODER_ERROR: str | None = None


@dataclass(frozen=True)
class TokenCount:
    tokens: int
    tokenizer: str
    fallback: bool


def tokenizer_name() -> str:
    _ensure_encoder()
    return _ENCODER_NAME


def _ensure_encoder() -> None:
    global _ENCODER, _ENCODER_NAME, _ENCODER_ERROR
    if _ENCODER_NAME != "uninitialized":
        return
    try:
        import tiktoken

        _ENCODER = tiktoken.get_encoding("o200k_base")
        _ENCODER_NAME = "tiktoken/o200k_base"
        _ENCODER_ERROR = None
    except Exception as exc:  # pragma: no cover - depends on local tiktoken data
        _ENCODER = None
        _ENCODER_NAME = "fallback/chars_div_4"
        _ENCODER_ERROR = str(exc)


def count_tokens(text: str) -> TokenCount:
    _ensure_encoder()
    if _ENCODER is not None:
        return TokenCount(tokens=len(_ENCODER.encode(text)), tokenizer=_ENCODER_NAME, fallback=False)
    # Clearly labeled fallback: average English/JSON is roughly 4 characters per token.
    estimate = max(0, (len(text) + 3) // 4)
    return TokenCount(tokens=estimate, tokenizer=_ENCODER_NAME, fallback=True)


def dumps_compact(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def count_payload_tokens(payload: Any) -> TokenCount:
    return count_tokens(dumps_compact(payload))


META_SEARCH_TOOL = {
    "name": "search_tools",
    "description": (
        "Search wrapped MCP tools by keyword. Returns compact matches: name, server, "
        "one-line summary, and a short parameter signature."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Natural language or identifier query"},
            "limit": {"type": "integer", "description": "Maximum matches to return", "default": 5},
            "server": {
                "type": ["string", "null"],
                "description": "Optional upstream server name filter",
                "default": None,
            },
        },
        "required": ["query"],
    },
}

META_CALL_TOOL = {
    "name": "call_tool",
    "description": (
        "Call a wrapped MCP tool by name with a flat arguments object. "
        "Use names returned by search_tools."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "tool_name": {"type": "string", "description": "Tool name from search_tools"},
            "arguments": {
                "type": ["object", "null"],
                "description": "Flat argument object for the upstream tool",
                "default": None,
            },
        },
        "required": ["tool_name"],
    },
}


def projected_wrap_tools() -> list[dict[str, Any]]:
    return [META_SEARCH_TOOL, META_CALL_TOOL]


def projected_wrap_tokens() -> TokenCount:
    return count_payload_tokens({"tools": projected_wrap_tools()})
