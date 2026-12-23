"""Localhost first-run setup page: list configured MCP servers and connect each one."""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mcptidy.auth_detect import probe_http_auth_challenge
from mcptidy.config import McpConfig, ServerSpec, is_mcptidy_entry, parse_server, resolve_config
from mcptidy.dashboard import host_header_allowed
from mcptidy.keychain import KeychainUnavailable, assert_secure_keyring, get_secret, set_secret
from mcptidy.log import get_logger
from mcptidy.oauth_store import KeyringOAuthStore
from mcptidy.redact import redact_upstream_error
from mcptidy.secrets import (
    apply_header_prefix,
    is_keychain_ref,
    is_secret_field,
    resolve_secret_value,
    secret_account,
)
from mcptidy.upstream import DEFAULT_TIMEOUT, connect_spec, list_all_tools
from mcptidy.wrap import DEFAULT_PROFILE

log = get_logger("mcptidy.setup")

SETUP_HOST = "127.0.0.1"
DEFAULT_PORT = 8788
_HTML_PATH = Path(__file__).with_name("setup.html")
_LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
_MAX_BODY = 16_384
_PROBE_TIMEOUT = 3.0

_FASTMCP_KEY_LIMITATION = (
    "A key saved by fastmcp-apikey-oauth is not reused yet. That package has no "
    "supported public keychain read API. Enter the key here so mcptidy can store "
    "it under its own keychain reference."
)


class SetupError(Exception):
    """Setup could not list or connect a server."""


def credential_slots(spec: ServerSpec) -> list[dict[str, Any]]:
    """Return API-key injection slots for a server. Secret values are omitted."""

    slots: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(inject: str, name: str, field: str, prefix: str | None = None) -> None:
        key = (inject, name)
        if not name or key in seen:
            return
        seen.add(key)
        item: dict[str, Any] = {"inject": inject, "name": name, "field": field}
        if prefix:
            item["prefix"] = prefix
        slots.append(item)

    auth = spec.auth if isinstance(spec.auth, dict) else None
    launcher_auth = None
    if spec.launcher and isinstance(spec.launcher.get("auth"), dict):
        launcher_auth = spec.launcher["auth"]
    source_auth = launcher_auth or auth
    if isinstance(source_auth, dict) and str(source_auth.get("kind") or "api_key") == "api_key":
        credentials = source_auth.get("credentials")
        if isinstance(credentials, list):
            for item in credentials:
                if not isinstance(item, dict):
                    continue
                inject = str(item.get("inject") or "")
                name = str(item.get("name") or "")
                field = "env" if inject == "env" else "headers"
                prefix = item.get("prefix")
                _add(inject, name, field, str(prefix) if prefix else None)
        elif str(source_auth.get("inject") or "") == "env":
            for env_var in source_auth.get("env_vars") or []:
                _add("env", str(env_var), "env")
        elif str(source_auth.get("inject") or "") == "header":
            header = str(source_auth.get("header") or "Authorization")
            prefix = source_auth.get("header_prefix")
            _add("header", header, "headers", str(prefix) if prefix else None)

    raw = spec.source_raw or spec.raw
    for field in ("env", "headers", "envHttpHeaders"):
        mapping = None
        if field == "env":
            mapping = spec.env or (raw.get("env") if isinstance(raw, dict) else None)
        elif field == "headers":
            mapping = spec.headers or (raw.get("headers") if isinstance(raw, dict) else None)
        else:
            mapping = raw.get("envHttpHeaders") if isinstance(raw, dict) else None
        if not isinstance(mapping, dict):
            continue
        inject = "env" if field == "env" else "header"
        store_field = "env" if field == "env" else "headers"
        for name, value in mapping.items():
            if is_keychain_ref(value) or is_secret_field(store_field, str(name), value):
                prefix = None
                if inject == "header" and str(name).lower() == "authorization":
                    prefix = "Bearer"
                _add(inject, str(name), store_field, prefix)
    return slots


def classify_auth_from_config(spec: ServerSpec) -> str | None:
    """Classify from config alone. HTTP servers without API-key config need a probe."""

    if credential_slots(spec):
        return "api_key"
    if spec.is_http:
        return None
    return "none"


def _account_for(profile: str, server: str, slot: dict[str, Any]) -> str:
    return secret_account(profile, server, str(slot["field"]), str(slot["name"]))


def saved_mcptidy_api_keys(spec: ServerSpec, profile: str) -> bool:
    slots = credential_slots(spec)
    if not slots:
        return False
    try:
        assert_secure_keyring()
    except KeychainUnavailable:
        raise
    for slot in slots:
        if get_secret(_account_for(profile, spec.name, slot)) is None:
            return False
    return True


def _plaintext_config_value(spec: ServerSpec, slot: dict[str, Any]) -> str | None:
    field = str(slot["field"])
    name = str(slot["name"])
    mapping: dict[str, Any] | None = None
    if field == "env":
        mapping = spec.env
    else:
        mapping = spec.headers
    if not isinstance(mapping, dict):
        return None
    value = mapping.get(name)
    if value is None or is_keychain_ref(value):
        return None
    text = str(value)
    return text or None


def _config_or_keychain_value(spec: ServerSpec, profile: str, slot: dict[str, Any]) -> str | None:
    stored = get_secret(_account_for(profile, spec.name, slot))
    if stored:
        return stored
    raw = spec.raw if isinstance(spec.raw, dict) else {}
    field = str(slot["field"])
    name = str(slot["name"])
    mapping = raw.get(field) if field == "env" else (raw.get("headers") or raw.get("envHttpHeaders"))
    if isinstance(mapping, dict) and is_keychain_ref(mapping.get(name)):
        resolved = resolve_secret_value(mapping.get(name))
        return str(resolved) if resolved else None
    return _plaintext_config_value(spec, slot)


def store_api_keys(spec: ServerSpec, profile: str, values: dict[str, str]) -> None:
    """Write API keys to the OS keychain under mcptidy references. Never writes a file."""

    assert_secure_keyring()
    slots = credential_slots(spec)
    if not slots:
        raise SetupError(f"Server {spec.name!r} is not classified as an API-key server")
    for slot in slots:
        name = str(slot["name"])
        value = values.get(name)
        if value is None and len(slots) == 1:
            value = values.get("key")
        if value is None or str(value).strip() == "":
            raise SetupError(f"API key for {name} is required")
        account = _account_for(profile, spec.name, slot)
        secret = str(value)
        set_secret(account, secret)
        if get_secret(account) != secret:
            raise KeychainUnavailable(
                "OS keychain did not persist the secret. "
                "mcptidy will not store secrets in a plaintext file."
            )


def spec_for_connect(
    spec: ServerSpec,
    profile: str,
    *,
    api_keys: dict[str, str] | None = None,
) -> ServerSpec:
    raw = json.loads(json.dumps(spec.raw))
    slots = credential_slots(spec)
    provided = api_keys or {}
    for slot in slots:
        name = str(slot["name"])
        value = provided.get(name)
        if value is None and len(slots) == 1:
            value = provided.get("key")
        if not value:
            value = _config_or_keychain_value(spec, profile, slot)
        if not value:
            raise SetupError(f"API key for {name} is required")
        if slot["inject"] == "env":
            env = dict(raw.get("env") or {})
            env[name] = value
            raw["env"] = env
        else:
            headers = dict(raw.get("headers") or raw.get("envHttpHeaders") or {})
            headers[name] = apply_header_prefix(str(value), slot.get("prefix"))
            raw["headers"] = headers
    if spec.auth and "auth" not in raw:
        raw["auth"] = spec.auth
    return parse_server(spec.name, raw)


class SetupSession:
    def __init__(
        self,
        config: McpConfig,
        *,
        profile: str = DEFAULT_PROFILE,
        timeout: float = DEFAULT_TIMEOUT,
        open_browser: bool = True,
    ) -> None:
        self.config = config
        self.profile = profile
        self.timeout = timeout
        self.open_browser = open_browser
        self.csrf_token = secrets.token_urlsafe(32)
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}

    def discovered_servers(self) -> dict[str, ServerSpec]:
        return {
            name: spec
            for name, spec in self.config.servers.items()
            if not is_mcptidy_entry(name, spec)
        }

    def _server_payload(self, spec: ServerSpec, auth: str) -> dict[str, Any]:
        state = self._state.get(spec.name) or {}
        status = str(state.get("status") or "disconnected")
        payload: dict[str, Any] = {
            "name": spec.name,
            "transport": spec.transport,
            "auth": auth,
            "status": status,
            "launcher": bool(spec.launcher),
            "tool_count": state.get("tool_count"),
            "error": state.get("error"),
            "credential_fields": [str(slot["name"]) for slot in credential_slots(spec)],
        }
        if spec.launcher:
            payload["limitation"] = _FASTMCP_KEY_LIMITATION
        return payload

    async def classify_server(self, spec: ServerSpec) -> str:
        known = classify_auth_from_config(spec)
        if known is not None:
            return known
        challenged = await probe_http_auth_challenge(
            spec.url or "",
            timeout=min(self.timeout, _PROBE_TIMEOUT),
            headers=spec.headers or None,
        )
        return "oauth" if challenged else "none"

    async def list_servers(self) -> dict[str, Any]:
        servers: list[dict[str, Any]] = []
        store = KeyringOAuthStore()
        for spec in self.discovered_servers().values():
            auth = await self.classify_server(spec)
            with self._lock:
                current = self._state.get(spec.name) or {}
                if current.get("status") != "connected":
                    if auth == "api_key" and saved_mcptidy_api_keys(spec, self.profile):
                        self._state[spec.name] = {"status": "connected", "tool_count": current.get("tool_count")}
                    elif auth == "oauth" and spec.url and store.has_tokens_for_url(spec.url):
                        self._state[spec.name] = {"status": "connected", "tool_count": current.get("tool_count")}
            servers.append(self._server_payload(spec, auth))
        return {
            "config": str(self.config.path),
            "profile": self.profile,
            "servers": servers,
            "csrf_token": self.csrf_token,
            "fastmcp_apikey_oauth_keys_reused": False,
            "limitation": _FASTMCP_KEY_LIMITATION,
        }

    def _mark(self, name: str, **fields: Any) -> None:
        with self._lock:
            current = dict(self._state.get(name) or {})
            current.update(fields)
            self._state[name] = current

    async def connect_server(
        self,
        name: str,
        *,
        api_keys: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        servers = self.discovered_servers()
        spec = servers.get(name)
        if spec is None:
            raise SetupError(f"Unknown server {name!r}")
        auth = await self.classify_server(spec)
        try:
            if auth == "api_key":
                if api_keys:
                    store_api_keys(spec, self.profile, api_keys)
                elif not saved_mcptidy_api_keys(spec, self.profile) and not all(
                    _config_or_keychain_value(spec, self.profile, slot) for slot in credential_slots(spec)
                ):
                    self._mark(name, status="needs_key", error=None)
                    payload = self._server_payload(spec, auth)
                    payload["needs_key"] = True
                    return payload
                connect_spec_ready = spec_for_connect(spec, self.profile, api_keys=api_keys)
                tool_count = await self._connect_and_count(connect_spec_ready, oauth=False)
            elif auth == "oauth":
                store = KeyringOAuthStore()
                saved = bool(spec.url and store.has_tokens_for_url(spec.url))
                tool_count = await self._connect_oauth(spec, store, reuse_only=saved)
            else:
                tool_count = await self._connect_and_count(spec, oauth=False)
        except (KeychainUnavailable, SetupError):
            raise
        except Exception as exc:
            message = redact_upstream_error(str(exc))
            self._mark(name, status="error", error=message, tool_count=None)
            return self._server_payload(spec, auth)
        self._mark(name, status="connected", error=None, tool_count=tool_count)
        return self._server_payload(spec, auth)

    async def _connect_and_count(self, spec: ServerSpec, *, oauth: bool, open_browser: bool | None = None) -> int:
        store = KeyringOAuthStore() if oauth else None
        browser = self.open_browser if open_browser is None else open_browser
        async with connect_spec(
            spec,
            timeout=self.timeout,
            oauth=oauth,
            store=store,
            open_browser=browser,
        ) as client:
            listed = await asyncio.wait_for(list_all_tools(client), timeout=self.timeout)
            return len(listed)

    async def _connect_oauth(self, spec: ServerSpec, store: KeyringOAuthStore, *, reuse_only: bool) -> int:
        if reuse_only:
            try:
                count = await self._connect_and_count(spec, oauth=True, open_browser=False)
                if spec.url:
                    store.remember_target(spec.name, spec.url)
                return count
            except Exception:
                log.info("%s stored OAuth session could not be reused; starting browser login", spec.name)
        count = await self._connect_and_count(spec, oauth=True, open_browser=self.open_browser)
        if spec.url:
            store.remember_target(spec.name, spec.url)
        return count


def origin_allowed(origin: str | None, port: int) -> bool:
    if origin is None or origin == "":
        return True
    parsed = urlparse(origin)
    if parsed.scheme != "http":
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname not in _LOOPBACK_HOSTNAMES:
        return False
    origin_port = parsed.port or 80
    return origin_port == port


class SetupHandler(BaseHTTPRequestHandler):
    server_version = "mcptidy-setup/0"
    session: SetupSession

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), format % args)

    def do_GET(self) -> None:  # noqa: N802
        if not self._require_loopback_host():
            return
        parsed = urlparse(self.path)
        if parsed.path in {"/", "/index.html"}:
            self._send_html()
            return
        if parsed.path == "/api/servers":
            payload = asyncio.run(self.session.list_servers())
            self._send_json(payload)
            return
        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self._send_security_headers()
            self.end_headers()
            return
        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        if not self._require_loopback_host():
            return
        if not self._require_csrf():
            return
        parsed = urlparse(self.path)
        try:
            body = self._read_json()
        except SetupError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        name = str(body.get("server") or "")
        try:
            if parsed.path == "/api/connect":
                payload = asyncio.run(self.session.connect_server(name))
                self._send_json(payload)
                return
            if parsed.path == "/api/key":
                keys = body.get("keys")
                if not isinstance(keys, dict):
                    key = body.get("key")
                    keys = {"key": str(key)} if key is not None else {}
                cleaned = {str(k): str(v) for k, v in keys.items()}
                payload = asyncio.run(self.session.connect_server(name, api_keys=cleaned))
                self._send_json(payload)
                return
        except KeychainUnavailable as exc:
            self._send_json({"error": str(exc)}, status=503)
            return
        except SetupError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        self._send_json({"error": "not found"}, status=404)

    def _require_loopback_host(self) -> bool:
        hosts = self.headers.get_all("Host")
        bound_port = int(self.server.server_address[1])
        if hosts is None or len(hosts) != 1 or not host_header_allowed(hosts[0], bound_port):
            self._send_json({"error": "invalid host"}, status=400)
            return False
        return True

    def _require_csrf(self) -> bool:
        bound_port = int(self.server.server_address[1])
        origin = self.headers.get("Origin")
        if origin and not origin_allowed(origin, bound_port):
            self._send_json({"error": "cross-site request rejected"}, status=403)
            return False
        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site == "cross-site":
            self._send_json({"error": "cross-site request rejected"}, status=403)
            return False
        token = self.headers.get("X-CSRF-Token") or ""
        if not secrets.compare_digest(token, self.session.csrf_token):
            self._send_json({"error": "cross-site request rejected"}, status=403)
            return False
        return True

    def _read_json(self) -> dict[str, Any]:
        length_text = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_text)
        except ValueError as exc:
            raise SetupError("invalid content length") from exc
        if length < 0 or length > _MAX_BODY:
            raise SetupError("request body is too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SetupError("request body must be JSON") from exc
        if not isinstance(payload, dict):
            raise SetupError("request body must be a JSON object")
        return payload

    def _send_security_headers(self) -> None:
        self.send_header("Content-Security-Policy", _CONTENT_SECURITY_POLICY)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_html(self) -> None:
        try:
            html = _HTML_PATH.read_text(encoding="utf-8")
        except OSError:
            html = "<html><body>setup.html missing</body></html>"
        html = html.replace("{{CSRF_TOKEN}}", self.session.csrf_token)
        body = html.encode("utf-8")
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


class LocalSetupServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, session: SetupSession, port: int) -> None:
        handler = type("BoundSetupHandler", (SetupHandler,), {"session": session})
        super().__init__((SETUP_HOST, port), handler)
        self.session = session


def serve_setup(
    *,
    config_path: str | None = None,
    client: str | None = None,
    profile: str = DEFAULT_PROFILE,
    port: int = DEFAULT_PORT,
    timeout: float = DEFAULT_TIMEOUT,
    open_browser: bool = True,
) -> LocalSetupServer:
    assert_secure_keyring()
    config = resolve_config(config_path, client)
    session = SetupSession(config, profile=profile, timeout=timeout, open_browser=open_browser)
    httpd = LocalSetupServer(session, port)
    host, bound_port = httpd.server_address[:2]
    url = f"http://{host}:{bound_port}/"
    print(f"mcptidy setup: {url}", flush=True)
    print("Bound to localhost only. Connect each server, then wrap separately. Press Ctrl+C to stop.", flush=True)
    print(_FASTMCP_KEY_LIMITATION, flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception as exc:  # pragma: no cover
            log.debug("could not open browser (%s)", exc)
    thread = threading.Thread(target=httpd.serve_forever, name="mcptidy-setup", daemon=True)
    thread.start()
    try:
        while thread.is_alive():
            thread.join(timeout=0.5)
    except KeyboardInterrupt:
        print("\nStopping setup.", flush=True)
    finally:
        httpd.shutdown()
        httpd.server_close()
    return httpd
