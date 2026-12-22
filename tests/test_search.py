from __future__ import annotations

import pytest

from mcptidy.catalog import IndexedTool
from mcptidy.search import (
    DEFAULT_SYNONYMS,
    SearchEngine,
    reciprocal_rank_fusion,
    split_identifier,
    tokenize,
)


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
    engine = SearchEngine(mode="bm25")
    engine.build(_tools())
    hits = await engine.search("delete_invoice", limit=3)
    assert hits[0].name == "delete_invoice"


@pytest.mark.asyncio
async def test_camel_and_snake_queries():
    engine = SearchEngine(mode="bm25")
    engine.build(_tools())
    camel = await engine.search("list pull requests", limit=3)
    assert camel[0].name == "listPullRequests"
    snake = await engine.search("get user profile", limit=3)
    assert snake[0].name == "getUserProfile"


@pytest.mark.asyncio
async def test_fuzzy_typo():
    engine = SearchEngine(mode="bm25")
    engine.build(_tools())
    hits = await engine.search("delet invoice", limit=3)
    names = [hit.name for hit in hits]
    assert "delete_invoice" in names


@pytest.mark.asyncio
async def test_server_filter():
    engine = SearchEngine(mode="bm25")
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


def _filesystem_tools() -> list[IndexedTool]:
    return [
        IndexedTool(
            server="filesystem",
            name="delete_file",
            description="Permanently delete one file from disk",
            title="Delete File",
        ),
        IndexedTool(
            server="filesystem",
            name="write_file",
            description="Create a new file or overwrite an existing file",
            title="Write File",
        ),
        IndexedTool(
            server="filesystem",
            name="read_file",
            description="Read the complete contents of a file as text",
            title="Read File",
        ),
        IndexedTool(
            server="filesystem",
            name="create_directory",
            description="Create a new directory or ensure a directory exists",
            title="Create Directory",
        ),
        IndexedTool(
            server="filesystem",
            name="copy_file",
            description="Copy a file to another path",
            title="Copy File",
        ),
        IndexedTool(
            server="github",
            name="get_file_contents",
            description="Get the contents of a file or directory from a GitHub repository",
        ),
        IndexedTool(
            server="playwright",
            name="browser_take_screenshot",
            description="Take a screenshot of the current page",
        ),
        IndexedTool(
            server="fetch",
            name="fetch",
            description="Fetches a URL from the internet and extracts its contents as markdown",
            input_schema={"type": "object", "properties": {"url": {"type": "string", "description": "URL to fetch"}}},
        ),
        IndexedTool(
            server="billing",
            name="delete_invoice",
            description="Delete an invoice by id",
        ),
    ]


def test_synonym_map_is_bidirectional_for_seed_values():
    assert "delete" in DEFAULT_SYNONYMS["destroy"]
    assert "remove" in DEFAULT_SYNONYMS["destroy"]
    assert "create" in DEFAULT_SYNONYMS["new"]
    tokens = tokenize("destroy invoice")
    assert "delete" in tokens
    folder = tokenize("make a new folder")
    assert "directory" in folder
    assert "create" in folder
    picture = tokenize("capture a picture")
    assert "screenshot" in picture
    webpage = tokenize("contents of a webpage")
    assert "url" in webpage


def test_search_does_not_expand_to_list():
    # Reverse edges onto "search" were measured to pull unrelated list tools.
    assert "list" not in DEFAULT_SYNONYMS.get("search", [])


@pytest.mark.asyncio
async def test_typo_blend_ranks_delete_file_when_bm25_already_has_hits():
    engine = SearchEngine(mode="bm25")
    engine.build(_filesystem_tools())
    hits = await engine.search("dlete file", limit=5)
    names = [hit.qualified_name for hit in hits]
    assert "filesystem/delete_file" in names
    assert names.index("filesystem/delete_file") <= 2


@pytest.mark.asyncio
async def test_folder_and_picture_synonyms():
    engine = SearchEngine(mode="bm25")
    engine.build(_filesystem_tools())
    folder = await engine.search("make a new folder", limit=3)
    assert folder[0].name == "create_directory"
    picture = await engine.search("capture a picture of the page", limit=3)
    assert picture[0].name == "browser_take_screenshot"


@pytest.mark.asyncio
async def test_webpage_synonym_finds_fetch():
    engine = SearchEngine(mode="bm25")
    engine.build(_filesystem_tools())
    hits = await engine.search("grab the contents of a webpage", limit=5)
    names = [hit.name for hit in hits]
    assert "fetch" in names


@pytest.mark.asyncio
async def test_name_boost_prefers_tool_name_over_description_only_match():
    tools = [
        IndexedTool(
            server="git",
            name="git_status",
            description="Show the working tree status, including untracked files and the current branch name",
        ),
        IndexedTool(
            server="filesystem",
            name="directory_tree",
            description="Get a recursive tree view of files and directories",
            title="Directory Tree",
        ),
        IndexedTool(
            server="filesystem",
            name="list_directory",
            description="List files and directories in a folder",
        ),
    ]
    engine = SearchEngine(mode="bm25")
    engine.build(tools)
    hits = await engine.search("directory tree", limit=3)
    assert hits[0].name == "directory_tree"


@pytest.mark.asyncio
async def test_search_ranking_is_deterministic():
    engine = SearchEngine(mode="bm25")
    engine.build(_filesystem_tools())
    first = [hit.qualified_name for hit in await engine.search("write file", limit=5)]
    second = [hit.qualified_name for hit in await engine.search("write file", limit=5)]
    assert first == second
    assert first[0] == "filesystem/write_file"
