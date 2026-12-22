#!/usr/bin/env python3
"""Ablation runner for the search ranking changes.

Compares the shipped ranker with each ranking change alone. The v0.2.0
baseline is loaded from ``baseline_v020.json``, which was recorded on
commit a12f2cd before the ranker changed.

Usage:
    python benchmarks/hit_rate/assess.py
    python benchmarks/hit_rate/assess.py --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from harness import evaluate as evaluate_engine  # noqa: E402
from harness import format_pct, load_queries, metrics, summarize  # noqa: E402

from mcptidy.search import LEGACY_SYNONYMS, SearchEngine  # noqa: E402

QUERY_TYPES = (
    "exact_name",
    "paraphrase",
    "synonym_outside_map",
    "typo",
    "description_match",
    "ambiguous",
)


def load_baseline() -> list[dict]:
    return json.loads((HERE / "baseline_v020.json").read_text(encoding="utf-8"))


def variant_engine(name: str) -> SearchEngine:
    if name == "typo_blend":
        return SearchEngine(mode="bm25", synonyms=LEGACY_SYNONYMS, name_boost=0.0, fuzzy_blend=0.5)
    if name == "synonyms":
        return SearchEngine(mode="bm25", name_boost=0.0, fuzzy_blend=0.0)
    if name == "name_boost":
        return SearchEngine(mode="bm25", synonyms=LEGACY_SYNONYMS, name_boost=0.5, fuzzy_blend=0.0)
    if name == "combined":
        return SearchEngine(mode="bm25")
    raise ValueError(name)


def regressions(baseline: list[dict], current: list[dict]) -> dict:
    base = {(row["catalog"], row["query"]): row for row in baseline}
    top1_lost = []
    top5_lost = []
    top1_gained = []
    top5_gained = []
    for row in current:
        prev = base[(row["catalog"], row["query"])]
        item = {
            "catalog": row["catalog"],
            "type": row["type"],
            "query": row["query"],
            "baseline_rank": prev["rank"],
            "new_rank": row["rank"],
            "new_top5": row["ranked"][:5],
        }
        if prev["rank"] == 1 and row["rank"] != 1:
            top1_lost.append(item)
        if prev["rank"] is not None and prev["rank"] <= 5 and (row["rank"] is None or row["rank"] > 5):
            top5_lost.append(item)
        if prev["rank"] != 1 and row["rank"] == 1:
            top1_gained.append(item)
        if (prev["rank"] is None or prev["rank"] > 5) and row["rank"] is not None and row["rank"] <= 5:
            top5_gained.append(item)
    return {
        "top1_lost": top1_lost,
        "top5_lost": top5_lost,
        "top1_gained": top1_gained,
        "top5_gained": top5_gained,
    }


def print_table(systems: dict[str, dict]) -> None:
    print(f"{'system':16} {'group':12} {'n':>3} {'top-1':>7} {'top-5':>7} {'top-10':>7} {'MRR@10':>7}")
    for name, summary in systems.items():
        for group in ("realistic", "mock"):
            row = summary[group]
            print(
                f"{name:16} {group:12} {row['n']:3d} {format_pct(row['top1']):>7} "
                f"{format_pct(row['top5']):>7} {format_pct(row['top10']):>7} {row['mrr']:7.3f}"
            )
    print()
    print("realistic per query type (top-1 / top-5 / MRR)")
    header = f"{'system':16}" + "".join(f" {query_type[:12]:>16}" for query_type in QUERY_TYPES)
    print(header)
    for name, summary in systems.items():
        cells = []
        for query_type in QUERY_TYPES:
            row = summary["by_type_realistic"][query_type]
            cells.append(f"{row['top1']*100:3.0f}/{row['top5']*100:3.0f}/{row['mrr']:.2f}")
        print(f"{name:16}" + "".join(f" {cell:>16}" for cell in cells))


async def main_async() -> dict:
    baseline_rows = load_baseline()
    systems_rows = {"baseline_v020": baseline_rows}
    systems = {"baseline_v020": summarize(baseline_rows)}
    for name in ("typo_blend", "synonyms", "name_boost", "combined"):
        rows, summary = await evaluate_engine(variant_engine(name))
        systems_rows[name] = rows
        systems[name] = summary
    realistic_base = [row for row in baseline_rows if row["catalog"].startswith("real")]
    realistic_new = [row for row in systems_rows["combined"] if row["catalog"].startswith("real")]
    return {
        "systems": systems,
        "regressions_realistic": regressions(realistic_base, realistic_new),
        "query_count": len(load_queries()),
        "baseline_realistic": metrics(realistic_base),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    report = asyncio.run(main_async())
    if args.json:
        json.dump(report, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    print_table(report["systems"])
    lost = report["regressions_realistic"]
    print()
    print(f"combined vs baseline: top-1 lost {len(lost['top1_lost'])}, top-5 lost {len(lost['top5_lost'])}")
    for item in lost["top5_lost"]:
        print(f"  top-5 lost  {item['type']:20} {item['query']!r}  {item['baseline_rank']} -> {item['new_rank']}")
    for item in lost["top1_lost"]:
        print(f"  top-1 lost  {item['type']:20} {item['query']!r}  {item['baseline_rank']} -> {item['new_rank']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
