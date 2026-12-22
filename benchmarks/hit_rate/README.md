# search_tools hit-rate benchmark

This benchmark measures whether `search_tools` ranking returns the labeled tool
for a frozen query set. The **headline metric is the realistic catalogs**
(`real73` + `real98`, 98 queries). The mock catalogs are included for
completeness; BM25 already scores above 97% top-1 on them, so they are too easy
to judge ranking changes.

Labels were written from tool names, titles, and descriptions **before** any
search ran. A query counts as a hit at rank *k* if any acceptable tool is in
the top *k*. The harness calls `SearchEngine.search(query, limit=10)`. Top-5 is
what `search_tools` returns by default.

## Reproduce

From the repository root, with the package installed (`pip install -e .`):

```bash
python benchmarks/hit_rate/harness.py
python benchmarks/hit_rate/harness.py --mode bm25
python benchmarks/hit_rate/assess.py
```

`harness.py` scores the current default ranker (hybrid with the bundled
potion-base-4M model). Pass `--mode bm25` to score the lexical ranker.
`assess.py` compares BM25 ranking with the v0.2.0 baseline snapshot and with
each ranking change alone (typo blend, synonyms, name boost). Ranking is
deterministic: the same catalogs, queries, and code produce the same
top-1 / top-5 / top-10 / MRR@10.

v0.2.0 baseline on the realistic catalogs, confirmed on commit `a12f2cd`:

| top-1 | top-5 | top-10 | MRR@10 |
| ---: | ---: | ---: | ---: |
| 55.1% | 82.7% | 92.9% | 0.665 |

See [ASSESSMENT.md](ASSESSMENT.md) for the measured effect of the BM25 ranking
changes and of hybrid search with the bundled potion-base-4M model.

## Files

- `harness.py` — runs the current `SearchEngine` and prints metrics
- `assess.py` — ablation runner used for the assessment
- `queries.json` — 138 labeled queries (98 realistic, 40 mock)
- `catalogs/` — `real73`, `real98`, `mock62`, `mock102`
- `dump/` — raw `tools/list` payloads used to build the catalogs
- `build_catalogs.py` — rebuilds `catalogs/` from `dump/`
- `baseline_v020.json` — per-query ranks from mcptidy v0.2.0 (`a12f2cd`)

Realistic catalogs were built from live tool lists of public MCP servers:
filesystem, github, memory, fetch, git, time, sequential-thinking, and
(for `real98`) playwright. Mock catalogs come from the generated 60- and
100-tool benchmark servers.

Query types: `exact_name`, `paraphrase`, `synonym_outside_map`, `typo`,
`description_match`, `ambiguous`. Each realistic type has 14 to 18 queries, so
a one-query swing is about 6–7 percentage points and can be noise.

Token-count benchmarks in this repository stay on `tiktoken` / `o200k_base`.
This hit-rate harness does not count tokens.
