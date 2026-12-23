from __future__ import annotations

import json
import os
import socket
import threading
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from mcptidy.dashboard import DASHBOARD_HOST, LocalDashboardServer, _pid_alive, host_header_allowed, snapshot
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


def _http_exchange(
    port: int, path: str, host: str, extra_headers: list[str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    header_lines = [f"GET {path} HTTP/1.1", f"Host: {host}", "Connection: close"]
    if extra_headers:
        header_lines.extend(extra_headers)
    request = ("\r\n".join(header_lines) + "\r\n\r\n").encode("ascii")
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    header_blob, _, body = raw.partition(b"\r\n\r\n")
    lines = header_blob.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.lower()] = value.strip()
    return status, headers, body


def _assert_security_headers(headers: dict[str, str]) -> None:
    csp = headers.get("content-security-policy", "")
    assert "default-src 'none'" in csp
    assert "connect-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("referrer-policy") == "no-referrer"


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
        assert "Search queries are stored by default" in html
        assert "--monitor-no-query" in html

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

        localhost_status, _, localhost_html = _http_exchange(port, "/", f"localhost:{port}")
        assert localhost_status == 200
        assert "mcptidy usage" in localhost_html.decode("utf-8")

        page_status, page_headers, _ = _http_exchange(port, "/", f"127.0.0.1:{port}")
        assert page_status == 200
        _assert_security_headers(page_headers)

        api_status, api_headers, api_body = _http_exchange(port, "/api/snapshot", f"127.0.0.1:{port}")
        assert api_status == 200
        _assert_security_headers(api_headers)
        assert XSS_TOOL in api_body.decode("utf-8")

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
            assert response.headers.get("X-Frame-Options") == "DENY"
            assert response.headers.get("Referrer-Policy") == "no-referrer"
            assert "default-src 'none'" in (response.headers.get("Content-Security-Policy") or "")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def test_host_header_allowed_loopback_only():
    assert host_header_allowed("127.0.0.1:8787", 8787) is True
    assert host_header_allowed("localhost:8787", 8787) is True
    assert host_header_allowed("LOCALHOST:8787", 8787) is True
    assert host_header_allowed("[::1]:8787", 8787) is True
    assert host_header_allowed("localhost", 80) is True
    assert host_header_allowed("127.0.0.1", 80) is True
    assert host_header_allowed("[::1]", 80) is True
    assert host_header_allowed("evil.example:8787", 8787) is False
    assert host_header_allowed("127.0.0.1.evil.example:8787", 8787) is False
    assert host_header_allowed("localhost:8788", 8787) is False
    assert host_header_allowed("localhost", 8787) is False
    assert host_header_allowed("127.0.0.1:8787.evil", 8787) is False
    assert host_header_allowed("localhost:8787 extra", 8787) is False
    assert host_header_allowed("", 8787) is False
    assert host_header_allowed(None, 8787) is False


def test_dashboard_rejects_foreign_host_on_page_api_and_sse(mcptidy_home):
    _write_sample_events()
    httpd = LocalDashboardServer(0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        foreign = f"evil.example:{port}"
        for path in ("/", "/api/snapshot", "/api/status", "/api/events"):
            status, headers, body = _http_exchange(port, path, foreign)
            assert status == 400, path
            _assert_security_headers(headers)
            text = body.decode("utf-8")
            assert "invalid host" in text
            assert "github" not in text
            assert "create issue" not in text
            assert "mcptidy usage" not in text

        missing_status, _, missing_body = _http_exchange(port, "/api/snapshot", "")
        assert missing_status == 400
        assert b"github" not in missing_body

        duplicate_status, _, duplicate_body = _http_exchange(
            port,
            "/api/snapshot",
            f"127.0.0.1:{port}",
            extra_headers=[f"Host: evil.example:{port}"],
        )
        assert duplicate_status == 400
        assert b"github" not in duplicate_body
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
    assert data["window"]["days"] == 14
    assert data["status"]["window_limit"] == 5000


def test_dashboard_serves_recent_window_and_prunes_old_files(mcptidy_home):
    from datetime import timedelta

    from mcptidy.dashboard import load_events
    from mcptidy.limits import DASHBOARD_EVENT_LIMIT
    from mcptidy.monitor import prune_usage_files
    from mcptidy.paths import ensure_private_dir, usage_dir

    ensure_private_dir(usage_dir())
    old_day = (datetime.now(UTC) - timedelta(days=20)).strftime("%Y-%m-%d")
    old_path = usage_dir() / f"events-{old_day}.jsonl"
    old_path.write_text(
        json.dumps({"ts": f"{old_day}T00:00:00+00:00", "type": "search", "query": "ancient-query"}) + "\n",
        encoding="utf-8",
    )
    recent = []
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    today_path = usage_dir() / f"events-{today}.jsonl"
    for index in range(DASHBOARD_EVENT_LIMIT + 25):
        recent.append(json.dumps({"ts": f"{today}T00:00:00.{index:04d}+00:00", "type": "call", "tool": f"t{index}"}))
    today_path.write_text("\n".join(recent) + "\n", encoding="utf-8")

    window = load_events(limit=DASHBOARD_EVENT_LIMIT)
    assert len(window) == DASHBOARD_EVENT_LIMIT
    assert all(item.get("query") != "ancient-query" for item in window)
    assert window[-1]["tool"] == f"t{DASHBOARD_EVENT_LIMIT + 24}"

    removed = prune_usage_files()
    assert old_path in removed
    assert not old_path.exists()
    assert today_path.is_file()
