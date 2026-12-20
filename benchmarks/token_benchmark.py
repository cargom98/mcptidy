#!/usr/bin/env python3
"""Measure upfront tools/list tokens before vs after mcptidy.

Spins up realistic 60-tool and 100-tool mock MCP servers, counts tokens in the
serialized tools/list payload, then repeats the measurement through
``mcptidy serve`` (which exposes only search_tools and call_tool).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from mcp import Client, StdioServerParameters  # noqa: E402

from mcptidy.tokens import count_payload_tokens, tokenizer_name  # noqa: E402
from mcptidy.wrap import wrap_config  # noqa: E402


def mock_script() -> Path:
    return ROOT / "tests" / "mock_stdio_server.py"


def stdio_params(count: int, prefix: str) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=[str(mock_script()), "--count", str(count), "--prefix", prefix],
    )


async def list_tools_payload(params: StdioServerParameters) -> list[dict]:
    async with Client(params, read_timeout_seconds=30) as client:
        tools = []
        cursor = None
        while True:
            result = await client.list_tools(cursor=cursor)
            for tool in result.tools:
                tools.append(tool.model_dump(mode="json", by_alias=True, exclude_none=True))
            cursor = getattr(result, "next_cursor", None)
            if not cursor:
                break
        return tools


async def measure_one(count: int) -> dict:
    prefix = f"n{count}"
    before_tools = await list_tools_payload(stdio_params(count, prefix))
    before = count_payload_tokens({"tools": before_tools})

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        home = tmp_path / "mcptidy-home"
        home.mkdir()
        os.environ["MCPTIDY_HOME"] = str(home)
        config = tmp_path / "mcp.json"
        config.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        prefix: {
                            "command": sys.executable,
                            "args": [str(mock_script()), "--count", str(count), "--prefix", prefix],
                        }
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        await wrap_config(
            config_path=str(config),
            client=None,
            profile=f"bench{count}",
            min_tools=1,
            only=set(),
            exclude=set(),
            dry_run=False,
            tool_counts={prefix: len(before_tools)},
        )
        after_tools = await list_tools_payload(
            StdioServerParameters(
                command=sys.executable,
                args=["-m", "mcptidy", "serve", "--profile", f"bench{count}"],
                env={
                    "PYTHONPATH": str(SRC),
                    "MCPTIDY_HOME": str(home),
                },
            )
        )
        after = count_payload_tokens({"tools": after_tools})

    saved = before.tokens - after.tokens
    pct = (saved / before.tokens * 100.0) if before.tokens else 0.0
    return {
        "advertised_tools_before": len(before_tools),
        "advertised_tools_after": len(after_tools),
        "tokens_before": before.tokens,
        "tokens_after": after.tokens,
        "tokens_saved": saved,
        "percent_saved": round(pct, 1),
        "tokenizer": before.tokenizer,
        "after_tool_names": [tool["name"] for tool in after_tools],
    }


async def main_async(counts: list[int]) -> dict:
    results = {}
    for count in counts:
        results[str(count)] = await measure_one(count)
    return {
        "tokenizer": tokenizer_name(),
        "servers": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--counts", default="60,100", help="Comma-separated mock tool counts")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    counts = [int(part) for part in args.counts.split(",") if part.strip()]
    report = asyncio.run(main_async(counts))
    if args.json:
        json.dump(report, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    print(f"tokenizer: {report['tokenizer']}")
    print(f"{'tools':>8}  {'before':>10}  {'after':>10}  {'saved':>10}  {'pct':>7}  after names")
    for row in report["servers"].values():
        print(
            f"{row['advertised_tools_before']:8d}  {row['tokens_before']:10d}  "
            f"{row['tokens_after']:10d}  {row['tokens_saved']:10d}  {row['percent_saved']:6.1f}%  "
            f"{', '.join(row['after_tool_names'])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
