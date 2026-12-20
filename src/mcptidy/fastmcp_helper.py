"""Optional FastMCP 4.x helper. FastMCP is imported only when this module is used."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any

from mcptidy.catalog import IndexedTool, compact_signature, one_line_summary
from mcptidy.search import SearchEngine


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
    return IndexedTool(
        server="fastmcp",
        name=str(tool.name),
        description=getattr(tool, "description", None),
        input_schema=schema,
        title=getattr(tool, "title", None),
    )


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
        """BM25 + fuzzy (+ optional hybrid) search with compact result lines."""

        def __init__(
            self,
            *,
            max_results: int = 5,
            always_visible: list[str] | None = None,
            search_tool_name: str = "search_tools",
            call_tool_name: str = "call_tool",
            mode: str = "bm25",
            embedder: Any = None,
            synonyms: dict[str, list[str]] | None = None,
        ) -> None:
            super().__init__(
                max_results=max_results,
                always_visible=always_visible,
                search_tool_name=search_tool_name,
                call_tool_name=call_tool_name,
                search_result_serializer=_compact_results,
            )
            self._mode = mode
            self._engine = SearchEngine(synonyms=synonyms, embedder=embedder, mode=mode)
            self._by_name: dict[str, Any] = {}

        def _make_search_tool(self) -> Any:
            transform = self

            async def search_tools(
                query: Annotated[str, "Natural language query to search for tools"],
                limit: Annotated[int, "Maximum matches to return"] = 5,
                server: Annotated[str | None, "Unused on a single FastMCP server"] = None,
                ctx: Context = None,  # type: ignore[assignment]
            ) -> str:
                """Search for tools. Returns compact one-line matches."""
                hidden = await transform._get_visible_tools(ctx)
                results = await transform._search(hidden, query, limit=limit)
                return _compact_results(results)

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

                if tool_name in {transform._call_tool_name, transform._search_tool_name}:
                    raise ValueError(
                        f"{tool_name!r} is a synthetic search tool and cannot be called via call_tool"
                    )
                if not any(tool.name == tool_name for tool in await transform.get_tool_catalog(ctx)):
                    raise NotFoundError(f"Unknown tool: {tool_name!r}")
                return await ctx.fastmcp.call_tool(tool_name, arguments)

            return Tool.from_function(fn=call_tool, name=self._call_tool_name)

        async def _search(self, tools: Sequence[Any], query: str, limit: int | None = None) -> Sequence[Any]:
            indexed = [_tool_to_indexed(tool) for tool in tools]
            self._by_name = {tool.name: tool for tool in tools}
            self._engine.build(indexed)
            cap = limit or self._max_results
            matches = await self._engine.search(query, limit=cap)
            return [self._by_name[item.name] for item in matches if item.name in self._by_name]

    return McptidySearchTransformImpl


def enable_mcptidy(mcp: Any, **options: Any) -> Any:
    """Add mcptidy search/call transforms to a FastMCP 4.x server.

    Composes with ``fastmcp-apikey-oauth`` because authentication stays on
    ``FastMCP(auth=...)`` and discovery stays on this transform. There is no
    import or runtime dependency on ``fastmcp-apikey-oauth``.
    """

    transform_cls = _build_transform_class()
    transform = transform_cls(**options)
    mcp.add_transform(transform)
    return transform
