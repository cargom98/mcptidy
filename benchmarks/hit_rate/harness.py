#!/usr/bin/env python3
"""Hit-rate harness for mcptidy search_tools ranking.

Loads the frozen catalogs and labeled queries next to this file, runs
``SearchEngine.search(..., limit=10)``, and prints deterministic ranking
metrics. The headline numbers are the realistic catalogs (real73 + real98).

Usage:
    python benchmarks/hit_rate/harness.py
    python benchmarks/hit_rate/harness.py --mode bm25
    python benchmarks/hit_rate/harness.py --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from mcptidy.catalog import IndexedTool  # noqa: E402
from mcptidy.search import SearchEngine  # noqa: E402

HERE = Path(__file__).resolve().parent
TOPK = 10
QUERY_TYPES = (
    "exact_name",
    "paraphrase",
    "synonym_outside_map",
    "typo",
    "description_match",
    "ambiguous",
)


def load_catalog(name: str) -> list[IndexedTool]:
    raw = json.loads((HERE / "catalogs" / f"{name}.json").read_text(encoding="utf-8"))
    return [
        IndexedTool(
            server=item["server"],
            name=item["name"],
            description=item["description"],
            input_schema=item["input_schema"],
            title=item.get("title"),
        )
        for item in raw
    ]


def load_queries() -> list[dict]:
    return json.loads((HERE / "queries.json").read_text(encoding="utf-8"))


def resolve_expected(exp: object, tools: list[IndexedTool]) -> list[set[str]]:
    qualified = [tool.qualified_name for tool in tools]
    if isinstance(exp, dict):
        if "family" in exp:
            family = str(exp["family"])
            return [{name for name in qualified if ("_" + family + "_") in name}]
        accepted: set[str] = set()
        for item in exp["any_of"]:
            accepted |= resolve_expected(item, tools)[0]
        return [accepted]
    return [set(exp)]  # type: ignore[arg-type]


def first_hit_rank(ranked: list[str], accepted: list[set[str]]) -> int | None:
    for rank, name in enumerate(ranked, start=1):
        if any(name in group for group in accepted):
            return rank
    return None


def metrics(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {"n": 0}
    top1 = sum(1 for row in rows if row["rank"] == 1)
    top5 = sum(1 for row in rows if row["rank"] is not None and row["rank"] <= 5)
    top10 = sum(1 for row in rows if row["rank"] is not None and row["rank"] <= 10)
    mrr = sum((1.0 / row["rank"]) if row["rank"] else 0.0 for row in rows) / n
    return {
        "n": n,
        "top1": round(top1 / n, 3),
        "top5": round(top5 / n, 3),
        "top10": round(top10 / n, 3),
        "mrr": round(mrr, 3),
        "top1_count": top1,
        "top5_count": top5,
        "top10_count": top10,
    }


def format_pct(value: float) -> str:
    return f"{value * 100:.1f}%"


async def run_engine(engine: SearchEngine, tools: list[IndexedTool], queries: list[dict]) -> list[dict]:
    engine.build(tools)
    rows = []
    for query in queries:
        hits = await engine.search(query["query"], limit=TOPK)
        ranked = [tool.qualified_name for tool in hits]
        accepted = resolve_expected(query["expected"], tools)
        expected: set[str] = set()
        for group in accepted:
            expected |= group
        rows.append(
            {
                "catalog": query["catalog"],
                "query": query["query"],
                "type": query["type"],
                "expected": sorted(expected),
                "ranked": ranked,
                "rank": first_hit_rank(ranked, accepted),
            }
        )
    return rows


def summarize(rows: list[dict]) -> dict:
    realistic = [row for row in rows if str(row["catalog"]).startswith("real")]
    mock = [row for row in rows if str(row["catalog"]).startswith("mock")]
    by_type = {
        query_type: metrics([row for row in realistic if row["type"] == query_type]) for query_type in QUERY_TYPES
    }
    catalogs = {}
    by_catalog: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_catalog[row["catalog"]].append(row)
    for name, catalog_rows in by_catalog.items():
        catalogs[name] = metrics(catalog_rows)
    return {
        "realistic": metrics(realistic),
        "mock": metrics(mock),
        "all": metrics(rows),
        "catalogs": catalogs,
        "by_type_realistic": by_type,
    }


def print_summary(summary: dict) -> None:
    realistic = summary["realistic"]
    mock = summary["mock"]
    print("headline: realistic catalogs (real73 + real98)")
    print(
        f"  n={realistic['n']}  top-1 {format_pct(realistic['top1'])}  "
        f"top-5 {format_pct(realistic['top5'])}  top-10 {format_pct(realistic['top10'])}  "
        f"MRR@10 {realistic['mrr']:.3f}"
    )
    print("mock catalogs (too easy; not the headline)")
    print(
        f"  n={mock['n']}  top-1 {format_pct(mock['top1'])}  "
        f"top-5 {format_pct(mock['top5'])}  top-10 {format_pct(mock['top10'])}  "
        f"MRR@10 {mock['mrr']:.3f}"
    )
    print("per query type, realistic:")
    for query_type, row in summary["by_type_realistic"].items():
        print(
            f"  {query_type:22} n={row['n']:2d}  "
            f"top-1 {format_pct(row['top1'])}  top-5 {format_pct(row['top5'])}  "
            f"MRR@10 {row['mrr']:.3f}"
        )


async def evaluate(engine: SearchEngine | None = None) -> tuple[list[dict], dict]:
    queries = load_queries()
    catalogs = {name: load_catalog(name) for name in ("real73", "real98", "mock62", "mock102")}
    by_catalog: dict[str, list[dict]] = defaultdict(list)
    for query in queries:
        by_catalog[query["catalog"]].append(query)
    rows: list[dict] = []
    for name, catalog_queries in by_catalog.items():
        current = engine if engine is not None else SearchEngine()
        rows.extend(await run_engine(current, catalogs[name], catalog_queries))
    return rows, summarize(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Write the summary as JSON")
    parser.add_argument("--mode", choices=("bm25", "hybrid"), default="hybrid", help="Search mode (default: hybrid)")
    args = parser.parse_args()
    engine = None if args.mode == "hybrid" else SearchEngine(mode="bm25")
    _rows, summary = asyncio.run(evaluate(engine))
    if args.json:
        json.dump(summary, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    print_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
