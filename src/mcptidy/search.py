"""BM25 + identifier splitting + fuzzy matching, with optional hybrid RRF."""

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

DEFAULT_SYNONYMS: dict[str, list[str]] = {
    "remove": ["delete", "destroy", "drop"],
    "delete": ["remove", "destroy", "drop"],
    "fetch": ["get", "retrieve", "read"],
    "get": ["fetch", "retrieve", "read"],
    "list": ["enumerate", "index", "search"],
    "create": ["add", "insert", "new"],
    "update": ["edit", "modify", "patch", "set"],
    "find": ["search", "query", "lookup"],
}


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

    def query(self, query: str, limit: int, synonyms: dict[str, list[str]] | None = None) -> list[tuple[int, float]]:
        tokens = tokenize(query, synonyms)
        if not tokens or not self._docs:
            return []
        scored = [(i, self.score(tokens, i)) for i in range(self._N)]
        scored = [item for item in scored if item[1] > 0]
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:limit]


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


@dataclass
class SearchEngine:
    tools: list[IndexedTool] = field(default_factory=list)
    synonyms: dict[str, list[str]] | None = None
    embedder: Embedder | None = None
    mode: str = "bm25"
    _index: BM25Index = field(default_factory=BM25Index)
    _vectors: list[list[float]] | None = None

    def build(self, tools: Sequence[IndexedTool]) -> None:
        self.tools = list(tools)
        self._index = BM25Index()
        self._index.build([tool.searchable_text() for tool in self.tools], self.synonyms)
        self._vectors = None

    async def ensure_vectors(self) -> None:
        if self.mode != "hybrid" or self.embedder is None or self._vectors is not None:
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
        # Rebuild a view over the filtered pool so BM25 ranks within the filter.
        index = self._index
        mapping = list(range(len(self.tools)))
        if server is not None:
            index = BM25Index()
            index.build([tool.searchable_text() for tool in pool], self.synonyms)
            mapping = [self.tools.index(tool) for tool in pool]
        hits = index.query(query, max(limit * 3, limit), self.synonyms)
        ranked: list[IndexedTool] = []
        seen: set[str] = set()
        source = pool if server is not None else self.tools
        for idx, _score in hits:
            tool = source[idx] if server is not None else self.tools[mapping[idx]]
            if tool.qualified_name not in seen:
                ranked.append(tool)
                seen.add(tool.qualified_name)
        if len(ranked) < limit:
            fuzzy = sorted(
                ((_fuzzy_score(query, tool), tool) for tool in pool if tool.qualified_name not in seen),
                key=lambda item: item[0],
                reverse=True,
            )
            for score, tool in fuzzy:
                if score < 0.62:
                    continue
                ranked.append(tool)
                seen.add(tool.qualified_name)
                if len(ranked) >= limit:
                    break
        return ranked[:limit]

    async def search(self, query: str, limit: int = 5, server: str | None = None) -> list[IndexedTool]:
        limit = max(1, min(limit, 25))
        lexical = self._lexical(query, max(limit, 10), server)
        if self.mode != "hybrid" or self.embedder is None:
            return lexical[:limit]
        await self.ensure_vectors()
        if not self._vectors:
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
