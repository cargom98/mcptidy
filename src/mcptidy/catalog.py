"""Indexed tool records and compact signatures for search results."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from mcptidy.limits import (
    MAX_DESCRIPTION_CHARS,
    MAX_SCHEMA_BYTES,
    MAX_TITLE_CHARS,
    MAX_TOOL_NAME_CHARS,
)


def schema_type(schema: Any) -> str:
    if not isinstance(schema, dict):
        return "any"
    declared = schema.get("type")
    if isinstance(declared, str) and declared:
        if declared == "array":
            return f"{schema_type(schema.get('items'))}[]"
        return declared
    if "anyOf" in schema or "oneOf" in schema:
        branches = schema.get("anyOf") or schema.get("oneOf") or []
        labels = [schema_type(branch) for branch in branches if isinstance(branch, dict)]
        labels = [label for label in labels if label != "null"]
        return " | ".join(dict.fromkeys(labels)) or "any"
    if "properties" in schema:
        return "object"
    return "any"


def compact_signature(input_schema: dict[str, Any] | None) -> str:
    if not isinstance(input_schema, dict):
        return ""
    properties = input_schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return ""
    required = set(input_schema.get("required") or [])
    parts: list[str] = []
    for name, schema in properties.items():
        optional = "" if name in required else "?"
        parts.append(f"{name}{optional}: {schema_type(schema)}")
    return ", ".join(parts)


def one_line_summary(description: str | None, limit: int = 120) -> str:
    if not description:
        return ""
    text = " ".join(description.strip().split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def annotation_hints(tool: Any) -> tuple[bool | None, bool | None]:
    """Return (readOnlyHint, destructiveHint) from an MCP or FastMCP tool.

    Missing annotations stay ``None``. Callers must not guess from the tool name.
    """

    annotations = getattr(tool, "annotations", None)
    if annotations is None and isinstance(tool, dict):
        annotations = tool.get("annotations")
    if annotations is None:
        return None, None
    data: dict[str, Any]
    if hasattr(annotations, "model_dump"):
        dumped = annotations.model_dump(mode="json", by_alias=True, exclude_none=False)
        data = dumped if isinstance(dumped, dict) else {}
    elif isinstance(annotations, dict):
        data = annotations
    else:
        data = {
            "readOnlyHint": getattr(
                annotations, "read_only_hint", getattr(annotations, "readOnlyHint", None)
            ),
            "destructiveHint": getattr(
                annotations, "destructive_hint", getattr(annotations, "destructiveHint", None)
            ),
        }
    read_only = data.get("readOnlyHint", data.get("read_only_hint"))
    destructive = data.get("destructiveHint", data.get("destructive_hint"))
    return _optional_bool(read_only), _optional_bool(destructive)


def classify_access(read_only_hint: bool | None, destructive_hint: bool | None) -> str:
    """Classify a tool as read, write, or unknown using MCP annotations only."""

    if destructive_hint is True or read_only_hint is False:
        return "write"
    if read_only_hint is True:
        return "read"
    return "unknown"


@dataclass
class IndexedTool:
    server: str
    name: str
    description: str | None
    input_schema: dict[str, Any] = field(default_factory=dict)
    title: str | None = None
    read_only_hint: bool | None = None
    destructive_hint: bool | None = None

    @property
    def access(self) -> str:
        return classify_access(self.read_only_hint, self.destructive_hint)

    @property
    def qualified_name(self) -> str:
        return f"{self.server}/{self.name}"

    @property
    def signature(self) -> str:
        return compact_signature(self.input_schema)

    @property
    def summary(self) -> str:
        return one_line_summary(self.description or self.title)

    def searchable_text(self) -> str:
        parts = [self.server, self.name, self.qualified_name]
        if self.title:
            parts.append(self.title)
        if self.description:
            parts.append(self.description)
        properties = self.input_schema.get("properties") if isinstance(self.input_schema, dict) else None
        if isinstance(properties, dict):
            for param_name, param_info in properties.items():
                parts.append(str(param_name))
                if isinstance(param_info, dict) and param_info.get("description"):
                    parts.append(str(param_info["description"]))
        return " ".join(parts)

    def compact_line(self) -> str:
        sig = self.signature
        head = f"{self.qualified_name}({sig})" if sig else f"{self.qualified_name}()"
        summary = self.summary
        if summary:
            return f"{head} — {summary} [{self.server}]"
        return f"{head} [{self.server}]"

    def compact_dict(self) -> dict[str, Any]:
        return {
            "name": self.qualified_name,
            "server": self.server,
            "tool": self.name,
            "summary": self.summary,
            "signature": self.signature,
        }


def clip_text(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value)
    if len(text) <= limit:
        return text
    return text[:limit]


def schema_from_tool(tool: Any) -> dict[str, Any]:
    schema = getattr(tool, "input_schema", None)
    if schema is None:
        schema = getattr(tool, "inputSchema", None)
    if schema is None and isinstance(tool, dict):
        schema = tool.get("input_schema", tool.get("inputSchema"))
    if hasattr(schema, "model_dump"):
        schema = schema.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not isinstance(schema, dict):
        return {}
    return schema


def schema_byte_size(schema: dict[str, Any]) -> int:
    try:
        return len(json.dumps(schema, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return MAX_SCHEMA_BYTES + 1


def listed_tool_payload(tool: Any) -> dict[str, Any]:
    if hasattr(tool, "model_dump"):
        dumped = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        return dumped if isinstance(dumped, dict) else {"name": str(getattr(tool, "name", tool))}
    if isinstance(tool, dict):
        return dict(tool)
    payload = {"name": str(getattr(tool, "name", tool))}
    description = getattr(tool, "description", None)
    if description is not None:
        payload["description"] = description
    title = getattr(tool, "title", None)
    if title is not None:
        payload["title"] = title
    schema = schema_from_tool(tool)
    if schema:
        payload["inputSchema"] = schema
    annotations = getattr(tool, "annotations", None)
    if annotations is not None:
        payload["annotations"] = annotations
    return payload


def bound_listed_tool(tool: Any) -> BoundListedTool | None:
    """Return a size-capped copy of an upstream tool, or None to skip it."""

    raw_name = getattr(tool, "name", None)
    if raw_name is None and isinstance(tool, dict):
        raw_name = tool.get("name")
    name = str(raw_name or "").strip()
    if not name or len(name) > MAX_TOOL_NAME_CHARS:
        return None
    schema = schema_from_tool(tool)
    if schema_byte_size(schema) > MAX_SCHEMA_BYTES:
        return None
    description = getattr(tool, "description", None)
    if description is None and isinstance(tool, dict):
        description = tool.get("description")
    title = getattr(tool, "title", None)
    if title is None and isinstance(tool, dict):
        title = tool.get("title")
    annotations = getattr(tool, "annotations", None)
    if annotations is None and isinstance(tool, dict):
        annotations = tool.get("annotations")
    clipped_description = clip_text(None if description is None else str(description), MAX_DESCRIPTION_CHARS)
    clipped_title = clip_text(None if title is None else str(title), MAX_TITLE_CHARS)
    payload = listed_tool_payload(tool)
    payload["name"] = name
    if clipped_description is None:
        payload.pop("description", None)
    else:
        payload["description"] = clipped_description
    if clipped_title is None:
        payload.pop("title", None)
    else:
        payload["title"] = clipped_title
    if "inputSchema" in payload or "input_schema" not in payload:
        payload["inputSchema"] = schema
        payload.pop("input_schema", None)
    else:
        payload["input_schema"] = schema
    return BoundListedTool(
        name=name,
        description=clipped_description,
        input_schema=schema,
        title=clipped_title,
        annotations=annotations,
        payload=payload,
    )


@dataclass
class BoundListedTool:
    """Upstream tool after catalog-size limits have been applied."""

    name: str
    description: str | None = None
    input_schema: dict[str, Any] = field(default_factory=dict)
    title: str | None = None
    annotations: Any = None
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def inputSchema(self) -> dict[str, Any]:
        return self.input_schema

    def model_dump(
        self, mode: str = "json", by_alias: bool = True, exclude_none: bool = True
    ) -> dict[str, Any]:
        if self.payload:
            dumped = dict(self.payload)
            if exclude_none:
                return {key: value for key, value in dumped.items() if value is not None}
            return dumped
        payload: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema" if by_alias else "input_schema": self.input_schema,
            "title": self.title,
        }
        if self.annotations is not None:
            payload["annotations"] = self.annotations
        if exclude_none:
            return {key: value for key, value in payload.items() if value is not None}
        return payload


def tool_from_mcp(server: str, tool: Any) -> IndexedTool:
    schema = schema_from_tool(tool)
    if schema_byte_size(schema) > MAX_SCHEMA_BYTES:
        schema = {}
    read_only_hint, destructive_hint = annotation_hints(tool)
    name = clip_text(str(getattr(tool, "name", "")), MAX_TOOL_NAME_CHARS) or ""
    description = getattr(tool, "description", None)
    title = getattr(tool, "title", None)
    return IndexedTool(
        server=server,
        name=name,
        description=clip_text(None if description is None else str(description), MAX_DESCRIPTION_CHARS),
        input_schema=schema,
        title=clip_text(None if title is None else str(title), MAX_TITLE_CHARS),
        read_only_hint=read_only_hint,
        destructive_hint=destructive_hint,
    )


def serialize_listed_tool(tool: Any) -> dict[str, Any]:
    bounded = tool if isinstance(tool, BoundListedTool) else bound_listed_tool(tool)
    if bounded is None:
        return {"name": str(getattr(tool, "name", tool))}
    return bounded.model_dump(mode="json", by_alias=True, exclude_none=True)
