"""Lightweight JSON Schema checks for call_tool argument hints."""

from __future__ import annotations

from typing import Any


def validate_arguments(schema: dict[str, Any] | None, arguments: dict[str, Any] | None) -> list[str]:
    args = arguments or {}
    if not isinstance(args, dict):
        return ["arguments must be a JSON object of flat parameter names to values"]
    if not isinstance(schema, dict):
        return []
    errors: list[str] = []
    required = schema.get("required") or []
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    for name in required:
        if name not in args:
            expected = ""
            field = properties.get(name) if isinstance(properties, dict) else None
            if isinstance(field, dict) and field.get("type"):
                expected = f" ({field['type']})"
            errors.append(f"missing required argument {name!r}{expected}")
    if properties:
        unknown = [key for key in args if key not in properties]
        if unknown and schema.get("additionalProperties") is False:
            errors.append("unknown arguments: " + ", ".join(sorted(unknown)))
        for key, value in args.items():
            field = properties.get(key)
            if not isinstance(field, dict):
                continue
            declared = field.get("type")
            if not declared or value is None:
                continue
            if not _matches_type(declared, value):
                errors.append(f"argument {key!r} should be {declared}, got {type(value).__name__}")
    return errors


def _matches_type(declared: Any, value: Any) -> bool:
    types = declared if isinstance(declared, list) else [declared]
    for item in types:
        if item == "string" and isinstance(value, str):
            return True
        if item == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if item == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
        if item == "boolean" and isinstance(value, bool):
            return True
        if item == "object" and isinstance(value, dict):
            return True
        if item == "array" and isinstance(value, list):
            return True
        if item == "null" and value is None:
            return True
    return False


def format_schema_hint(tool_name: str, schema: dict[str, Any] | None, errors: list[str]) -> str:
    from mcptidy.catalog import compact_signature

    signature = compact_signature(schema)
    lines = [f"Could not call {tool_name}:"]
    lines.extend(f"- {error}" for error in errors)
    if signature:
        lines.append(f"Expected signature: {tool_name}({signature})")
    return "\n".join(lines)
