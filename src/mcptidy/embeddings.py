"""Embedders for hybrid search.

Default hybrid ranking uses the bundled ``minishlab/potion-base-4M`` static
model. The weights ship inside this package, so loading never contacts
Hugging Face or any other network host. ``HashingEmbedder`` remains available
as a deterministic reference embedder that needs no ML runtime.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from importlib.resources import as_file, files
from pathlib import Path
from typing import Any

from mcptidy.search import split_identifier

POTION_MODEL_NAME = "minishlab/potion-base-4M"
POTION_MODEL_REVISION = "9b3cff412d30be9ae8603fe10224c224f3401869"
POTION_MODEL_FILES = ("config.json", "tokenizer.json", "model.safetensors")
# SHA-256 digests pinned in source. REVISION records the same values; both must match.
POTION_MODEL_SHA256 = {
    "config.json": "90a28f209637bea10a440b69c1b41b72a24c4cb7d378030172f89c671c254c80",
    "tokenizer.json": "e67e803f624fb4d67dea1c730d06e1067e1b14d830e2c2202569e3ef0f70bb50",
    "model.safetensors": "8a7140edd17ffab30ddcff1135eda127df57abfae856203dbd7b3d061295c31a",
}

_POTION_MODEL: Any = None
_HASH_CHUNK = 1024 * 1024


class ModelIntegrityError(RuntimeError):
    """Raised when bundled potion-base-4M files fail the SHA-256 check."""


class HashingEmbedder:
    """Cheap local embedder: hashed bag-of-tokens into a fixed vector.

    This is not a semantic model. It exists so hybrid RRF can be exercised
    without the bundled potion model, including as a benchmark reference.
    """

    def __init__(self, dim: int = 64) -> None:
        self.dim = dim

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed_one(text) for text in texts]

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        tokens = split_identifier(text) or [text.lower()]
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:2], "little") % self.dim
            sign = 1.0 if digest[2] % 2 == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


class PotionEmbedder:
    """Static embedder backed by the bundled potion-base-4M model."""

    def __init__(self, model: Any) -> None:
        self._model = model
        self.model_name = POTION_MODEL_NAME
        self.revision = POTION_MODEL_REVISION

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors = self._model.encode(list(texts))
        return [[float(value) for value in row] for row in vectors]


def bundled_model_dir() -> Path:
    """Return the on-disk directory of the bundled potion-base-4M files.

    Wheels install the package unpacked, so this is a real directory. Callers
    that only need to load the model should use ``load_potion_model()``.
    """

    resource = files("mcptidy").joinpath("models/potion-base-4M")
    path = Path(str(resource))
    if path.is_dir():
        return path
    raise FileNotFoundError(f"bundled {POTION_MODEL_NAME} directory is not available on disk: {resource}")


def _require_bundled_files(model_dir: Path) -> None:
    missing = [name for name in POTION_MODEL_FILES if not (model_dir / name).is_file()]
    if missing:
        raise FileNotFoundError(
            f"bundled {POTION_MODEL_NAME} is missing {', '.join(missing)} under {model_dir}"
        )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _revision_file_hashes(revision_text: str) -> dict[str, str]:
    hashes: dict[str, str] = {}
    in_files = False
    for raw in revision_text.splitlines():
        line = raw.strip()
        if line == "files:":
            in_files = True
            continue
        if not in_files or not line or line.startswith("#") or ":" not in line:
            continue
        name, value = line.split(":", 1)
        hashes[name.strip()] = value.strip()
    return hashes


def verify_bundled_model(model_dir: Path) -> None:
    """Check bundled model files against the pinned SHA-256 digests.

    Raises ``FileNotFoundError`` if a required file is missing and
    ``ModelIntegrityError`` if a digest or the ``REVISION`` pin does not match.
    """

    _require_bundled_files(model_dir)
    problems: list[str] = []
    for name, expected in POTION_MODEL_SHA256.items():
        actual = _sha256_file(model_dir / name)
        if actual != expected:
            problems.append(f"{name} sha256 {actual} != {expected}")

    revision_path = model_dir / "REVISION"
    if not revision_path.is_file():
        problems.append("REVISION is missing")
    else:
        revision_text = revision_path.read_text(encoding="utf-8")
        if f"revision: {POTION_MODEL_REVISION}" not in revision_text:
            problems.append("REVISION pin does not match the packaged revision")
        recorded = _revision_file_hashes(revision_text)
        for name, expected in POTION_MODEL_SHA256.items():
            if recorded.get(name) != expected:
                problems.append(f"REVISION hash for {name} does not match the pinned digest")

    if problems:
        raise ModelIntegrityError(
            f"bundled {POTION_MODEL_NAME} failed integrity check: " + "; ".join(problems)
        )


def load_potion_model() -> Any:
    """Load the bundled StaticModel from package data. Never downloads."""

    global _POTION_MODEL
    if _POTION_MODEL is not None:
        return _POTION_MODEL

    resource = files("mcptidy").joinpath("models/potion-base-4M")
    with as_file(resource) as model_dir:
        path = Path(model_dir)
        verify_bundled_model(path)
        from model2vec import StaticModel

        # Local directory + force_download=False: from_pretrained must not
        # treat this as a Hugging Face repo id or fetch anything.
        _POTION_MODEL = StaticModel.from_pretrained(path, force_download=False)
    return _POTION_MODEL


def reset_potion_model_cache() -> None:
    """Drop the cached StaticModel. Used by tests."""

    global _POTION_MODEL
    _POTION_MODEL = None


def default_embedder() -> PotionEmbedder:
    return PotionEmbedder(load_potion_model())
