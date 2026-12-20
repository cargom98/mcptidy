from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcptidy.audit import audit_config, format_audit_table
from mcptidy.cli import main


def _stdio_server(python_cmd: str, count: int, prefix: str) -> dict:
    script = Path(__file__).resolve().parent / "mock_stdio_server.py"
    return {"command": python_cmd, "args": [str(script), "--count", str(count), "--prefix", prefix]}


@pytest.mark.asyncio
async def test_audit_counts_tools_and_tokens(tmp_path, python_cmd):
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "alpha": _stdio_server(python_cmd, 8, "alpha"),
                    "broken": {"command": "mcptidy-definitely-missing-binary-xyz", "args": []},
                }
            }
        ),
        encoding="utf-8",
    )
    report = await audit_config(config_path=str(config), client=None, timeout=20)
    by_name = {row["server"]: row for row in report["servers"]}
    assert by_name["alpha"]["status"] == "ok"
    assert by_name["alpha"]["tools"] >= 8
    assert by_name["alpha"]["tokens"] > 0
    assert by_name["broken"]["status"] == "error"
    assert report["total_tools"] >= 8
    assert report["after_wrap_tools"] == 2
    table = format_audit_table(report)
    assert "alpha" in table
    assert "broken" in table
    assert "tokenizer:" in table


def test_cli_audit_json(tmp_path, python_cmd, capsys):
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps({"mcpServers": {"alpha": _stdio_server(python_cmd, 5, "alpha")}}),
        encoding="utf-8",
    )
    code = main(["audit", "--config", str(config), "--json"])
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert payload["servers"][0]["server"] == "alpha"
    assert payload["servers"][0]["tools"] >= 5
