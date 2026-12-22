from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def mcptidy_home(tmp_path, monkeypatch):
    home = tmp_path / "mcptidy-home"
    home.mkdir()
    monkeypatch.setenv("MCPTIDY_HOME", str(home))
    return home


@pytest.fixture
def python_cmd() -> str:
    return sys.executable
