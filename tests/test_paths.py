from __future__ import annotations

from mcptidy.paths import client_config_candidates, detect_config_path


def test_windows_and_posix_candidates_are_absolute():
    pairs = client_config_candidates()
    assert pairs
    for _client, path in pairs:
        assert path.is_absolute()


def test_unknown_client_raises():
    try:
        client_config_candidates("nope")
    except ValueError as exc:
        assert "Unknown client" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_detect_missing_config(tmp_path, monkeypatch):
    monkeypatch.setattr("mcptidy.paths.home_dir", lambda: tmp_path)
    monkeypatch.setattr("mcptidy.paths.appdata_dir", lambda: tmp_path / "appdata")
    monkeypatch.chdir(tmp_path)
    try:
        detect_config_path()
    except FileNotFoundError as exc:
        assert "No MCP config found" in str(exc)
    else:
        raise AssertionError("expected FileNotFoundError")
