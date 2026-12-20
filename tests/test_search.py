from __future__ import annotations

import pytest

from mcptidy.catalog import IndexedTool
from mcptidy.search import SearchEngine, reciprocal_rank_fusion, split_identifier, tokenize


def _tools() -> list[IndexedTool]:
    return [
        IndexedTool(
            server="github",
            name="create_issue",
            description="Create a GitHub issue in a repository",
            input_schema={
                "type": "object",
                "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
                "required": ["title"],
            },
        ),
        IndexedTool(
            server="github",
            name="listPullRequests",
            description="List pull requests for a repository",
            input_schema={"type": "object", "properties": {"repo": {"type": "string"}}, "required": ["repo"]},
        ),
        IndexedTool(
            server="billing",
            name="delete_invoice",
            description="Delete an invoice by id",
            input_schema={
                "type": "object",
                "properties": {"invoice_id": {"type": "string"}},
                "required": ["invoice_id"],
            },
        ),
        IndexedTool(
            server="crm",
            name="getUserProfile",
            description="Fetch a CRM user profile",
            input_schema={"type": "object", "properties": {"user_id": {"type": "string"}}, "required": ["user_id"]},
        ),
    ]


def test_split_snake_and_camel_case():
    assert "create" in split_identifier("create_issue")
    assert "issue" in split_identifier("create_issue")
    camel = split_identifier("listPullRequests")
    assert "list" in camel
    assert "pull" in camel
    assert "requests" in camel
    tokens = tokenize("getUserProfile")
    assert "user" in tokens
    assert "profile" in tokens


@pytest.mark.asyncio
async def test_exact_name_search():
    engine = SearchEngine()
    engine.build(_tools())
    hits = await engine.search("delete_invoice", limit=3)
    assert hits[0].name == "delete_invoice"


@pytest.mark.asyncio
async def test_camel_and_snake_queries():
    engine = SearchEngine()
    engine.build(_tools())
    camel = await engine.search("list pull requests", limit=3)
    assert camel[0].name == "listPullRequests"
    snake = await engine.search("get user profile", limit=3)
    assert snake[0].name == "getUserProfile"


@pytest.mark.asyncio
async def test_fuzzy_typo():
    engine = SearchEngine()
    engine.build(_tools())
    hits = await engine.search("delet invoice", limit=3)
    names = [hit.name for hit in hits]
    assert "delete_invoice" in names


@pytest.mark.asyncio
async def test_server_filter():
    engine = SearchEngine()
    engine.build(_tools())
    hits = await engine.search("issue", limit=5, server="github")
    assert hits
    assert all(hit.server == "github" for hit in hits)


class MockEmbedder:
    """Puts delete/invoice texts near the query vector and others far away."""

    async def embed(self, texts):
        vectors = []
        for text in texts:
            lowered = text.lower()
            if "invoice" in lowered or "void" in lowered or "remove bill" in lowered:
                vectors.append([1.0, 0.0, 0.0])
            elif "profile" in lowered or "user" in lowered:
                vectors.append([0.0, 1.0, 0.0])
            else:
                vectors.append([0.0, 0.0, 1.0])
        return vectors


@pytest.mark.asyncio
async def test_hybrid_rrf_with_mock_embedder():
    engine = SearchEngine(mode="hybrid", embedder=MockEmbedder())
    engine.build(_tools())
    hits = await engine.search("remove bill", limit=3)
    assert hits
    assert hits[0].name == "delete_invoice"


def test_rrf_prefers_consensus():
    fused = reciprocal_rank_fusion(
        [
            ["a", "b", "c"],
            ["b", "a", "d"],
        ]
    )
    assert fused[0] in {"a", "b"}
    assert set(fused[:2]) == {"a", "b"}
