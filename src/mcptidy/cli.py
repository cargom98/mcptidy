"""mcptidy command-line interface."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from typing import Any

from mcptidy import __version__
from mcptidy.audit import audit_config, format_audit_table
from mcptidy.log import configure_logging, get_logger
from mcptidy.paths import CLIENTS
from mcptidy.redact import redact_upstream_error
from mcptidy.wrap import DEFAULT_MIN_TOOLS, DEFAULT_PROFILE, parse_name_list, unwrap_config, wrap_config

log = get_logger("mcptidy.cli")


def _add_config_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", help="Path to mcp.json (or client equivalent)")
    parser.add_argument("--client", choices=CLIENTS, help="Client whose default config path to use")


def _add_search_monitor_flags(parser: argparse.ArgumentParser, *, wrap: bool = False) -> None:
    require_help = (
        "Write search-first mode into the generated mcptidy serve args (default: on). "
        "Use --no-require-search to opt out"
        if wrap
        else "Reject call_tool until search_tools has returned that tool (default: on). "
        "Use --no-require-search to opt out"
    )
    monitor_help = (
        "Write --monitor into the generated mcptidy serve args (default: on). Use --no-monitor to opt out"
        if wrap
        else "Append local usage events under ~/.mcptidy/usage/ (default: on). Use --no-monitor to opt out"
    )
    parser.add_argument(
        "--require-search",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=require_help,
    )
    parser.add_argument(
        "--monitor",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=monitor_help,
    )
    parser.add_argument(
        "--monitor-no-query",
        action="store_true",
        help="Keep monitoring on and omit search query text from stored events",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcptidy",
        description="Audit MCP tool-list token cost and collapse noisy servers behind two tools.",
    )
    parser.add_argument("--version", action="version", version=f"mcptidy {__version__}")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging. OAuth may then print the full authorize URL, including state",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    audit = sub.add_parser("audit", help="Measure per-server tool counts and token burn")
    _add_config_flags(audit)
    audit.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    audit.add_argument("--timeout", type=float, default=25.0, help="Per-server timeout in seconds")

    wrap = sub.add_parser("wrap", help="Rewrite mcp.json so noisy servers sit behind mcptidy")
    _add_config_flags(wrap)
    wrap.add_argument("--profile", default=DEFAULT_PROFILE, help="Profile name (default: default)")
    wrap.add_argument("--min-tools", type=int, default=DEFAULT_MIN_TOOLS, help="Wrap servers with at least N tools")
    wrap.add_argument("--only", help="Comma-separated server names to wrap")
    wrap.add_argument("--exclude", help="Comma-separated server names to leave untouched")
    wrap.add_argument("--dry-run", action="store_true", help="Print the diff without writing files")
    wrap.add_argument(
        "--mode",
        choices=("bm25", "hybrid"),
        default="hybrid",
        help="Search mode written into the generated mcptidy serve args (default: hybrid). Use --mode bm25 to opt out",
    )
    wrap.add_argument(
        "--pin",
        metavar="VERSION",
        help="Pin the generated uvx launcher to this mcptidy version (default: the running version)",
    )
    wrap.add_argument(
        "--no-pin",
        action="store_true",
        help="Write an unpinned uvx mcptidy launcher instead of pinning to the running version",
    )
    _add_search_monitor_flags(wrap, wrap=True)

    unwrap = sub.add_parser("unwrap", help="Restore the original mcp.json from a saved profile")
    _add_config_flags(unwrap)
    unwrap.add_argument("--profile", default=DEFAULT_PROFILE, help="Profile name (default: default)")
    unwrap.add_argument(
        "--restore-secrets",
        action="store_true",
        help=(
            "Read stored secret values from the OS keychain and write them back into the restored mcp.json. "
            "Default unwrap writes keychain references and leaves secret values in the keychain"
        ),
    )

    serve = sub.add_parser("serve", help="Run the stdio proxy for a wrapped profile")
    serve.add_argument("--profile", required=True, help="Profile written by wrap")
    serve.add_argument(
        "--mode",
        choices=("bm25", "hybrid"),
        default="hybrid",
        help="Ranking mode (default: hybrid). Use --mode bm25 to opt out",
    )
    serve.add_argument(
        "--call-timeout",
        type=float,
        default=None,
        help="Seconds to wait for an upstream tools/call. Default: no timeout. Connect and list stay at 25s",
    )
    _add_search_monitor_flags(serve)

    proxy = sub.add_parser("proxy", help="Proxy one remote HTTP/OAuth MCP server over stdio")
    proxy.add_argument("url", help="Remote MCP server URL")
    proxy.add_argument("--client-id", help="Pre-registered OAuth client id")
    proxy.add_argument("--redirect-port", type=int, help="Loopback port for the OAuth redirect")
    proxy.add_argument("--name", dest="slug", help="Short name for this upstream")
    proxy.add_argument(
        "--mode",
        choices=("bm25", "hybrid"),
        default="hybrid",
        help="Ranking mode (default: hybrid). Use --mode bm25 to opt out",
    )
    proxy.add_argument("--no-oauth", action="store_true", help="Skip OAuth and connect without browser login")
    proxy.add_argument(
        "--call-timeout",
        type=float,
        default=None,
        help="Seconds to wait for an upstream tools/call. Default: no timeout. Connect and list stay at 25s",
    )
    _add_search_monitor_flags(proxy)

    dashboard = sub.add_parser("dashboard", help="Serve a localhost usage dashboard")
    dashboard.add_argument("--port", type=int, default=8787, help="Loopback port (default: 8787)")
    dashboard.add_argument("--no-browser", action="store_true", help="Do not open a browser window")

    setup = sub.add_parser(
        "setup",
        help="Open a localhost page that lists mcp.json servers, connects each one, and wraps the enabled selection",
    )
    _add_config_flags(setup)
    setup.add_argument(
        "--profile",
        default=DEFAULT_PROFILE,
        help="Profile name used for keychain references (default: default)",
    )
    setup.add_argument("--port", type=int, default=8788, help="Loopback port (default: 8788)")
    setup.add_argument("--timeout", type=float, default=25.0, help="Per-server connect timeout in seconds")
    setup.add_argument("--no-browser", action="store_true", help="Do not open a browser window")

    auth = sub.add_parser("auth", help="Inspect or clear stored OAuth sessions")
    auth_sub = auth.add_subparsers(dest="auth_command", required=True)
    auth_sub.add_parser("status", help="Show stored OAuth targets")
    logout = auth_sub.add_parser(
        "logout",
        help="Delete stored OAuth tokens for one target. Other targets stay signed in",
    )
    logout.add_argument("target", help="Proxy slug, server name, or URL")

    secrets_parser = sub.add_parser(
        "secrets",
        help="List, delete, or replace secrets stored by mcptidy in the OS keychain",
    )
    secrets_sub = secrets_parser.add_subparsers(dest="secrets_command", required=True)
    secrets_list = secrets_sub.add_parser(
        "list",
        help="Show stored secret references. Secret values are never printed",
    )
    secrets_list.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    secrets_list.add_argument("--profile", help="Profile name used to reconstruct API-key references")
    secrets_list.add_argument("--config", help="mcp.json path used to reconstruct API-key references")
    secrets_delete = secrets_sub.add_parser(
        "delete",
        help="Delete one stored secret, or all mcptidy secrets with --all --yes",
    )
    secrets_delete.add_argument("ref", nargs="?", help="Keychain reference, account name, or OAuth target")
    secrets_delete.add_argument(
        "--all",
        action="store_true",
        help="Delete every secret mcptidy stored, including API keys and OAuth sessions",
    )
    secrets_delete.add_argument(
        "--yes",
        action="store_true",
        help="Confirm a destructive delete-all. Required with --all",
    )
    secrets_delete.add_argument("--profile", help="Profile name used to reconstruct API-key references")
    secrets_delete.add_argument("--config", help="mcp.json path used to reconstruct API-key references")
    secrets_update = secrets_sub.add_parser(
        "update",
        help="Replace one stored API-key secret. The new value is read from a prompt or stdin and never printed",
    )
    secrets_update.add_argument("ref", help="Keychain reference or account name")
    secrets_update.add_argument(
        "--stdin",
        action="store_true",
        help="Read the replacement secret from stdin instead of a hidden prompt",
    )
    secrets_update.add_argument("--profile", help="Profile name used to reconstruct API-key references")
    secrets_update.add_argument("--config", help="mcp.json path used to reconstruct API-key references")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(logging.DEBUG if getattr(args, "verbose", False) else logging.INFO)
    try:
        if args.command == "audit":
            return asyncio.run(_cmd_audit(args))
        if args.command == "wrap":
            return asyncio.run(_cmd_wrap(args))
        if args.command == "unwrap":
            return _cmd_unwrap(args)
        if args.command == "serve":
            return asyncio.run(_cmd_serve(args))
        if args.command == "proxy":
            return asyncio.run(_cmd_proxy(args))
        if args.command == "auth":
            return _cmd_auth(args)
        if args.command == "dashboard":
            return _cmd_dashboard(args)
        if args.command == "setup":
            return _cmd_setup(args)
        if args.command == "secrets":
            return _cmd_secrets(args)
    except BrokenPipeError:
        return 0
    except Exception as exc:
        print(f"mcptidy: {redact_upstream_error(str(exc))}", file=sys.stderr)
        return 1
    parser.error(f"unknown command {args.command}")
    return 2


async def _cmd_audit(args: argparse.Namespace) -> int:
    report = await audit_config(config_path=args.config, client=args.client, timeout=args.timeout)
    if args.json:
        json.dump(report, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(format_audit_table(report))
    return 0


async def _cmd_wrap(args: argparse.Namespace) -> int:
    if args.no_pin and args.pin:
        raise RuntimeError("pass either --pin VERSION or --no-pin, not both")
    result = await wrap_config(
        config_path=args.config,
        client=args.client,
        profile=args.profile,
        min_tools=args.min_tools,
        only=parse_name_list(args.only),
        exclude=parse_name_list(args.exclude),
        dry_run=args.dry_run,
        require_search=args.require_search,
        monitor=args.monitor,
        monitor_no_query=args.monitor_no_query,
        mode=args.mode,
        pin=not args.no_pin,
        pin_version=args.pin,
    )
    from mcptidy.wrap import format_kept_reasons

    reasons = result.get("kept_reasons") or {}
    kept_text = format_kept_reasons(list(reasons) or list(result["kept"]), reasons)
    if args.dry_run:
        sys.stdout.write(result["diff"] or "(no diff)\n")
        sys.stdout.write("\nResulting mcp.json:\n")
        sys.stdout.write(json.dumps(result["mcp_json"], indent=2, ensure_ascii=False) + "\n")
        if kept_text:
            sys.stdout.write("\n" + kept_text + "\n")
        return 0
    action = "Added" if result.get("rewrapped") else "Wrapped"
    print(f"{action} {', '.join(result['wrapped'])} using profile {result['profile']!r}.")
    print(f"Backup: {result['backup_path']}")
    print(f"Profile: {result['profile_path']}")
    if kept_text:
        print(kept_text)
    elif result["kept"]:
        print(f"Left unwrapped: {', '.join(result['kept'])}")
    print("Restart your MCP client so it picks up the new mcp.json.")
    return 0


def _cmd_unwrap(args: argparse.Namespace) -> int:
    result = unwrap_config(
        config_path=args.config,
        client=args.client,
        profile=args.profile,
        restore_secrets=bool(args.restore_secrets),
    )
    print(f"Restored {result['config']} from profile {result['profile']!r}.")
    if result.get("secrets_restored"):
        print(
            "Original secret values were restored from the OS keychain into the config. "
            "Profiles and backups still keep keychain references."
        )
    elif result.get("secrets_as_references"):
        print(
            "API keys and other secrets stayed in the OS keychain. "
            "The restored config contains keychain references, not secret values."
        )
    return 0


async def _cmd_serve(args: argparse.Namespace) -> int:
    from mcptidy.runtime import ProxyRuntime, run_stdio, selection_from_profile, servers_from_profile

    servers = servers_from_profile(args.profile)
    selection = selection_from_profile(args.profile)
    runtime = ProxyRuntime(
        servers,
        mode=args.mode,
        oauth=True,
        require_search=args.require_search,
        monitor=_monitor_from_args(args, source="serve", profile=args.profile),
        enabled_tools=selection.enabled_tools,
        disabled_tools=selection.disabled_tools,
        call_timeout=_call_timeout_from_args(args),
    )
    await run_stdio(runtime)
    return 0


async def _cmd_proxy(args: argparse.Namespace) -> int:
    from mcptidy.config import parse_server
    from mcptidy.runtime import ProxyRuntime, run_stdio

    slug = args.slug or _slug_from_url(args.url)
    spec = parse_server(slug, {"url": args.url})
    runtime = ProxyRuntime(
        {slug: spec},
        mode=args.mode,
        oauth=not args.no_oauth,
        client_id=args.client_id,
        redirect_port=args.redirect_port,
        target_name=slug,
        require_search=args.require_search,
        monitor=_monitor_from_args(args, source="proxy", profile=slug),
        call_timeout=_call_timeout_from_args(args),
    )
    await run_stdio(runtime)
    return 0


def _call_timeout_from_args(args: argparse.Namespace) -> float | None:
    value = getattr(args, "call_timeout", None)
    if value is None:
        return None
    timeout = float(value)
    if timeout <= 0:
        raise RuntimeError("--call-timeout must be greater than 0")
    return timeout


def _monitor_from_args(args: argparse.Namespace, *, source: str, profile: str | None):
    from mcptidy.monitor import UsageMonitor

    # --monitor-no-query keeps monitoring on even if --no-monitor was also passed.
    enabled = bool(getattr(args, "monitor", True) or getattr(args, "monitor_no_query", False))
    store_query = not bool(getattr(args, "monitor_no_query", False))
    return UsageMonitor(enabled=enabled, store_query=store_query, source=source, profile=profile)


def _cmd_dashboard(args: argparse.Namespace) -> int:
    from mcptidy.dashboard import serve_dashboard

    serve_dashboard(port=args.port, open_browser=not args.no_browser)
    return 0


def _cmd_setup(args: argparse.Namespace) -> int:
    from mcptidy.keychain import KeychainUnavailable, assert_secure_keyring
    from mcptidy.setup import serve_setup

    try:
        assert_secure_keyring()
    except KeychainUnavailable as exc:
        print(redact_upstream_error(str(exc)), file=sys.stderr)
        return 1
    serve_setup(
        config_path=args.config,
        client=args.client,
        profile=args.profile,
        port=args.port,
        timeout=args.timeout,
        open_browser=not args.no_browser,
    )
    return 0


def _cmd_auth(args: argparse.Namespace) -> int:
    from mcptidy.keychain import KeychainUnavailable, assert_secure_keyring
    from mcptidy.oauth_store import KeyringOAuthStore

    try:
        assert_secure_keyring()
    except KeychainUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    store = KeyringOAuthStore()
    if args.auth_command == "status":
        targets = store.list_targets()
        if not targets:
            print("No OAuth targets stored in the OS keychain.")
            return 0
        for target in targets:
            url = store.target_url(target) or "(url unknown)"
            print(f"{target}\t{url}")
        return 0
    if args.auth_command == "logout":
        return _logout(store, args.target)
    return 2


def _logout(store: Any, target: str) -> int:
    targets = store.list_targets()
    matched = [item for item in targets if item == target or store.target_url(item) == target]
    if not matched and target in targets:
        matched = [target]
    urls: set[str] = set()
    if "://" in target:
        urls.add(target)
    if not matched:
        # Still drop any target key the user named.
        store.forget_target(target)
        if urls:
            store.forget_oauth_for_urls(urls)
        print(f"No stored session matched {target!r}; removed any leftover keychain alias.")
        return 0
    for item in matched:
        url = store.target_url(item)
        if url:
            urls.add(url)
        store.forget_target(item)
        print(f"Logged out {item}.")
    cleared = store.forget_oauth_for_urls(urls)
    if cleared:
        print(f"Cleared {len(cleared)} OAuth secret(s) for the matched target.")
    else:
        print("No OAuth token blobs matched that target.")
    return 0


def _cmd_secrets(args: argparse.Namespace) -> int:
    from mcptidy.keychain import KeychainUnavailable, assert_secure_keyring
    from mcptidy.secret_admin import (
        SecretAdminError,
        delete_all_stored_secrets,
        delete_stored_secret,
        format_secret_table,
        list_stored_secrets,
        public_secret_list,
        update_stored_secret,
    )

    try:
        assert_secure_keyring()
    except KeychainUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        if args.secrets_command == "list":
            if args.json:
                json.dump(
                    public_secret_list(profile=args.profile, config_path=args.config),
                    sys.stdout,
                    indent=2,
                )
                sys.stdout.write("\n")
            else:
                sys.stdout.write(
                    format_secret_table(list_stored_secrets(profile=args.profile, config_path=args.config))
                )
            return 0
        if args.secrets_command == "delete":
            if args.all:
                if args.ref:
                    print("mcptidy: pass either a secret reference or --all, not both.", file=sys.stderr)
                    return 2
                if not args.yes:
                    listed = list_stored_secrets(profile=args.profile, config_path=args.config)
                    sys.stdout.write(format_secret_table(listed))
                    print(
                        "Refusing to delete all stored secrets without confirmation. Re-run with --all --yes.",
                        file=sys.stderr,
                    )
                    return 2
                result = delete_all_stored_secrets(
                    confirm=True,
                    profile=args.profile,
                    config_path=args.config,
                )
                print(f"Deleted {result['deleted_count']} stored secret(s).")
                print(result["note"])
                return 0
            if not args.ref:
                print("mcptidy: secrets delete needs a reference, or --all --yes.", file=sys.stderr)
                return 2
            result = delete_stored_secret(args.ref, profile=args.profile, config_path=args.config)
            print(f"Deleted {result['ref']}.")
            print(result["note"])
            return 0
        if args.secrets_command == "update":
            value = _read_replacement_secret(stdin=bool(args.stdin))
            result = update_stored_secret(
                args.ref,
                value,
                profile=args.profile,
                config_path=args.config,
            )
            print(f"Updated {result['ref']}.")
            print(result["note"])
            return 0
    except SecretAdminError as exc:
        print(f"mcptidy: {exc}", file=sys.stderr)
        return 1
    except KeychainUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 2


def _read_replacement_secret(*, stdin: bool) -> str:
    if stdin:
        value = sys.stdin.read()
    else:
        import getpass

        value = getpass.getpass("New secret: ")
    if value.endswith("\n"):
        value = value[:-1]
    if value.endswith("\r"):
        value = value[:-1]
    if value == "":
        raise RuntimeError("A replacement secret value is required.")
    return value


def _slug_from_url(url: str) -> str:
    from urllib.parse import urlparse

    host = urlparse(url).hostname or "remote"
    return "".join(ch if ch.isalnum() else "-" for ch in host).strip("-") or "remote"


if __name__ == "__main__":
    raise SystemExit(main())
