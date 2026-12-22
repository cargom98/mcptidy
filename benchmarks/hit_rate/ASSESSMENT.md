# search_tools ranking assessment

Measured on the frozen hit-rate set in this directory. Headline numbers are the
**realistic catalogs** (`real73` + `real98`, 98 queries). Mock catalogs are
reported briefly; they are too easy to judge ranking.

Baseline is mcptidy v0.2.0 at commit `a12f2cd`, reproduced before any ranker
change: realistic top-1 / top-5 = **55.1% / 82.7%** (54/98 and 81/98).

Reproduce:

```bash
python benchmarks/hit_rate/harness.py
python benchmarks/hit_rate/assess.py
```

Each query type has only 14 to 18 realistic queries. A one-query change is
about 6–7 percentage points, so single-query swings are likely noise. Two or
more queries is a more reliable signal.

Default search mode stays **BM25**. Hybrid with the built-in hashing embedder
was slightly worse than BM25 on this set in the original v0.2.0 measurement
(54.1% / 84.7%), and this change does not add a semantic embedder.

## What shipped

Three ranking changes, all on by default:

1. **Typo blend.** Near-miss matches against the tool name and title are scored
   for every tool and added to the BM25 score. The old fuzzy path only ran when
   BM25 returned fewer than `limit` hits, so a typo such as `dlete file` never
   reached `filesystem/delete_file` once other tools matched the word `file`.
   The blend uses a name-token typo score. The previous fuzzy score treated an
   exact common word such as `file` as a near-perfect match for every tool that
   mentioned it.
2. **Synonyms.** Seed values such as `destroy` and `new` now expand back to
   their keys. Common words `folder`, `picture`, and `webpage` were added, plus
   `duplicate`/`copy`, `erase`/`delete`, and `rename`/`move`. Reverse edges onto
   `search`, `read`, and `index` were left out: a fully merged `search`↔`list`
   map pulled unrelated list tools into search queries.
3. **Name boost 0.5.** BM25 over the tool name and title is normalized and
   added at weight 0.5, matching the earlier experiment. Weight 1.0 had hurt
   paraphrases.

## Realistic catalogs (98 queries)

| System | Top-1 | Top-5 | Top-10 | MRR@10 |
| --- | ---: | ---: | ---: | ---: |
| baseline v0.2.0 | 55.1% (54) | 82.7% (81) | 92.9% (91) | 0.665 |
| typo blend alone | 64.3% (63) | 87.8% (86) | 93.9% (92) | 0.748 |
| synonyms alone | 57.1% (56) | 85.7% (84) | 93.9% (92) | 0.691 |
| name boost 0.5 alone | 60.2% (59) | 83.7% (82) | 94.9% (93) | 0.710 |
| **all three combined** | **74.5% (73)** | **90.8% (89)** | **95.9% (94)** | **0.814** |

Each change alone improves top-1. Combined top-1 rises by 19 queries and top-5
by 8 queries versus v0.2.0.

## Per query type, realistic catalogs

Cells are top-1 / top-5 / MRR@10.

| System | exact_name (n=18) | paraphrase (n=18) | synonym_outside_map (n=15) | typo (n=15) | description_match (n=18) | ambiguous (n=14) |
| --- | --- | --- | --- | --- | --- | --- |
| baseline v0.2.0 | 67/94/0.78 | 39/78/0.55 | 27/67/0.43 | 47/80/0.60 | 78/89/0.82 | 71/86/0.78 |
| typo blend alone | 72/100/0.86 | 44/78/0.58 | 27/67/0.43 | 73/93/0.84 | 78/89/0.82 | 93/100/0.96 |
| synonyms alone | 67/94/0.78 | 44/83/0.60 | 40/80/0.56 | 47/80/0.60 | 72/89/0.80 | 71/86/0.80 |
| name boost alone | 78/100/0.87 | 50/72/0.62 | 33/60/0.49 | 60/87/0.70 | 61/89/0.73 | 79/93/0.84 |
| combined | 94/100/0.96 | 67/89/0.74 | 47/73/0.61 | 87/93/0.90 | 67/89/0.76 | 86/100/0.92 |

Notes by type:

- **Typo blend** is the change that moves typo queries (7→11 top-1 alone).
- **Synonyms** mainly move `synonym_outside_map` (4→6 top-1, 10→12 top-5) and
  paraphrases such as `make a new folder`.
- **Name boost** helps exact names and hurts description-only matches, as
  expected. Alone it also drops paraphrase top-5 from 78% to 72% (14→13
  queries), which is a one-query move and likely noise, but it is the same
  direction as the earlier 1.0 experiment.
- **Combined** description-match top-1 falls from 78% to 67% (14→12). Top-5
  stays 89%. That is the main ranking tradeoff of the name boost.

## Mock catalogs (40 queries)

| System | Top-1 | Top-5 | Top-10 | MRR@10 |
| --- | ---: | ---: | ---: | ---: |
| baseline v0.2.0 | 97.5% | 100% | 100% | 0.988 |
| typo blend alone | 97.5% | 100% | 100% | 0.988 |
| synonyms alone | 97.5% | 100% | 100% | 0.988 |
| name boost alone | 100% | 100% | 100% | 1.000 |
| combined | 100% | 100% | 100% | 1.000 |

The mock set stays saturated. It is not used as the headline.

## Combined vs baseline: regressions

Queries the baseline got right and the combined ranker gets wrong.

**Lost top-1, still in top-5**

| Type | Query | Baseline rank | New rank | New first hit |
| --- | --- | ---: | ---: | --- |
| description_match | count of added and deleted lines per file | 1 | 3 | filesystem/read_file |
| description_match | copy a repo to my account | 1 | 2 | filesystem/copy_file |
| exact_name | list tabs | 1 | 3 | github/list_commits |

**Lost top-5**

| Type | Query | Baseline rank | New rank | New first hit |
| --- | --- | ---: | ---: | --- |
| paraphrase | retrieve details about a stored entity | 5 | not in top 10 | github/get_issue |
| synonym_outside_map | check out a different branch | 5 | 9 | filesystem/move_file |
| synonym_outside_map | raise a bug report in the repository | 4 | 6 | github/create_repository |
| synonym_outside_map | combine my feature branch into main locally | 5 | 6 | git/git_diff |
| typo | chekcout branch | 3 | 7 | git/git_branch |

The three top-1 losses stay inside the default top-5. `copy a repo to my
account` now prefers `filesystem/copy_file` because the name boost rewards the
word `copy`. `list tabs` still returns `playwright/browser_tabs` third.

Four of the five top-5 losses were already rank 4 or 5 on the baseline, so they
were one position from falling out. `retrieve details about a stored entity`
and `check out a different branch` are the clearer misses: the expected tools
leave the top 10 or sit at rank 9. `chekcout branch` is a real typo regression
(rank 3→7); the typo blend prefers `branch` name matches over `git_checkout`.

These regressions are smaller than the gains. Combined ranking recovered 13
queries into the top 5 that the baseline missed, including `dlete file`,
`make a new folder`, `capture a picture of the page`, and `wirte file`.

## Recommendation

Ship the combined change. On the realistic catalogs it lifts top-1 from 55.1%
to 74.5% and top-5 from 82.7% to 90.8%, with MRR@10 from 0.665 to 0.814. Each
piece helps on its own. The remaining misses are mostly paraphrases and
synonyms that BM25 still cannot see, which is outside this change's scope.
Keep the default mode at BM25.
