from __future__ import annotations

import json
import os
import socket
import threading
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from mcptidy.dashboard import DASHBOARD_HOST, LocalDashboardServer, _pid_alive, snapshot
from mcptidy.monitor import UsageMonitor, events_path_for
from mcptidy.paths import ensure_private_dir, profile_path, usage_dir, write_private_file

XSS_TOOL = "<script>alert(1)</script>"


def _write_sample_events() -> None:
    monitor = UsageMonitor(enabled=True, source="serve", profile="default")
    monitor.connection("github", "connected", 12, 8)
    monitor.connection("slack", "failed", 40, 0, error="connection refused")
    monitor.connection("slack", "failed", 41, 0, error="connection refused")
    monitor.search(query="no-such-tool", server=None, result_count=0, latency_ms=4, kind="query")
    monitor.search(query="create issue", server="github", result_count=1, latency_ms=5, kind="query")
    monitor.call(
        tool_name="github/create_issue",
        server="github",
        tool="create_issue",
        outcome="success",
        access="write",
        latency_ms=30,
        result_tokens=11,
        discovered_via_search=True,
    )
    monitor.call(
        tool_name=f"github/{XSS_TOOL}",
        server="github",
        tool=XSS_TOOL,
        outcome="unknown_tool",
        access="unknown",
        latency_ms=2,
        result_tokens=4,
        discovered_via_search=False,
    )
    monitor.write_live()
    ensure_private_dir(profile_path("default").parent)
    write_private_file(
        profile_path("default"),
        json.dumps(
            {
                "name": "default",
                "wrapped_servers": {"github": {}, "unused-crm": {}},
            }
        )
        + "\n",
    )


def _get(url: str) -> tuple[int, str, str]:
    with urllib.request.urlopen(url, timeout=5) as response:
        body = response.read().decode("utf-8")
        return response.status, response.headers.get_content_type(), body


def test_dashboard_binds_localhost_and_serves_endpoints(mcptidy_home):
    _write_sample_events()
    httpd = LocalDashboardServer(0)
    host, port = httpd.server_address[:2]
    assert host == DASHBOARD_HOST == "127.0.0.1"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        status, content_type, html = _get(f"http://127.0.0.1:{port}/")
        assert status == 200
        assert content_type == "text/html"
        assert "mcptidy usage" in html
        assert "textContent" in html
        assert "innerHTML" not in html

        status, content_type, raw = _get(f"http://127.0.0.1:{port}/api/status")
        assert status == 200
        payload = json.loads(raw)
        assert payload["event_count"] >= 1
        assert "github" in payload["servers"]

        report = json.loads(_get(f"http://127.0.0.1:{port}/api/report")[2])
        assert report["totals"]["calls"] >= 2
        assert report["access"]["write"] >= 1
        assert report["totals"]["search_before_call_rate"] is not None

        analysis = json.loads(_get(f"http://127.0.0.1:{port}/api/analysis")[2])
        assert analysis["empty_searches"]
        assert analysis["undiscovered_calls"]
        assert any(item["server"] == "slack" for item in analysis["flaky_servers"])
        assert any(item["server"] == "unused-crm" for item in analysis["unused_wrapped_servers"])

        snap = json.loads(_get(f"http://127.0.0.1:{port}/api/snapshot")[2])
        blob = json.dumps(snap)
        assert XSS_TOOL in blob

        # The HTML shell itself must not interpolate stored names.
        assert XSS_TOOL not in html

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
        # Connecting via localhost works; the server address is loopback-only.
        conn = socket.create_connection(("127.0.0.1", port), timeout=2)
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def test_dashboard_sse_sends_snapshot(mcptidy_home):
    _write_sample_events()
    httpd = LocalDashboardServer(0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/events")
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.headers.get_content_type() == "text/event-stream"
            chunk = response.readline().decode("utf-8")
            # First line may be empty or the data line.
            collected = chunk
            deadline_reads = 0
            while "data:" not in collected and deadline_reads < 10:
                collected += response.readline().decode("utf-8")
                deadline_reads += 1
            assert "data:" in collected
            assert "github" in collected
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def test_pid_alive_does_not_kill_current_process():
    assert _pid_alive(os.getpid()) is True
    assert _pid_alive(0) is False


def test_snapshot_helpers_read_usage_files(mcptidy_home):
    _write_sample_events()
    data = snapshot()
    assert data["status"]["event_count"] >= 5
    assert data["report"]["tools"]
    path = events_path_for(datetime.now(UTC))
    assert path.is_file()
    assert usage_dir().is_dir()
    assert Path(data["status"]["usage_dir"]) == usage_dir()
