"""Local usage events. Recording never writes to stdout and never raises."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from mcptidy.limits import USAGE_RETENTION_DAYS
from mcptidy.log import get_logger
from mcptidy.paths import append_private_line, ensure_private_dir, usage_dir, usage_live_dir, write_private_file
from mcptidy.redact import redact_upstream_error
from mcptidy.tokens import count_tokens

log = get_logger("mcptidy.monitor")

_QUERY_LIMIT = 240
_ERROR_LIMIT = 160
_FORBIDDEN_KEYS = frozenset(
    {
        "arguments",
        "args",
        "authorization",
        "body",
        "cookie",
        "headers",
        "password",
        "result",
        "result_body",
        "secret",
        "token",
        "tokens",
    }
)

_LOCK = threading.Lock()


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def events_path_for(day: datetime | None = None) -> Path:
    stamp = (day or datetime.now(UTC)).strftime("%Y-%m-%d")
    return usage_dir() / f"events-{stamp}.jsonl"


def event_file_day(path: Path) -> date | None:
    stamp = path.stem.removeprefix("events-")
    try:
        return datetime.strptime(stamp, "%Y-%m-%d").date()
    except ValueError:
        return None


def prune_usage_files(*, now: datetime | None = None, retention_days: int = USAGE_RETENTION_DAYS) -> list[Path]:
    """Delete usage event files older than the retention window. Live snapshots are left alone."""

    directory = usage_dir()
    if not directory.is_dir():
        return []
    today = (now or datetime.now(UTC)).date()
    keep_days = max(1, int(retention_days))
    cutoff = today - timedelta(days=keep_days - 1)
    removed: list[Path] = []
    for path in directory.glob("events-*.jsonl"):
        day = event_file_day(path)
        if day is None or day >= cutoff:
            continue
        try:
            path.unlink()
        except OSError as exc:
            log.debug("could not prune usage file %s (%s)", path, exc)
            continue
        removed.append(path)
    return removed


def live_path_for(pid: int | None = None) -> Path:
    return usage_live_dir() / f"{pid or os.getpid()}.json"


def load_usage_events() -> list[dict[str, Any]]:
    directory = usage_dir()
    if not directory.is_dir():
        return []
    events: list[dict[str, Any]] = []
    for path in sorted(directory.glob("events-*.jsonl")):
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
    return events


def elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))


def result_token_count(text: str) -> int:
    return count_tokens(text).tokens


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _clip_error(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    return _clip(redact_upstream_error(value), limit)


def sanitize_event(event: dict[str, Any]) -> dict[str, Any]:
    """Drop secret-bearing keys. Callers must not pass argument or result bodies."""

    clean: dict[str, Any] = {}
    for key, value in event.items():
        lowered = str(key).lower()
        if lowered in _FORBIDDEN_KEYS:
            continue
        if lowered != "result_tokens" and any(marker in lowered for marker in ("token", "secret", "password")):
            continue
        clean[str(key)] = value
    return clean


class UsageMonitor:
    """Append-only JSONL recorder. Disabled instances are no-ops."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        store_query: bool = True,
        source: str = "serve",
        profile: str | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.store_query = bool(store_query)
        self.source = source
        self.profile = profile
        self.session_id = uuid.uuid4().hex
        self.pid = os.getpid()
        self.started_at = utc_now()
        self._servers: dict[str, dict[str, Any]] = {}
        self._require_search = False

    def configure_runtime(self, *, require_search: bool, servers: list[str]) -> None:
        self._require_search = bool(require_search)
        for name in servers:
            self._servers.setdefault(name, {"status": "starting", "tool_count": 0, "error": None})
        self.write_live()

    def record(self, event: dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            payload = sanitize_event(
                {
                    "ts": utc_now(),
                    "session_id": self.session_id,
                    "source": self.source,
                    **event,
                }
            )
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            with _LOCK:
                try:
                    prune_usage_files()
                except Exception as exc:  # pragma: no cover - pruning must not break recording
                    log.debug("usage monitor skipped pruning (%s)", exc)
                append_private_line(events_path_for(), line)
        except Exception as exc:  # pragma: no cover - disk failures must not break the proxy
            log.debug("usage monitor skipped an event (%s)", exc)

    def connection(
        self,
        server: str,
        outcome: str,
        duration_ms: int,
        tool_count: int,
        *,
        error: str | None = None,
    ) -> None:
        status = "connected" if outcome == "connected" else "unavailable"
        if outcome == "oauth_required":
            status = "oauth_required"
        self._servers[server] = {
            "status": status if outcome != "failed" else "unavailable",
            "tool_count": int(tool_count),
            "error": _clip_error(error, _ERROR_LIMIT),
        }
        if outcome == "connected":
            self._servers[server]["status"] = "connected"
            self._servers[server]["error"] = None
        self.record(
            {
                "type": "connection",
                "server": server,
                "outcome": outcome,
                "duration_ms": int(duration_ms),
                "tool_count": int(tool_count),
                "error": _clip_error(error, _ERROR_LIMIT),
            }
        )
        self.write_live()

    def search(
        self,
        *,
        query: str,
        server: str | None,
        result_count: int,
        latency_ms: int,
        kind: str,
    ) -> None:
        event: dict[str, Any] = {
            "type": "search",
            "kind": kind,
            "server": server,
            "result_count": int(result_count),
            "latency_ms": int(latency_ms),
            "query_stored": self.store_query,
        }
        if self.store_query:
            event["query"] = _clip(query, _QUERY_LIMIT) or ""
        self.record(event)

    def call(
        self,
        *,
        tool_name: str,
        server: str | None,
        tool: str | None,
        outcome: str,
        access: str,
        latency_ms: int,
        result_tokens: int,
        discovered_via_search: bool,
    ) -> None:
        self.record(
            {
                "type": "call",
                "tool_name": tool_name,
                "server": server,
                "tool": tool,
                "outcome": outcome,
                "access": access if access in {"read", "write", "unknown"} else "unknown",
                "latency_ms": int(latency_ms),
                "result_tokens": int(result_tokens),
                "discovered_via_search": bool(discovered_via_search),
            }
        )

    def write_live(self) -> None:
        if not self.enabled:
            return
        try:
            payload = {
                "pid": self.pid,
                "session_id": self.session_id,
                "source": self.source,
                "profile": self.profile,
                "started_at": self.started_at,
                "updated_at": utc_now(),
                "require_search": self._require_search,
                "servers": self._servers,
            }
            ensure_private_dir(usage_live_dir())
            write_private_file(live_path_for(self.pid), json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        except Exception as exc:  # pragma: no cover
            log.debug("usage monitor skipped live status (%s)", exc)

    def close(self) -> None:
        if not self.enabled:
            return
        try:
            path = live_path_for(self.pid)
            if path.is_file():
                path.unlink()
        except Exception as exc:  # pragma: no cover
            log.debug("usage monitor could not clear live status (%s)", exc)


DISABLED_MONITOR = UsageMonitor(enabled=False)
