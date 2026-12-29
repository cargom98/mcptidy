from __future__ import annotations

import hashlib
import shutil
import socket
from contextlib import contextmanager
from pathlib import Path

import pytest

from mcptidy import __version__
from mcptidy.catalog import IndexedTool
from mcptidy.cli import build_parser, main
from mcptidy.embeddings import (
    POTION_MODEL_REVISION,
    POTION_MODEL_SHA256,
    HashingEmbedder,
    ModelIntegrityError,
    PotionEmbedder,
    bundled_model_dir,
    default_embedder,
    reset_potion_model_cache,
    verify_bundled_model,
)
from mcptidy.runtime import ProxyRuntime
from mcptidy.search import SearchEngine
from mcptidy.wrap import mcptidy_server_entry


def _tools() -> list[IndexedTool]:
    return [
        IndexedTool(
            server="github",
            name="create_issue",
            description="Create a GitHub issue in a repository",
        ),
        IndexedTool(
            server="billing",
            name="delete_invoice",
            description="Delete an invoice by id",
        ),
        IndexedTool(
            server="filesystem",
            name="write_file",
            description="Create a new file or overwrite an existing file",
            title="Write File",
        ),
        IndexedTool(
            server="git",
            name="git_log",
            description="Show commit logs",
        ),
    ]


def test_search_engine_defaults_to_hybrid():
    engine = SearchEngine()
    assert engine.mode == "hybrid"


def test_cli_serve_and_proxy_default_to_hybrid():
    parser = build_parser()
    serve = parser.parse_args(["serve", "--profile", "default"])
    proxy = parser.parse_args(["proxy", "https://example.com/mcp"])
    wrap = parser.parse_args(["wrap"])
    assert serve.mode == "hybrid"
    assert proxy.mode == "hybrid"
    assert wrap.mode == "hybrid"


def test_cli_bm25_opt_out():
    parser = build_parser()
    serve = parser.parse_args(["serve", "--profile", "default", "--mode", "bm25"])
    proxy = parser.parse_args(["proxy", "https://example.com/mcp", "--mode", "bm25"])
    wrap = parser.parse_args(["wrap", "--mode", "bm25"])
    assert serve.mode == "bm25"
    assert proxy.mode == "bm25"
    assert wrap.mode == "bm25"


def test_wrap_generated_args_default_to_hybrid_and_bm25_opt_out():
    hybrid = mcptidy_server_entry("default")
    bm25 = mcptidy_server_entry("default", mode="bm25")
    unpinned = mcptidy_server_entry("default", pin=False)
    assert hybrid["args"][0] == f"mcptidy=={__version__}"
    assert hybrid["args"][hybrid["args"].index("--mode") + 1] == "hybrid"
    assert bm25["args"][bm25["args"].index("--mode") + 1] == "bm25"
    assert unpinned["args"][0] == "mcptidy"


def test_runtime_defaults_to_hybrid_and_bm25_opt_out():
    hybrid = ProxyRuntime({})
    bm25 = ProxyRuntime({}, mode="bm25")
    assert hybrid.mode == "hybrid"
    assert hybrid.engine.mode == "hybrid"
    assert isinstance(hybrid.engine.embedder, PotionEmbedder)
    assert bm25.mode == "bm25"
    assert bm25.engine.mode == "bm25"
    assert bm25.engine.embedder is None


def _copy_bundled_model(tmp_path: Path) -> Path:
    dest = tmp_path / "potion-base-4M"
    shutil.copytree(bundled_model_dir(), dest)
    return dest


def test_bundled_model_files_are_present_and_pinned():
    model_dir = bundled_model_dir()
    assert (model_dir / "config.json").is_file()
    assert (model_dir / "tokenizer.json").is_file()
    assert (model_dir / "model.safetensors").is_file()
    revision = (model_dir / "REVISION").read_text(encoding="utf-8")
    assert POTION_MODEL_REVISION in revision
    license_text = (model_dir / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "potion-base-4M" in license_text
    verify_bundled_model(model_dir)
    for name, expected in POTION_MODEL_SHA256.items():
        digest = hashlib.sha256((model_dir / name).read_bytes()).hexdigest()
        assert digest == expected
        assert f"{name}: {expected}" in revision
    # Git must not rewrite tokenizer.json to CRLF; that changes the pinned digest.
    assert b"\r\n" not in (model_dir / "tokenizer.json").read_bytes()


@pytest.mark.asyncio
async def test_bundled_model_loads_with_network_disabled(monkeypatch):
    reset_potion_model_cache()

    def _blocked(*_args, **_kwargs):
        raise OSError("network disabled")

    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")

    embedder = default_embedder()
    assert isinstance(embedder, PotionEmbedder)
    vectors = await embedder.embed(["git log", "write a file"])
    assert len(vectors) == 2
    assert len(vectors[0]) == 128
    assert vectors[0] != vectors[1]


@pytest.mark.asyncio
async def test_hybrid_default_search_uses_bundled_model():
    engine = SearchEngine()
    engine.build(_tools())
    hits = await engine.search("write file", limit=3)
    assert engine.mode == "hybrid"
    assert isinstance(engine.embedder, PotionEmbedder)
    assert hits
    assert hits[0].name == "write_file"


@pytest.mark.asyncio
async def test_bm25_opt_out_does_not_load_embedder():
    engine = SearchEngine(mode="bm25")
    engine.build(_tools())
    hits = await engine.search("delete_invoice", limit=3)
    assert engine.embedder is None
    assert engine.mode == "bm25"
    assert hits[0].name == "delete_invoice"


def test_tampered_model_hash_is_rejected(tmp_path):
    model_dir = _copy_bundled_model(tmp_path)
    config = model_dir / "config.json"
    config.write_bytes(config.read_bytes() + b"\n")
    with pytest.raises(ModelIntegrityError, match="failed integrity check"):
        verify_bundled_model(model_dir)


@pytest.mark.asyncio
async def test_hash_mismatch_falls_back_to_bm25(monkeypatch, caplog, tmp_path):
    reset_potion_model_cache()
    model_dir = _copy_bundled_model(tmp_path)
    weights = model_dir / "model.safetensors"
    data = bytearray(weights.read_bytes())
    data[0] ^= 0xFF
    weights.write_bytes(data)

    @contextmanager
    def _tampered_as_file(_resource):
        yield model_dir

    monkeypatch.setattr("mcptidy.embeddings.as_file", _tampered_as_file)
    engine = SearchEngine()
    engine.build(_tools())
    with caplog.at_level("WARNING", logger="mcptidy.search"):
        hits = await engine.search("delete_invoice", limit=3)
    assert engine.mode == "bm25"
    assert engine.embedder is None
    assert hits[0].name == "delete_invoice"
    assert any("falling back to BM25" in record.message for record in caplog.records)
    assert any("integrity check" in record.message for record in caplog.records)


def test_hash_mismatch_falls_back_in_proxy(monkeypatch, caplog, tmp_path):
    reset_potion_model_cache()
    model_dir = _copy_bundled_model(tmp_path)
    tokenizer = model_dir / "tokenizer.json"
    tokenizer.write_bytes(tokenizer.read_bytes() + b" ")

    @contextmanager
    def _tampered_as_file(_resource):
        yield model_dir

    monkeypatch.setattr("mcptidy.embeddings.as_file", _tampered_as_file)
    with caplog.at_level("WARNING", logger="mcptidy.runtime"):
        runtime = ProxyRuntime({})
    assert runtime.mode == "bm25"
    assert runtime.engine.mode == "bm25"
    assert any("falling back to BM25" in record.message for record in caplog.records)
    assert any("integrity check" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_matching_hashes_keep_hybrid_search():
    reset_potion_model_cache()
    verify_bundled_model(bundled_model_dir())
    engine = SearchEngine()
    engine.build(_tools())
    hits = await engine.search("write file", limit=3)
    assert engine.mode == "hybrid"
    assert isinstance(engine.embedder, PotionEmbedder)
    assert hits[0].name == "write_file"


@pytest.mark.asyncio
async def test_missing_runtime_falls_back_to_bm25(monkeypatch, caplog):
    def _missing():
        raise ImportError("model2vec is not installed")

    monkeypatch.setattr("mcptidy.embeddings.default_embedder", _missing)
    engine = SearchEngine()
    engine.build(_tools())
    with caplog.at_level("WARNING", logger="mcptidy.search"):
        hits = await engine.search("delete_invoice", limit=3)
    assert engine.mode == "bm25"
    assert engine.embedder is None
    assert hits[0].name == "delete_invoice"
    assert any("falling back to BM25" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_missing_runtime_falls_back_in_proxy(monkeypatch, caplog):
    def _missing():
        raise ImportError("model2vec is not installed")

    monkeypatch.setattr("mcptidy.embeddings.default_embedder", _missing)
    with caplog.at_level("WARNING", logger="mcptidy.runtime"):
        runtime = ProxyRuntime({})
    assert runtime.mode == "bm25"
    assert runtime.engine.mode == "bm25"
    assert any("falling back to BM25" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_hybrid_ranking_is_deterministic():
    engine = SearchEngine()
    engine.build(_tools())
    first = [hit.qualified_name for hit in await engine.search("write file", limit=4)]
    second = [hit.qualified_name for hit in await engine.search("write file", limit=4)]
    assert first == second
    embedder = default_embedder()
    left = await embedder.embed(["commit history"])
    right = await embedder.embed(["commit history"])
    assert left == right


@pytest.mark.asyncio
async def test_hashing_embedder_still_available_for_hybrid_reference():
    engine = SearchEngine(mode="hybrid", embedder=HashingEmbedder())
    engine.build(_tools())
    hits = await engine.search("delete invoice", limit=3)
    assert hits
    assert engine.mode == "hybrid"


def test_serve_legacy_args_without_mode_use_hybrid_default(monkeypatch):
    seen: list[str] = []

    async def fake_run(runtime: ProxyRuntime) -> None:
        seen.append(runtime.mode)

    monkeypatch.setattr("mcptidy.runtime.run_stdio", fake_run)
    monkeypatch.setattr("mcptidy.runtime.servers_from_profile", lambda profile: {})
    monkeypatch.setattr(
        "mcptidy.runtime.selection_from_profile",
        lambda profile: type("Selection", (), {"enabled_tools": None, "disabled_tools": {}})(),
    )
    assert main(["serve", "--profile", "default"]) == 0
    assert main(["serve", "--profile", "default", "--mode", "bm25"]) == 0
    assert seen == ["hybrid", "bm25"]


def test_bundled_model_dir_is_inside_package():
    model_dir = bundled_model_dir()
    package_root = Path(__file__).resolve().parents[1] / "src" / "mcptidy"
    assert package_root in model_dir.parents or model_dir == package_root / "models" / "potion-base-4M"
