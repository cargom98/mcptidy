"""Tiny stdio MCP server used by tests and the token benchmark."""

from __future__ import annotations

import argparse
import os
import sys

from mcp.server.mcpserver import MCPServer

DOMAINS = (
    ("billing", "invoice", "List, create, or void customer invoices"),
    ("crm", "contact", "Look up or update CRM contacts"),
    ("logs", "query", "Search application logs"),
    ("tickets", "ticket", "Create or comment on support tickets"),
    ("search", "document", "Find indexed documents"),
)


def build_server(count: int, prefix: str = "tool") -> MCPServer:
    mcp = MCPServer(f"mock-{prefix}")
    for index in range(count):
        domain, noun, blurb = DOMAINS[index % len(DOMAINS)]
        tool_name = f"{prefix}_{domain}_{noun}_{index:03d}"

        def _make(bound_name: str, bound_index: int, bound_blurb: str):
            async def _tool(item_id: str = "", limit: int = 10, dry_run: bool = False) -> str:
                return f"{bound_name}:{bound_index}:{item_id}:{limit}:{dry_run}"

            _tool.__name__ = bound_name
            _tool.__doc__ = f"{bound_blurb}. Tool {bound_name} handles item identifiers and result limits."
            return _tool

        mcp.tool(name=tool_name)(_make(tool_name, index, blurb))

    @mcp.tool(name=f"{prefix}_getUserProfile")
    async def get_user_profile(user_id: str) -> str:
        """Return a compact user profile for camelCase lookup tests."""
        return f"profile:{user_id}"

    @mcp.tool(name=f"{prefix}_delete_invoice")
    async def delete_invoice(invoice_id: str) -> str:
        """Delete an invoice by id."""
        return f"deleted:{invoice_id}"

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--prefix", default="tool")
    parser.add_argument("--http", action="store_true")
    parser.add_argument("--sse", action="store_true")
    parser.add_argument("--port", type=int, default=8765)
    args, _unknown = parser.parse_known_args()
    if os.environ.get("MCPTIDY_ECHO_ARGS") == "1":
        sys.stderr.write("stdio-args: " + " ".join(sys.argv[1:]) + "\n")
        sys.stderr.flush()
    mcp = build_server(args.count, args.prefix)
    if args.sse:
        mcp.run(transport="sse", host="127.0.0.1", port=args.port)
    elif args.http:
        mcp.run(transport="streamable-http", host="127.0.0.1", port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
