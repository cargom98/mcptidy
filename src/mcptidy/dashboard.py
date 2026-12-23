"""Localhost usage dashboard. Binds to 127.0.0.1 and reads ~/.mcptidy/usage/."""

from __future__ import annotations

import json
import os
import threading
import time
import webbrowser
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mcptidy.limits import DASHBOARD_EVENT_LIMIT, USAGE_RETENTION_DAYS
from mcptidy.log import get_logger
from mcptidy.monitor import event_file_day, prune_usage_files
from mcptidy.paths import profiles_dir, usage_dir, usage_live_dir

log = get_logger("mcptidy.dashboard")

DASHBOARD_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
_STALE_SECONDS = 45
_RECENT_LIMIT = 80
_HTML_PATH = Path(__file__).with_name("dashboard.html")
_LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _within_retention(path: Path, *, now: datetime, retention_days: int) -> bool:
    day = event_file_day(path)
    if day is None:
        return True
    cutoff = now.date() - timedelta(days=max(1, retention_days) - 1)
    return day >= cutoff


def load_events(
    limit: int | None = None,
    *,
    retention_days: int | None = USAGE_RETENTION_DAYS,
) -> list[dict[str, Any]]:
    directory = usage_dir()
    if not directory.is_dir():
        return []
    now = datetime.now(UTC)
    events: list[dict[str, Any]] = []
    for path in sorted(directory.glob("events-*.jsonl")):
        if retention_days is not None and not _within_retention(path, now=now, retention_days=retention_days):
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                events.append(item)
    events.sort(key=lambda item: str(item.get("ts") or ""))
    if limit is not None:
        return events[-limit:]
    return events


def dashboard_events() -> list[dict[str, Any]]:
    """Return the recent usage window the dashboard serves by default."""

    return load_events(limit=DASHBOARD_EVENT_LIMIT, retention_days=USAGE_RETENTION_DAYS)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    except SystemError:
        return False
    return True


def _windows_pid_alive(pid: int) -> bool:
    """Return whether pid is running. Never use os.kill here: on Windows it terminates the process."""

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    process_query_limited_information = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return False
    exit_code = wintypes.DWORD()
    ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
    kernel32.CloseHandle(handle)
    return bool(ok) and exit_code.value == still_active


def load_live_sessions() -> list[dict[str, Any]]:
    directory = usage_live_dir()
    if not directory.is_dir():
        return []
    now = datetime.now(UTC)
    sessions: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        updated = _parse_ts(str(payload.get("updated_at") or ""))
        age = (now - updated).total_seconds() if updated else _STALE_SECONDS + 1
        pid = int(payload.get("pid") or 0)
        live = age <= _STALE_SECONDS and _pid_alive(pid)
        payload["live"] = live
        payload["age_seconds"] = int(age) if updated else None
        if live:
            sessions.append(payload)
    return sessions


def load_wrapped_servers() -> dict[str, list[str]]:
    directory = profiles_dir()
    wrapped: dict[str, list[str]] = {}
    if not directory.is_dir():
        return wrapped
    for path in sorted(directory.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        servers = payload.get("wrapped_servers") if isinstance(payload, dict) else None
        if isinstance(servers, dict):
            wrapped[path.stem] = sorted(str(name) for name in servers)
    return wrapped


def _percentile(values: list[int], pct: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((pct / 100) * (len(ordered) - 1)))))
    return ordered[index]


def build_status(events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    events = events if events is not None else dashboard_events()
    sessions = load_live_sessions()
    servers: dict[str, dict[str, Any]] = {}
    for session in sessions:
        raw_servers = session.get("servers") if isinstance(session.get("servers"), dict) else {}
        for name, info in raw_servers.items():
            if not isinstance(info, dict):
                continue
            servers[str(name)] = {
                "status": info.get("status") or "unknown",
                "tool_count": info.get("tool_count") or 0,
                "error": info.get("error"),
                "source": session.get("source"),
                "profile": session.get("profile"),
            }
    if not servers:
        for event in events:
            if event.get("type") != "connection":
                continue
            name = str(event.get("server") or "")
            if not name:
                continue
            outcome = event.get("outcome")
            servers[name] = {
                "status": "connected" if outcome == "connected" else "unavailable",
                "tool_count": event.get("tool_count") or 0,
                "error": event.get("error"),
                "source": event.get("source"),
                "profile": None,
            }
    recent = events[-_RECENT_LIMIT:]
    recent.reverse()
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "live_sessions": sessions,
        "servers": servers,
        "recent": recent,
        "event_count": len(events),
        "usage_dir": str(usage_dir()),
        "window_days": USAGE_RETENTION_DAYS,
        "window_limit": DASHBOARD_EVENT_LIMIT,
    }


def build_report(events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    events = events if events is not None else dashboard_events()
    calls = [event for event in events if event.get("type") == "call"]
    searches = [event for event in events if event.get("type") == "search"]
    connections = [event for event in events if event.get("type") == "connection"]

    by_server: dict[str, dict[str, Any]] = {}
    by_tool: dict[str, dict[str, Any]] = {}
    access = Counter()
    outcomes = Counter()
    latencies: list[int] = []
    discovered = 0
    for event in calls:
        server = str(event.get("server") or "(unknown)")
        tool = str(event.get("tool") or event.get("tool_name") or "(unknown)")
        if event.get("server") and event.get("tool"):
            key = f"{server}/{tool}"
        else:
            key = str(event.get("tool_name") or "(unknown)")
        access[str(event.get("access") or "unknown")] += 1
        outcome = str(event.get("outcome") or "unknown")
        outcomes[outcome] += 1
        latency = int(event.get("latency_ms") or 0)
        latencies.append(latency)
        if event.get("discovered_via_search"):
            discovered += 1
        server_row = by_server.setdefault(
            server,
            {
                "server": server,
                "calls": 0,
                "errors": 0,
                "latency_ms_total": 0,
                "read": 0,
                "write": 0,
                "unknown": 0,
            },
        )
        server_row["calls"] += 1
        server_row["latency_ms_total"] += latency
        server_row[str(event.get("access") or "unknown")] = server_row.get(str(event.get("access") or "unknown"), 0) + 1
        if outcome != "success":
            server_row["errors"] += 1
        tool_row = by_tool.setdefault(
            key,
            {
                "tool": key,
                "server": server,
                "calls": 0,
                "errors": 0,
                "latency_ms_total": 0,
                "access": event.get("access") or "unknown",
                "result_tokens_total": 0,
            },
        )
        tool_row["calls"] += 1
        tool_row["latency_ms_total"] += latency
        tool_row["result_tokens_total"] += int(event.get("result_tokens") or 0)
        if outcome != "success":
            tool_row["errors"] += 1

    def _finalize(rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        finalized = []
        for row in rows.values():
            calls_n = row["calls"] or 1
            item = dict(row)
            item["error_rate"] = round(row["errors"] / calls_n, 3)
            item["avg_latency_ms"] = round(row["latency_ms_total"] / calls_n, 1)
            finalized.append(item)
        finalized.sort(key=lambda item: item["calls"], reverse=True)
        return finalized

    search_before = round(discovered / len(calls), 3) if calls else None
    keyword_searches = [event for event in searches if event.get("kind") == "query"]
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "totals": {
            "events": len(events),
            "calls": len(calls),
            "searches": len(searches),
            "connections": len(connections),
            "errors": sum(1 for event in calls if event.get("outcome") != "success"),
            "search_before_call_rate": search_before,
            "avg_call_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
            "p95_call_latency_ms": _percentile(latencies, 95),
            "keyword_searches": len(keyword_searches),
        },
        "access": {"read": access.get("read", 0), "write": access.get("write", 0), "unknown": access.get("unknown", 0)},
        "outcomes": dict(outcomes),
        "servers": _finalize(by_server),
        "tools": _finalize(by_tool),
    }


def build_analysis(events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    events = events if events is not None else dashboard_events()
    report = build_report(events)
    empty_searches = [
        {
            "ts": event.get("ts"),
            "query": event.get("query"),
            "server": event.get("server"),
            "query_stored": event.get("query_stored", True),
        }
        for event in events
        if event.get("type") == "search" and event.get("kind") == "query" and int(event.get("result_count") or 0) == 0
    ]
    undiscovered_calls = [
        {
            "ts": event.get("ts"),
            "server": event.get("server"),
            "tool": event.get("tool") or event.get("tool_name"),
            "outcome": event.get("outcome"),
        }
        for event in events
        if event.get("type") == "call" and not event.get("discovered_via_search")
    ]
    failing_tools = [
        row
        for row in report["tools"]
        if row["calls"] >= 3 and row["error_rate"] >= 0.2
    ]
    slow_tools = [
        row
        for row in report["tools"]
        if row["calls"] >= 2 and (row["avg_latency_ms"] or 0) >= 1000
    ]
    fail_counts: dict[str, int] = defaultdict(int)
    connect_counts: dict[str, int] = defaultdict(int)
    for event in events:
        if event.get("type") != "connection":
            continue
        server = str(event.get("server") or "")
        if not server:
            continue
        connect_counts[server] += 1
        if event.get("outcome") == "failed":
            fail_counts[server] += 1
    flaky_servers = [
        {"server": server, "failures": count, "attempts": connect_counts[server]}
        for server, count in sorted(fail_counts.items(), key=lambda item: item[1], reverse=True)
        if count >= 2
    ]
    used_servers = {
        str(event.get("server"))
        for event in events
        if event.get("type") == "call" and event.get("server")
    }
    unused = []
    for profile, servers in load_wrapped_servers().items():
        for server in servers:
            if server not in used_servers:
                unused.append({"profile": profile, "server": server})
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "empty_searches": empty_searches[-40:],
        "undiscovered_calls": undiscovered_calls[-40:],
        "failing_tools": failing_tools,
        "slow_tools": slow_tools,
        "flaky_servers": flaky_servers,
        "unused_wrapped_servers": unused,
    }


def snapshot() -> dict[str, Any]:
    events = dashboard_events()
    return {
        "status": build_status(events),
        "report": build_report(events),
        "analysis": build_analysis(events),
        "window": {
            "days": USAGE_RETENTION_DAYS,
            "limit": DASHBOARD_EVENT_LIMIT,
            "event_count": len(events),
        },
    }


def _split_host_header(value: str) -> tuple[str, str | None] | None:
    """Return (hostname, port or None) from a Host header, or None if it is malformed."""

    if value.startswith("["):
        end = value.find("]")
        if end <= 1:
            return None
        hostname = value[1:end]
        rest = value[end + 1 :]
        if not rest:
            return hostname, None
        if rest.startswith(":") and rest[1:]:
            return hostname, rest[1:]
        return None
    if value.count(":") == 0:
        return value, None
    if value.count(":") == 1:
        hostname, port_text = value.split(":", 1)
        if not hostname or not port_text:
            return None
        return hostname, port_text
    return None


def host_header_allowed(host_header: str | None, port: int) -> bool:
    """Accept only loopback Host values for the bound dashboard port."""

    if host_header is None:
        return False
    value = host_header.strip()
    if not value or any(char.isspace() for char in value):
        return False
    parsed = _split_host_header(value)
    if parsed is None:
        return False
    hostname, port_text = parsed
    if hostname.lower() not in _LOOPBACK_HOSTNAMES:
        return False
    if port_text is None:
        # Browsers omit the port only for the default HTTP port.
        return port == 80
    if not port_text.isdigit():
        return False
    return int(port_text) == port


def usage_fingerprint() -> tuple[int, int, int]:
    directory = usage_dir()
    live = usage_live_dir()
    event_files = list(directory.glob("events-*.jsonl")) if directory.is_dir() else []
    live_files = list(live.glob("*.json")) if live.is_dir() else []
    size = 0
    mtime = 0
    for path in event_files + live_files:
        try:
            stat = path.stat()
        except OSError:
            continue
        size += int(stat.st_size)
        mtime = max(mtime, int(stat.st_mtime_ns))
    return len(event_files) + len(live_files), size, mtime


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "mcptidy-dashboard/0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), format % args)

    def do_GET(self) -> None:  # noqa: N802
        if not self._require_loopback_host():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path in {"/", "/index.html"}:
            self._send_html()
            return
        if path == "/api/status":
            self._send_json(build_status())
            return
        if path == "/api/report":
            self._send_json(build_report())
            return
        if path == "/api/analysis":
            self._send_json(build_analysis())
            return
        if path == "/api/snapshot":
            self._send_json(snapshot())
            return
        if path == "/api/events":
            self._send_sse()
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self._send_security_headers()
            self.end_headers()
            return
        self._send_json({"error": "not found"}, status=404)

    def _require_loopback_host(self) -> bool:
        hosts = self.headers.get_all("Host")
        bound_port = int(self.server.server_address[1])
        if hosts is None or len(hosts) != 1 or not host_header_allowed(hosts[0], bound_port):
            self._send_json({"error": "invalid host"}, status=400)
            return False
        return True

    def _send_security_headers(self) -> None:
        self.send_header("Content-Security-Policy", _CONTENT_SECURITY_POLICY)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_html(self) -> None:
        try:
            body = _HTML_PATH.read_text(encoding="utf-8").encode("utf-8")
        except OSError:
            body = b"<html><body>dashboard.html missing</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self._send_security_headers()
        self.end_headers()
        last = None
        try:
            while True:
                fingerprint = usage_fingerprint()
                if fingerprint != last:
                    payload = json.dumps(snapshot(), ensure_ascii=False)
                    self.wfile.write(f"data: {payload}\n\n".encode())
                    self.wfile.flush()
                    last = fingerprint
                else:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                time.sleep(1)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return


class LocalDashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port: int) -> None:
        super().__init__((DASHBOARD_HOST, port), DashboardHandler)


def serve_dashboard(*, port: int = DEFAULT_PORT, open_browser: bool = True) -> LocalDashboardServer:
    try:
        prune_usage_files()
    except OSError as exc:
        log.debug("dashboard could not prune old usage files (%s)", exc)
    httpd = LocalDashboardServer(port)
    host, bound_port = httpd.server_address[:2]
    url = f"http://{host}:{bound_port}/"
    print(f"mcptidy dashboard: {url}", flush=True)
    print("Bound to localhost only. Press Ctrl+C to stop.", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception as exc:  # pragma: no cover
            log.debug("could not open browser (%s)", exc)
    thread = threading.Thread(target=httpd.serve_forever, name="mcptidy-dashboard", daemon=True)
    thread.start()
    try:
        while thread.is_alive():
            thread.join(timeout=0.5)
    except KeyboardInterrupt:
        print("\nStopping dashboard.", flush=True)
    finally:
        httpd.shutdown()
        httpd.server_close()
    return httpd
