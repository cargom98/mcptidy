"""Optional FastMCP 4.x helper. FastMCP is imported only when this module is used."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from typing import Annotated, Any

from mcptidy.catalog import IndexedTool, annotation_hints, classify_access, compact_signature, one_line_summary
from mcptidy.monitor import UsageMonitor, elapsed_ms, result_token_count
from mcptidy.search import SearchEngine
from mcptidy.validate import format_schema_hint, validate_arguments


def _require_fastmcp() -> tuple[Any, Any, Any]:
    try:
        from fastmcp.server.context import Context as FastMCPContext
        from fastmcp.server.transforms.search.base import BaseSearchTransform as FastMCPSearch
        from fastmcp.tools.base import Tool as FastMCPTool
    except ImportError as exc:  # pragma: no cover - exercised when extra missing
        raise ImportError(
            "enable_mcptidy requires FastMCP 4.x. Install with: pip install 'mcptidy[fastmcp]'"
        ) from exc
    # Bind onto module globals so postponed annotations on nested tool functions resolve.
    globals()["Context"] = FastMCPContext
    globals()["Tool"] = FastMCPTool
    globals()["BaseSearchTransform"] = FastMCPSearch
    return FastMCPSearch, FastMCPTool, FastMCPContext


def _tool_to_indexed(tool: Any) -> IndexedTool:
    schema = getattr(tool, "parameters", None) or {}
    if not isinstance(schema, dict):
        schema = {}
    read_only_hint, destructive_hint = annotation_hints(tool)
    return IndexedTool(
        server="fastmcp",
        name=str(tool.name),
        description=getattr(tool, "description", None),
        input_schema=schema,
        title=getattr(tool, "title", None),
        read_only_hint=read_only_hint,
        destructive_hint=destructive_hint,
    )


_REQUIRE_SEARCH_INSTRUCTIONS = (
    "Search-first mode is required. Call search_tools with a keyword query or a server name "
    "and read the exact tool name and input schema before calling call_tool. "
    "An empty search_tools() only lists servers and does not authorize a call."
)


def _fastmcp_server_name(ctx: Any) -> str:
    server = getattr(ctx, "fastmcp", None)
    name = getattr(server, "name", None)
    return str(name) if name else "fastmcp"


def _catalog_text(server_name: str, count: int) -> str:
    noun = "tool" if count == 1 else "tools"
    return (
        "Wrapped servers:\n"
        f"- {server_name} ({count} {noun})\n"
        'Filter with server="<name>" or search with keywords. '
        "An empty search lists servers only and does not reveal tool names or schemas."
    )


def _undiscovered_fastmcp_message(tool_name: str) -> str:
    return (
        f"Tool {tool_name!r} has not been discovered in this session. "
        "Run search_tools first with a keyword query or a server name to inspect the exact "
        "tool name and input schema before calling call_tool. "
        f"For example: search_tools(query={tool_name!r}). "
        "An empty search_tools() only lists servers and does not authorize a call."
    )


def _append_require_search_instructions(mcp: Any) -> None:
    note = _REQUIRE_SEARCH_INSTRUCTIONS
    current = getattr(mcp, "instructions", None) or ""
    if note in str(current):
        return
    updated = f"{str(current).rstrip()}\n\n{note}" if str(current).strip() else note
    try:
        mcp.instructions = updated
    except AttributeError:
        return


def _compact_results(tools: Sequence[Any]) -> str:
    lines = []
    for tool in tools:
        indexed = _tool_to_indexed(tool)
        sig = compact_signature(indexed.input_schema)
        summary = one_line_summary(indexed.description)
        head = f"{indexed.name}({sig})" if sig else f"{indexed.name}()"
        lines.append(f"{head} — {summary}" if summary else head)
    return "\n".join(lines) if lines else "No matching tools."


class McptidySearchTransform:
    """Factory wrapper so importing this module does not require FastMCP."""


def _build_transform_class():
    BaseSearchTransform, Tool, Context = _require_fastmcp()

    class McptidySearchTransformImpl(BaseSearchTransform):
        """Hybrid potion-base-4M + BM25 search with compact result lines."""

        def __init__(
            self,
            *,
            max_results: int = 5,
            always_visible: list[str] | None = None,
            search_tool_name: str = "search_tools",
            call_tool_name: str = "call_tool",
            mode: str = "hybrid",
            embedder: Any = None,
            synonyms: dict[str, list[str]] | None = None,
            require_search: bool = True,
            monitor: bool = True,
            monitor_no_query: bool = False,
        ) -> None:
            super().__init__(
                max_results=max_results,
                always_visible=always_visible,
                search_tool_name=search_tool_name,
                call_tool_name=call_tool_name,
                search_result_serializer=_compact_results,
            )
            self._mode = mode if mode in {"bm25", "hybrid"} else "hybrid"
            self._engine = SearchEngine(synonyms=synonyms, embedder=embedder, mode=self._mode)
            self._by_name: dict[str, Any] = {}
            self._require_search = require_search
            self._discovered: set[str] = set()
            self._monitor = UsageMonitor(
                enabled=bool(monitor or monitor_no_query),
                store_query=not bool(monitor_no_query),
                source="fastmcp",
            )
            self._monitor_ready = False

        def _make_search_tool(self) -> Any:
            transform = self

            async def search_tools(
                query: Annotated[str, "Natural language query to search for tools"] = "",
                limit: Annotated[int, "Maximum matches to return"] = 5,
                server: Annotated[
                    str | None, "Server name. On one FastMCP server, that server's name"
                ] = None,
                ctx: Context = None,  # type: ignore[assignment]
            ) -> str:
                """Search for tools. An empty query lists the server without tool schemas."""
                started = time.perf_counter()
                query_text = query.strip() if isinstance(query, str) else ""
                server_name = server.strip() if isinstance(server, str) and server.strip() else None
                server_label = _fastmcp_server_name(ctx)
                kind = "query"
                result_count = 0
                try:
                    catalog = await transform.get_tool_catalog(ctx)
                    if not transform._monitor_ready:
                        transform._monitor.configure_runtime(
                            require_search=transform._require_search, servers=[server_label]
                        )
                        transform._monitor.connection(server_label, "connected", 0, len(catalog))
                        transform._monitor_ready = True
                    if not query_text and server_name is None:
                        kind = "catalog"
                        result_count = 1
                        return _catalog_text(server_label, len(catalog))
                    if server_name is not None and server_name != server_label:
                        kind = "list_server"
                        return (
                            f"Unknown server {server_name!r}. Wrapped servers: {server_label}. "
                            "Pass that server name or a keyword query to inspect tools."
                        )
                    hidden = [tool for tool in catalog if tool.name not in transform._always_visible]
                    if query_text:
                        results = list(await transform._search(hidden, query_text, limit=limit))
                    else:
                        kind = "list_server"
                        cap = max(1, min(int(limit), 25))
                        results = list(hidden)[:cap]
                    result_count = len(results)
                    transform._remember(results)
                    return _compact_results(results)
                finally:
                    transform._monitor.search(
                        query=query_text,
                        server=server_name,
                        result_count=result_count,
                        latency_ms=elapsed_ms(started),
                        kind=kind,
                    )

            return Tool.from_function(fn=search_tools, name=self._search_tool_name)

        def _make_call_tool(self) -> Any:
            transform = self

            async def call_tool(
                tool_name: Annotated[str, "The name of the tool to call"],
                arguments: Annotated[dict[str, Any] | None, "Flat arguments for the tool"] = None,
                ctx: Context = None,  # type: ignore[assignment]
            ) -> Any:
                """Call a tool by name with a flat arguments object."""
                from fastmcp.exceptions import NotFoundError

                started = time.perf_counter()
                outcome = "success"
                access = "unknown"
                text = ""
                discovered = tool_name in transform._discovered or tool_name in transform._always_visible
                try:
                    if isinstance(arguments, str):
                        try:
                            arguments = json.loads(arguments)
                        except json.JSONDecodeError:
                            outcome = "invalid_arguments"
                            text = "arguments must be a JSON object, not a raw string"
                            return text
                    catalog = await transform.get_tool_catalog(ctx)
                    matched = next((tool for tool in catalog if tool.name == tool_name), None)
                    indexed = _tool_to_indexed(matched) if matched is not None else None
                    if indexed is not None:
                        access = classify_access(indexed.read_only_hint, indexed.destructive_hint)
                    if tool_name in {transform._call_tool_name, transform._search_tool_name}:
                        outcome = "unknown_tool"
                        raise ValueError(
                            f"{tool_name!r} is a synthetic search tool and cannot be called via call_tool"
                        )
                    if matched is None:
                        outcome = "unknown_tool"
                        raise NotFoundError(f"Unknown tool: {tool_name!r}")
                    if (
                        transform._require_search
                        and tool_name not in transform._always_visible
                        and tool_name not in transform._discovered
                    ):
                        outcome = "blocked_require_search"
                        text = _undiscovered_fastmcp_message(tool_name)
                        return text
                    errors = validate_arguments(indexed.input_schema if indexed is not None else None, arguments)
                    if errors:
                        outcome = "invalid_arguments"
                        schema = indexed.input_schema if indexed is not None else None
                        text = format_schema_hint(tool_name, schema, errors)
                        return text
                    try:
                        result = await ctx.fastmcp.call_tool(tool_name, arguments)
                    except Exception:
                        outcome = "upstream_error"
                        raise
                    text = result if isinstance(result, str) else str(result)
                    return result
                finally:
                    transform._monitor.call(
                        tool_name=tool_name,
                        server=_fastmcp_server_name(ctx),
                        tool=tool_name,
                        outcome=outcome,
                        access=access,
                        latency_ms=elapsed_ms(started),
                        result_tokens=result_token_count(text) if text else 0,
                        discovered_via_search=discovered,
                    )

            return Tool.from_function(fn=call_tool, name=self._call_tool_name)

        async def _search(self, tools: Sequence[Any], query: str, limit: int | None = None) -> Sequence[Any]:
            indexed = [_tool_to_indexed(tool) for tool in tools]
            self._by_name = {tool.name: tool for tool in tools}
            self._engine.build(indexed)
            cap = limit or self._max_results
            matches = await self._engine.search(query, limit=cap)
            return [self._by_name[item.name] for item in matches if item.name in self._by_name]

        def _remember(self, tools: Sequence[Any]) -> None:
            for tool in tools:
                name = getattr(tool, "name", None)
                if isinstance(name, str) and name:
                    self._discovered.add(name)

    return McptidySearchTransformImpl


def enable_mcptidy(mcp: Any, **options: Any) -> Any:
    """Add mcptidy search/call transforms to a FastMCP 4.x server.

    Composes with ``fastmcp-apikey-oauth`` because authentication stays on
    ``FastMCP(auth=...)`` and discovery stays on this transform. There is no
    import or runtime dependency on ``fastmcp-apikey-oauth``.

    ``require_search`` defaults to on: ``call_tool`` is rejected until
    ``search_tools`` has returned that tool, and the requirement is appended to
    the server instructions. Pass ``require_search=False`` to opt out. Tools
    passed in ``always_visible`` stay callable without a search.

    ``monitor`` defaults to on and appends local usage events under
    ``~/.mcptidy/usage/``. Pass ``monitor=False`` to opt out.
    ``monitor_no_query=True`` keeps monitoring on and omits search query text.

    Search defaults to hybrid ranking with the bundled potion-base-4M model.
    Pass ``mode="bm25"`` to opt out. If the model or runtime is unavailable,
    search falls back to BM25.
    """

    require_search = bool(options.get("require_search", True))
    transform_cls = _build_transform_class()
    transform = transform_cls(**options)
    mcp.add_transform(transform)
    if require_search:
        _append_require_search_instructions(mcp)
    return transform
