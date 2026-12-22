"""BM25 + identifier splitting + fuzzy matching, with hybrid RRF by default."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Protocol

from mcptidy.catalog import IndexedTool
from mcptidy.log import get_logger

log = get_logger("mcptidy.search")

_SPLIT = re.compile(r"[^A-Za-z0-9]+")
_CAMEL = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+")

# Directed seed map from earlier releases. Values that were not keys never expanded.
_SEED_SYNONYMS: dict[str, list[str]] = {
    "remove": ["delete", "destroy", "drop"],
    "delete": ["remove", "destroy", "drop"],
    "fetch": ["get", "retrieve", "read"],
    "get": ["fetch", "retrieve", "read"],
    "list": ["enumerate", "index", "search"],
    "create": ["add", "insert", "new"],
    "update": ["edit", "modify", "patch", "set"],
    "find": ["search", "query", "lookup"],
}

# Extra bidirectional groups for common tool-search wording.
_SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"folder", "directory"}),
    frozenset({"picture", "screenshot"}),
    frozenset({"webpage", "website", "url"}),
    frozenset({"copy", "duplicate"}),
    frozenset({"erase", "delete"}),
    frozenset({"rename", "move"}),
)

# Reverse edges onto these tokens caused unrelated tools to match in measurement
# (search↔list, read↔get). Keep the original forward expansions only.
_BLOCK_REVERSE = frozenset({"search", "read", "index"})

NAME_BOOST = 0.5
FUZZY_BLEND = 0.5
FUZZY_MIN = 0.62


def build_synonym_map(
    seed: dict[str, list[str]] | None = None,
    groups: Sequence[frozenset[str]] | None = None,
    block_reverse: frozenset[str] | None = None,
) -> dict[str, list[str]]:
    """Return a synonym map with reverse edges for seed values, plus extra groups."""

    seed = _SEED_SYNONYMS if seed is None else seed
    groups = _SYNONYM_GROUPS if groups is None else groups
    blocked = _BLOCK_REVERSE if block_reverse is None else block_reverse
    out: dict[str, list[str]] = {key: list(values) for key, values in seed.items()}
    for key, values in seed.items():
        for value in values:
            if value in blocked:
                continue
            bucket = out.setdefault(value, [])
            if key != value and key not in bucket:
                bucket.append(key)
    for group in groups:
        members = sorted(group)
        for term in members:
            bucket = out.setdefault(term, [])
            for other in members:
                if other != term and other not in bucket:
                    bucket.append(other)
    return out


DEFAULT_SYNONYMS: dict[str, list[str]] = build_synonym_map()
# v0.2.0 map, kept so the hit-rate ablation can score the previous synonym behavior.
LEGACY_SYNONYMS: dict[str, list[str]] = {key: list(values) for key, values in _SEED_SYNONYMS.items()}


class Embedder(Protocol):
    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


def split_identifier(value: str) -> list[str]:
    tokens: list[str] = []
    for part in _SPLIT.split(value):
        if not part:
            continue
        lowered = part.lower()
        tokens.append(lowered)
        camel_parts = [chunk.lower() for chunk in _CAMEL.findall(part) if chunk]
        if camel_parts and camel_parts != [lowered]:
            tokens.extend(camel_parts)
    return tokens


def tokenize(text: str, synonyms: dict[str, list[str]] | None = None) -> list[str]:
    raw_tokens = split_identifier(text)
    synonym_map = synonyms if synonyms is not None else DEFAULT_SYNONYMS
    expanded: list[str] = []
    seen: set[str] = set()
    for token in raw_tokens:
        if token not in seen:
            expanded.append(token)
            seen.add(token)
        for extra in synonym_map.get(token, []):
            extra_l = extra.lower()
            if extra_l not in seen:
                expanded.append(extra_l)
                seen.add(extra_l)
    return expanded


class BM25Index:
    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self._docs: list[list[str]] = []
        self._df: Counter[str] = Counter()
        self._avgdl = 0.0
        self._N = 0

    def build(self, documents: Sequence[str], synonyms: dict[str, list[str]] | None = None) -> None:
        self._docs = [tokenize(doc, synonyms) for doc in documents]
        self._N = len(self._docs)
        self._df = Counter()
        total_len = 0
        for doc in self._docs:
            total_len += len(doc)
            self._df.update(set(doc))
        self._avgdl = (total_len / self._N) if self._N else 0.0

    def score(self, query_tokens: Sequence[str], index: int) -> float:
        if not self._docs or index >= len(self._docs):
            return 0.0
        doc = self._docs[index]
        if not doc:
            return 0.0
        tf = Counter(doc)
        score = 0.0
        dl = len(doc)
        for term in query_tokens:
            if term not in tf:
                continue
            df = self._df.get(term, 0)
            idf = math.log(1 + (self._N - df + 0.5) / (df + 0.5))
            freq = tf[term]
            denom = freq + self.k1 * (1 - self.b + self.b * dl / (self._avgdl or 1.0))
            score += idf * (freq * (self.k1 + 1) / denom)
        return score

    def score_all(self, query: str, synonyms: dict[str, list[str]] | None = None) -> list[float]:
        tokens = tokenize(query, synonyms)
        if not tokens or not self._docs:
            return [0.0] * self._N
        return [self.score(tokens, i) for i in range(self._N)]

    def query(self, query: str, limit: int, synonyms: dict[str, list[str]] | None = None) -> list[tuple[int, float]]:
        scored = [(i, score) for i, score in enumerate(self.score_all(query, synonyms)) if score > 0]
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:limit]


def _damerau_leq(a: str, b: str, max_dist: int) -> int:
    """Damerau-Levenshtein distance, or max_dist+1 if farther / length gap is large."""

    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    prev2: list[int] | None = None
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i] + [0] * lb
        row_min = curr[0]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                curr[j] = min(curr[j], prev2[j - 2] + 1)
            row_min = min(row_min, curr[j])
        if row_min > max_dist:
            return max_dist + 1
        prev2, prev = prev, curr
    return prev[lb]


def _token_closeness(query_token: str, name_token: str) -> float:
    if query_token == name_token:
        return 1.0
    if min(len(query_token), len(name_token)) < 3:
        return 0.0
    if abs(len(query_token) - len(name_token)) > 2:
        return 0.0
    max_dist = 1 if max(len(query_token), len(name_token)) <= 5 else 2
    dist = _damerau_leq(query_token, name_token, max_dist)
    if dist <= max_dist:
        return 1.0 - dist / max(len(query_token), len(name_token))
    ratio = SequenceMatcher(None, query_token, name_token).ratio()
    return ratio if ratio >= 0.8 else 0.0


def _fuzzy_score(query: str, tool: IndexedTool) -> float:
    q = query.lower().strip()
    if not q:
        return 0.0
    candidates = [tool.name.lower(), tool.qualified_name.lower(), tool.server.lower()]
    candidates.extend(split_identifier(tool.name))
    best = 0.0
    for candidate in candidates:
        best = max(best, SequenceMatcher(None, q, candidate).ratio())
        if q in candidate or candidate in q:
            best = max(best, 0.86)
    # Token-level typo tolerance: "isue" vs "issue"
    q_tokens = split_identifier(query)
    name_tokens = split_identifier(tool.name + " " + (tool.description or ""))
    for qt in q_tokens:
        for nt in name_tokens:
            if abs(len(qt) - len(nt)) > 3:
                continue
            best = max(best, SequenceMatcher(None, qt, nt).ratio() * 0.95)
    return best


def _typo_name_score(query: str, tool: IndexedTool) -> float:
    """Score query tokens against the tool name/title, rewarding near-miss typos.

    Unlike ``_fuzzy_score``, an exact match on a common word such as ``file`` does
    not by itself produce a near-perfect score for every tool that mentions it.
    """

    q_tokens = [token for token in split_identifier(query) if len(token) >= 3]
    name_tokens = split_identifier((tool.name or "") + " " + (tool.title or ""))
    if not q_tokens or not name_tokens:
        return 0.0
    total = 0.0
    for qt in q_tokens:
        best = 0.0
        for nt in name_tokens:
            best = max(best, _token_closeness(qt, nt))
            if best >= 1.0:
                break
        total += best
    coverage = total / len(q_tokens)
    whole = SequenceMatcher(None, query.lower().strip(), tool.name.lower().replace("_", " ")).ratio()
    return max(coverage, whole)


def reciprocal_rank_fusion(rankings: Sequence[Sequence[str]], k: int = 60) -> list[str]:
    scores: dict[str, float] = defaultdict(float)
    for ranking in rankings:
        for rank, name in enumerate(ranking, start=1):
            scores[name] += 1.0 / (k + rank)
    return sorted(scores, key=lambda name: scores[name], reverse=True)


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _name_text(tool: IndexedTool) -> str:
    return tool.name + " " + (tool.title or "")


@dataclass
class SearchEngine:
    tools: list[IndexedTool] = field(default_factory=list)
    synonyms: dict[str, list[str]] | None = None
    embedder: Embedder | None = None
    mode: str = "hybrid"
    name_boost: float = NAME_BOOST
    fuzzy_blend: float = FUZZY_BLEND
    _index: BM25Index = field(default_factory=BM25Index)
    _name_index: BM25Index = field(default_factory=BM25Index)
    _vectors: list[list[float]] | None = None

    def build(self, tools: Sequence[IndexedTool]) -> None:
        self.tools = list(tools)
        self._index = BM25Index()
        self._index.build([tool.searchable_text() for tool in self.tools], self.synonyms)
        self._name_index = BM25Index()
        self._name_index.build([_name_text(tool) for tool in self.tools], self.synonyms)
        self._vectors = None

    def _ensure_embedder(self) -> None:
        if self.mode != "hybrid" or self.embedder is not None:
            return
        try:
            from mcptidy.embeddings import default_embedder

            self.embedder = default_embedder()
        except Exception as exc:
            log.warning("hybrid search unavailable (%s); falling back to BM25", exc)
            self.embedder = None
            self.mode = "bm25"

    async def ensure_vectors(self) -> None:
        if self.mode != "hybrid":
            return
        self._ensure_embedder()
        if self.embedder is None or self._vectors is not None:
            return
        try:
            self._vectors = await self.embedder.embed([tool.searchable_text() for tool in self.tools])
        except Exception as exc:
            log.warning("embedding backend failed (%s); falling back to BM25", exc)
            self._vectors = None
            self.mode = "bm25"

    def _lexical(self, query: str, limit: int, server: str | None) -> list[IndexedTool]:
        pool = [tool for tool in self.tools if server is None or tool.server == server]
        if not pool:
            return []
        index = self._index
        name_index = self._name_index
        if server is not None:
            index = BM25Index()
            index.build([tool.searchable_text() for tool in pool], self.synonyms)
            name_index = BM25Index()
            name_index.build([_name_text(tool) for tool in pool], self.synonyms)
        return self._rank_pool(query, limit, pool, index, name_index)

    def _rank_pool(
        self,
        query: str,
        limit: int,
        pool: Sequence[IndexedTool],
        index: BM25Index,
        name_index: BM25Index,
    ) -> list[IndexedTool]:
        bm25 = index.score_all(query, self.synonyms)
        bm_max = max(bm25, default=0.0) or 1.0
        name_scores = name_index.score_all(query, self.synonyms) if self.name_boost else [0.0] * len(pool)
        name_max = max(name_scores, default=0.0) or 1.0
        scored: list[tuple[float, int, IndexedTool]] = []
        for i, tool in enumerate(pool):
            score = bm25[i] / bm_max if bm25[i] > 0 else 0.0
            if self.name_boost and name_scores[i] > 0:
                score += self.name_boost * (name_scores[i] / name_max)
            if self.fuzzy_blend:
                typo = _typo_name_score(query, tool)
                if typo >= FUZZY_MIN:
                    score += self.fuzzy_blend * typo
            if score > 0:
                scored.append((score, i, tool))
        scored.sort(key=lambda item: (-item[0], item[1]))
        ranked = [tool for _score, _i, tool in scored]
        if self.fuzzy_blend:
            return ranked[:limit]
        # Legacy fallback: only fill in fuzzy hits when BM25 returned too few tools.
        if len(ranked) < limit:
            seen = {tool.qualified_name for tool in ranked}
            fuzzy = sorted(
                ((_fuzzy_score(query, tool), tool) for tool in pool if tool.qualified_name not in seen),
                key=lambda item: item[0],
                reverse=True,
            )
            for score, tool in fuzzy:
                if score < FUZZY_MIN:
                    continue
                ranked.append(tool)
                seen.add(tool.qualified_name)
                if len(ranked) >= limit:
                    break
        return ranked[:limit]

    async def search(self, query: str, limit: int = 5, server: str | None = None) -> list[IndexedTool]:
        limit = max(1, min(limit, 25))
        lexical = self._lexical(query, max(limit, 10), server)
        if self.mode != "hybrid":
            return lexical[:limit]
        await self.ensure_vectors()
        if self.mode != "hybrid" or self.embedder is None or not self._vectors:
            return lexical[:limit]
        try:
            query_vec = (await self.embedder.embed([query]))[0]
        except Exception as exc:
            log.warning("query embedding failed (%s); falling back to BM25", exc)
            return lexical[:limit]
        scored: list[tuple[float, IndexedTool]] = []
        for tool, vector in zip(self.tools, self._vectors, strict=False):
            if server is not None and tool.server != server:
                continue
            scored.append((_cosine(query_vec, vector), tool))
        scored.sort(key=lambda item: item[0], reverse=True)
        vector_ranking = [tool.qualified_name for _score, tool in scored[: max(limit, 10)]]
        lexical_ranking = [tool.qualified_name for tool in lexical]
        fused = reciprocal_rank_fusion([lexical_ranking, vector_ranking])
        by_name = {tool.qualified_name: tool for tool in self.tools}
        results = [by_name[name] for name in fused if name in by_name]
        return results[:limit]


def format_search_results(tools: Sequence[IndexedTool]) -> str:
    if not tools:
        return "No matching tools. Try a shorter query, a tool name fragment, or a server filter."
    return "\n".join(tool.compact_line() for tool in tools)
