"""Audit an mcp.json: per-server tool counts, token burn, and wrap projection."""

from __future__ import annotations

import asyncio
from typing import Any

from mcptidy.auth_detect import exception_indicates_http_auth, http_auth_challenge
from mcptidy.config import McpConfig, is_mcptidy_entry, resolve_config
from mcptidy.redact import redact_upstream_error
from mcptidy.tokens import count_payload_tokens, projected_wrap_tokens, tokenizer_name
from mcptidy.upstream import UpstreamError, fetch_server_tools

CLIENT_NOTES = {
    "cursor": "Cursor can defer MCP tool details; the saving is largest in clients that load every tool up front.",
    "claude": (
        "Claude Code tool search may already defer definitions; "
        "treat the after-wrap number as the upfront tools/list size."
    ),
    "vscode": "VS Code / Copilot can fail requests above 128 tools; wrapping also helps that hard cap.",
    "kiro": None,
    "windsurf": None,
}


async def _audit_one(name: str, spec: Any, timeout: float) -> dict[str, Any]:
    row: dict[str, Any] = {
        "server": name,
        "transport": spec.transport,
        "tools": None,
        "tokens": None,
        "status": "ok",
        "error": None,
    }
    try:
        _indexed, raw = await asyncio.wait_for(
            fetch_server_tools(spec, timeout=timeout, oauth=False),
            timeout=timeout + 2,
        )
        counted = count_payload_tokens({"tools": raw})
        row["tools"] = len(raw)
        row["tokens"] = counted.tokens
        row["tokenizer"] = counted.tokenizer
        row["fallback"] = counted.fallback
    except Exception as exc:
        message = redact_upstream_error(str(exc))
        needs_auth = False
        if spec.is_http:
            needs_auth = await http_auth_challenge(
                exc,
                spec.url,
                timeout=min(timeout, 5.0),
                headers=spec.headers or None,
            )
        elif exception_indicates_http_auth(exc):
            needs_auth = True
        if needs_auth:
            row["status"] = "auth_required"
            row["error"] = f"needs authentication: {message}"
        else:
            row["status"] = "error"
            row["error"] = message
        if isinstance(exc, UpstreamError) and row["status"] != "auth_required":
            row["error"] = redact_upstream_error(str(exc))
    return row


async def audit_config(
    *,
    config_path: str | None,
    client: str | None,
    timeout: float = 25.0,
) -> dict[str, Any]:
    config: McpConfig = resolve_config(config_path, client)
    rows: list[dict[str, Any]] = []
    for name, spec in config.servers.items():
        if is_mcptidy_entry(name, spec):
            rows.append(
                {
                    "server": name,
                    "transport": spec.transport,
                    "tools": 2,
                    "tokens": projected_wrap_tokens().tokens,
                    "status": "already_wrapped",
                    "error": None,
                }
            )
            continue
        rows.append(await _audit_one(name, spec, timeout))

    ok_rows = [row for row in rows if row["status"] in {"ok", "already_wrapped"} and row["tokens"] is not None]
    total_tools = sum(int(row["tools"] or 0) for row in ok_rows)
    total_tokens = sum(int(row["tokens"] or 0) for row in ok_rows)
    after = projected_wrap_tokens()
    # Unwrapped small servers stay in the config; projection assumes wrapping every reachable server.
    projected_after = after.tokens
    kept_tokens = 0
    report = {
        "config": str(config.path),
        "client": config.client or client,
        "tokenizer": tokenizer_name(),
        "servers": rows,
        "total_tools": total_tools,
        "total_tokens": total_tokens,
        "after_wrap_tools": 2,
        "after_wrap_tokens": projected_after,
        "saved_tokens": max(0, total_tokens - projected_after - kept_tokens),
        "note": CLIENT_NOTES.get((config.client or client or ""), None),
    }
    return report


def format_audit_table(report: dict[str, Any]) -> str:
    headers = ("server", "transport", "tools", "tokens", "status")
    rows = []
    for item in report["servers"]:
        tools = "-" if item["tools"] is None else str(item["tools"])
        tokens = "-" if item["tokens"] is None else str(item["tokens"])
        status = item["status"] if not item.get("error") else f"{item['status']}: {item['error']}"
        rows.append((item["server"], item["transport"], tools, tokens, status))
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], min(len(cell), 72 if i == 4 else 40))

    def fmt(row: tuple[str, ...]) -> str:
        cells = []
        for i, cell in enumerate(row):
            text = cell if len(cell) <= widths[i] else cell[: widths[i] - 1] + "…"
            cells.append(text.ljust(widths[i]))
        return "  ".join(cells)

    lines = [
        f"config: {report['config']}",
        f"tokenizer: {report['tokenizer']}",
        "",
        fmt(headers),
        fmt(tuple("-" * w for w in widths)),
    ]
    lines.extend(fmt(row) for row in rows)
    lines.append("")
    lines.append(f"total tools: {report['total_tools']}")
    lines.append(f"upfront tools/list tokens: {report['total_tokens']}")
    lines.append(
        f"after wrap: {report['after_wrap_tools']} tools, ~{report['after_wrap_tokens']} tokens"
        f"  (saves ~{report['saved_tokens']})"
    )
    if report.get("note"):
        lines.append(f"note: {report['note']}")
    if str(report.get("tokenizer", "")).startswith("fallback/"):
        lines.append("note: token counts use the chars/4 fallback because tiktoken encodings were unavailable.")
    return "\n".join(lines) + "\n"
