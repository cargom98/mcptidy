"""Indexed tool records and compact signatures for search results."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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


def tool_from_mcp(server: str, tool: Any) -> IndexedTool:
    schema = getattr(tool, "input_schema", None)
    if schema is None:
        schema = getattr(tool, "inputSchema", None)
    if hasattr(schema, "model_dump"):
        schema = schema.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not isinstance(schema, dict):
        schema = {}
    read_only_hint, destructive_hint = annotation_hints(tool)
    return IndexedTool(
        server=server,
        name=str(tool.name),
        description=getattr(tool, "description", None),
        input_schema=schema,
        title=getattr(tool, "title", None),
        read_only_hint=read_only_hint,
        destructive_hint=destructive_hint,
    )


def serialize_listed_tool(tool: Any) -> dict[str, Any]:
    if hasattr(tool, "model_dump"):
        return tool.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(tool, dict):
        return tool
    return {"name": str(getattr(tool, "name", tool))}
