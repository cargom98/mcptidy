# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.6.0] - 2026-12-29

This release pins the wrap launcher, reports tool failures as MCP errors, and moves more secrets into the OS keychain.

`wrap` and setup wrap now write a pinned gateway such as `mcptidy==0.6.0` into `mcp.json`. Re-run wrap after upgrading to move that pin. `call_tool` returns upstream tool errors and mcptidy's own failures as MCP errors (`isError: true`). Upstream `tools/call` has no timeout by default, so a slow tool can finish; pass `--call-timeout SECONDS` to set a limit. Wrap also moves secret-like `args` values and URL query parameters into the OS keychain. `unwrap --restore-secrets` writes the original secret values back into `mcp.json`.

Behavior changes:

- The wrap launcher is pinned to the running mcptidy version.
- `call_tool` errors are returned as MCP errors.
- Tool calls have no default timeout.
- Secret-like args and URL query values are stored in the OS keychain.

### Fixed

- `call_tool` now returns upstream tool errors as MCP errors (`isError: true`) instead of a successful text result. mcptidy's own failures — unknown, disabled, or blocked tools, bad arguments, unavailable servers, and upstream exceptions — are reported the same way. Error detection reads `is_error` only.
- The 25s timeout now applies to connect, initialize, and `tools/list` only. Upstream `tools/call` has no timeout by default, so slow tools are no longer cut off at 25s. Pass `--call-timeout SECONDS` on `serve` or `proxy` to set a call limit.
- A bare `call_tool` name now resolves against enabled tools first. If another server's copy is disabled, the enabled copy still runs. A bare name shared by more than one enabled server returns an ambiguity error that lists the `server/tool` options. A bare name is refused as disabled only when every matching copy is disabled.
- `call_tool` now passes upstream content blocks through, including images, audio, and embedded resources. When a result has both structured content and text content, both are returned.

### Added

- `mcptidy unwrap --restore-secrets` reads original secret values from the OS keychain (service `mcptidy`) and writes them back into the restored `mcp.json`. Plain `unwrap` still writes keychain references. The option can be run again from a saved profile after a default unwrap, including when `mcp.json` is already unwrapped and still holds those references.
- `mcptidy wrap --pin VERSION` pins the generated `uvx` launcher to that version. `mcptidy wrap --no-pin` writes the legacy unpinned `mcptidy` launcher.

### Changed

- **Behavior change:** `wrap` and setup wrap pin the gateway in `mcp.json` to the running mcptidy version, for example `uvx` args starting with `mcptidy==0.6.0`. Re-run wrap after upgrading to move the pin. Existing unpinned `uvx mcptidy serve` entries still unwrap, re-wrap, and count as the gateway.

### Security

- `--restore-secrets` fails closed if the OS keychain is unavailable or a referenced secret is missing. Unwrap then leaves the current config unchanged, writes no partial or plaintext fallback file, and does not print secret values. Profiles and backups continue to store keychain references. Restored configs keep the existing atomic, user-only writes.
- Pinning the wrap launcher keeps the MCP client on the release that wrote `mcp.json`. A later PyPI release is not started until wrap rewrites the pin. Gateway detection accepts pinned requirements, `@VERSION` pins, `[fastmcp]` extras, `uvx --from`, `uv tool run`, `python -m mcptidy`, and legacy unpinned `uvx mcptidy` launchers.
- Wrap also moves secret-like `args` values and URL query parameters into the OS keychain. Profiles, backups, and default unwrap output keep `mcptidy-keychain:` references for `--api-key=`, `--token`, `--header` authorization values, token-shaped positional args, and query names such as `api_key`, `token`, `access_token`, and `key`. Ordinary flags such as `--count` and `--prefix`, file paths, and non-secret query parameters stay unchanged. `unwrap --restore-secrets` restores those values. URL validation errors, CLI errors, and stdio child stderr hide query and `--flag` secret values.
- `wrap --dry-run` prints a redacted diff and resulting config. Env, header, args, and URL query secrets appear as keychain references, never as plaintext values. Dry-run still writes nothing and does not need the OS keychain.

## [0.5.0] - 2026-12-24

This release adds commands and setup-page controls for secrets stored by mcptidy in the OS keychain.

`mcptidy secrets list` shows references only. `secrets delete` removes one secret, `secrets delete --all --yes` clears API-key secrets and OAuth sessions, and `secrets update` replaces an API-key secret from a hidden prompt or stdin. Secret values are never printed.

The localhost setup page lists stored secret references and can delete one secret, delete all stored secrets after confirmation, or replace an API-key secret.

### Added

- `mcptidy secrets list`, `mcptidy secrets delete`, `mcptidy secrets delete --all --yes`, and `mcptidy secrets update` manage secrets stored by mcptidy in the OS keychain. List output shows references only. Delete-all clears API-key secrets and OAuth sessions and requires `--yes`. Update reads the replacement value from a hidden prompt or stdin and never prints it.
- The localhost setup page lists stored secret references and can delete one secret, delete all stored secrets after confirmation, or replace an API-key secret. Secret values are not returned. The new endpoints keep the existing loopback Host, CSRF, and cross-site checks.

### Security

- Secret list, delete, and update stay fail-closed on the OS keychain. A missing keychain stops the command and writes no plaintext secret file. Deleting a secret does not rewrite `mcp.json` or profiles into plaintext; existing keychain references remain, and the server cannot authenticate until the secret is stored again.
- Keys saved only by fastmcp-apikey-oauth stay out of scope. mcptidy does not import that package's private helpers or delete its private keychain entries.

## [0.4.0] - 2026-12-23

This release adds a localhost setup flow and changes how wrap and unwrap handle secrets.

`mcptidy setup` lists servers from `mcp.json`, connects each one, and lets you choose which servers and tools to keep. Wrap then writes a single mcptidy entry. `search_tools` returns only enabled tools, and `call_tool` refuses a disabled tool.

Behavior changes:

- `wrap` stores secret-like `env` and `headers` values in the OS keychain. Profiles, backups, and wrapped `mcp.json` keep keychain references, not the secret values.
- `unwrap` restores keychain references rather than plaintext secrets.
- Setup wrap removes servers the user did not enable.
- Keys saved only by fastmcp-apikey-oauth are not reused. Enter the key on the setup page so mcptidy can store it under its own keychain reference.

### Added

- `mcptidy setup` serves a localhost page that lists servers from `mcp.json` and connects each one before wrap. No-auth servers connect directly, API-key servers use a local key-entry page, and OAuth servers use the existing browser PKCE flow. Keys and tokens stay in the OS keychain. A previously saved mcptidy API key or OAuth token is reused. A key saved only by fastmcp-apikey-oauth is not reused, because that package has no supported public keychain read API.
- After Connect, the setup page lists each server's real tools. The user can enable or disable servers and individual tools. That selection is stored in the profile and survives a restart. Wrap then follows the saved selection, including an enabled server with fewer than 15 tools, and rewrites `mcp.json` to the single mcptidy entry. `search_tools` returns only enabled tools from enabled servers, and `call_tool` refuses a disabled tool called by name.
- `serve` reads API-key credential references from the wrap profile at connect time. A stdio key is injected into the child environment, and an HTTP key is sent as the configured header. Missing keychain entries or a missing key stop that server with a clear error and write no plaintext secret file.
- `serve` refreshes a wrapped server's tools when that server sends `notifications/tools/list_changed`, and again after a successful `call_tool`. A server that starts with only a setup tool can reveal its real tools in the same session. The saved enabled-tool selection is re-applied on every refresh: a newly listed tool stays out of `search_tools` and is refused by `call_tool` until it is enabled.
- HTTP entries marked `type: sse` or `transport: sse` connect with legacy SSE. Unmarked HTTP URLs still use Streamable HTTP first. If the preferred transport fails and the URL is not an auth challenge, mcptidy tries the other HTTP transport and reports both failures if neither works.

### Security

- **Behavior change:** `wrap` moves secret-like `env` and `headers` values into the OS keychain and writes keychain references in the profile and backup. Dummy or real secret values are not stored in `~/.mcptidy` profiles or backups, and wrapped servers leave `mcp.json` without those values. If the keychain is unavailable, wrap stops with a clear error and does not write a plaintext secret file or `tokens.json`.
- **Behavior change:** `unwrap` restores the original server entries with keychain references in place of secret values. It does not write API keys or other secrets back into `mcp.json`. Older profiles that still contain plaintext secrets are vaulted on unwrap when the keychain is available; a missing keychain fails closed.
- The setup page binds to `127.0.0.1` only, rejects foreign `Host` headers the same way the dashboard does, and rejects cross-site state-changing requests, including selection and wrap. If the OS keychain is unavailable, setup stops with a clear message and writes no secret file or `tokens.json`. Saved profiles keep keychain references only.

### Fixed

- `wrap` and config loading now read `mcpServers`, VS Code `servers`, `mcp_servers`, `mcp.servers`, and Claude Code `projects.<path>.mcpServers`. HTTP entries may use `url`, `serverUrl`, `uri`, or `httpUrl`.
- A `command` given as a list is treated as the executable plus its leading arguments, instead of the list's text form.
- fastmcp-apikey-oauth `stdio` and `proxy` launcher entries are recognized as credential wrappers. Wrap counts and stores the server behind the launcher, and does not start the launcher as a process between mcptidy and that server.
- `wrap` can add newly listed servers to an existing wrap when the matching profile is present. `wrap --dry-run` prints why each left-out server was skipped.
- After a saved tool selection, reconnecting a server on the setup page leaves newly listed tools disabled until the user enables them.

### Documentation

- README first-run guide covers `mcptidy setup`: list servers, connect stdio, localhost, and remote servers with no login, API key, or OAuth, save the enabled selection, and wrap to the single mcptidy entry. It records that a key saved only by fastmcp-apikey-oauth is not reused, that setup wrap removes servers the user did not enable, that unwrap restores keychain references, and that mcptidy and fastmcp-apikey-oauth stay separate.

## [0.3.2] - 2026-12-23

### Changed

- **Behavior change:** HTTP MCP server URLs must use HTTPS unless the host is loopback (`127.0.0.1`, `localhost`, `::1`, or another loopback address). Remote `http://` URLs are rejected for `audit`, `wrap`, `serve`, and `proxy`. Userinfo is stripped from server URLs before connect.
- Upstream `tools/list` catalogs are capped at 20 pages, 512 tools per server, and 2048 tools across wrapped servers. Tool names and titles longer than 256 characters are skipped or clipped, descriptions are clipped at 2048 characters, and tools whose input schema exceeds 32 KiB are skipped. Pagination stops on repeated or oversized cursors.
- Connection and call errors shown in server instructions, `search_tools` output, stderr, audit errors, and usage logs redact URLs and credential-like values such as bearer tokens and authorization headers.
- **Behavior change:** hybrid search verifies SHA-256 hashes of the bundled `potion-base-4M` files before loading. If a hash or the `REVISION` pin does not match, search falls back to BM25 and logs a warning on stderr. Matching hashes keep the current hybrid ranking.
- **Behavior change:** the localhost dashboard serves a recent usage window by default: the last 14 days of events, capped at 5,000 lines. Usage files older than 14 days are deleted when monitoring records an event or the dashboard starts. Search query storage stays on by default; the dashboard now shows a prominent note that queries are stored and that `--monitor-no-query` omits them.
- **Behavior change:** FastMCP `call_tool` now runs the same argument schema checks as the stdio proxy before dispatch. Invalid arguments return a schema hint and are not forwarded.
- **Behavior change:** OAuth browser login prints the local start URL on stderr. The full authorize URL, including `state`, is printed only when `--verbose` / `-v` is set.
- **Behavior change:** `mcptidy auth logout <target>` deletes only that target's OAuth secrets. Other stored targets stay signed in.

### Security

- CI and release builds install from the universal hashed lockfile `requirements/ci.txt`. GitHub Actions are pinned to commit SHAs, and CI runs with `permissions: contents: read`.
- PyPI publishing runs only from a published GitHub Release. `workflow_dispatch` can still publish to TestPyPI.
- CI audits the locked dependency set with `pip-audit`.
- Bundled potion-base-4M files are marked `-text` in `.gitattributes` so Windows checkouts keep the pinned SHA-256 bytes.

### Fixed

- HTTP servers with non-auth headers now start browser OAuth after a 401. A configured `Authorization: Bearer` header still skips OAuth and is sent together with the server's other headers.
- `--client-id` binds the pre-registered client to the authorization server issuer discovered for the MCP URL, instead of treating the MCP URL itself as the issuer. Omitting `--client-id` still uses Dynamic Client Registration.
- `wrap` and `unwrap` rewrite `mcp.json` atomically (same-directory temp file, `fsync`, `os.replace`) and set user-only permissions (`0600` on POSIX, a user-only ACL on Windows). Profiles and backups use the same write path. `MCPTIDY_HOME` itself is tightened to `0700` or a user-only ACL.
- `wrap` and `unwrap` refuse to follow a symlinked config unless the resolved path is passed explicitly.
- `unwrap` restores from the profile's stored `original` object and reads `backup_path` only when that object is missing and the path resolves inside the backups directory.
- Backup filenames include a unique suffix so two wraps in the same UTC second cannot collide.
- `mcptidy proxy` validates the URL with the same rules as `mcp.json` entries, so `file:`, `ftp:`, and other non-HTTP(S) schemes fail with a clear error instead of being treated as HTTP.
- The HTTP auth probe no longer follows redirects to another host or to a disallowed URL. Same-origin 307/308 hops are followed only when the next URL is HTTPS or loopback and passes the same public/loopback address checks the MCP SDK uses for discovered OAuth URLs.
- Removed unused stdio environment merge code. Configured `env` values are still passed through as overrides; the MCP SDK continues to merge them over its default environment.

### Notes

- Token counts still use `tiktoken` `o200k_base`. On a machine without a local tiktoken cache, the first encoding load may download `o200k_base`. Later runs reuse the cache. Published benchmark claims are unchanged.

## [0.3.1] - 2026-12-23

### Added

- README section "Updating" explains how to refresh a cached `uvx` copy, upgrade `uv tool install` and pip installs, then fully restart the MCP client ([#10](https://github.com/cargom98/mcptidy/pull/10)).

### Changed

- **Behavior change:** fail-closed OS keychain checks always run. `MCPTIDY_ALLOW_INSECURE_KEYRING` no longer skips backend validation, including when a wrapped server or other process sets it ([#20](https://github.com/cargom98/mcptidy/pull/20)).

### Fixed

- The localhost dashboard now rejects requests whose `Host` header is not `127.0.0.1`, `localhost`, or `[::1]` for the bound port. That blocks DNS-rebinding reads of stored usage data. Responses include `Content-Security-Policy`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer`. The server still binds to `127.0.0.1` only ([#19](https://github.com/cargom98/mcptidy/pull/19)).
- `KeyringOAuthStore.compare_and_set` serializes keychain updates with a cross-process lock so concurrent `serve`/`proxy` processes do not lose token writes. The lock file holds no token data ([#20](https://github.com/cargom98/mcptidy/pull/20)).
- Windows OAuth store locking waits for the byte-range lock before writing the dummy lock byte, so concurrent processes retry instead of failing with `PermissionError` ([#20](https://github.com/cargom98/mcptidy/pull/20)).

## [0.3.0] - 2026-12-22

### Added

- Hit-rate benchmark for `search_tools` under `benchmarks/hit_rate/`, with realistic catalogs built from public MCP `tools/list` dumps, 138 labeled queries, and a harness that reports top-1 / top-5 / top-10 / MRR@10. The headline metric is the 98 realistic queries.
- Bundled `minishlab/potion-base-4M` static embedding model (Hugging Face revision `9b3cff412d30be9ae8603fe10224c224f3401869`) for hybrid search. The package includes `config.json`, `tokenizer.json`, `model.safetensors`, the model MIT license notice, and a `REVISION` pin. Hybrid loads those files from the installed package and never downloads from Hugging Face or the network at runtime.

### Changed

- Default BM25 ranking now blends a name-token typo score into every query, instead of using fuzzy matching only when BM25 returns fewer than `limit` hits.
- The synonym map expands seed values as well as keys, and includes common words such as `folder`/`directory`, `picture`/`screenshot`, and `webpage`/`url`. Reverse edges onto `search`, `read`, and `index` are omitted so unrelated tools do not match.
- Tool name and title matches receive a modest extra BM25 boost (weight 0.5).
- **Behavior change:** default search mode is now **hybrid**. `SearchEngine`, `serve`, `proxy`, `wrap`, and `enable_mcptidy()` fuse BM25 with the bundled potion-base-4M embedder via Reciprocal Rank Fusion. Opt out with `--mode bm25` on `serve`, `proxy`, and `wrap`, or `mode="bm25"` on `enable_mcptidy()`. New wraps write `--mode hybrid` (or `--mode bm25`) into the generated `mcp.json` `serve` args. Older wraps that omit `--mode` pick up hybrid after upgrade.
- Hybrid is part of the base install: `model2vec` is a required dependency, and the model ships in the wheel and sdist. Users who pass `--mode bm25` still install those files. `mcptidy[embeddings]` remains as an alias for the same runtime.
- If the bundled model or `model2vec` runtime is missing, hybrid falls back to BM25 with a warning. Search does not crash and does not download a replacement model.

## [0.2.0] - 2026-12-22

### Added

- Opt-in usage monitoring from [#6](https://github.com/cargom98/mcptidy/pull/6): `--monitor` on `serve`, `proxy`, and `wrap`, plus `enable_mcptidy(mcp, monitor=True)`. Events append as JSONL under `~/.mcptidy/usage/` (`MCPTIDY_HOME` overrides the directory). `wrap --monitor` writes `--monitor` into the generated `mcptidy serve` args; `unwrap` still restores the original config.
- `--monitor-no-query` records the same events without search query text.
- `mcptidy dashboard [--port N] [--no-browser]` serves a localhost usage UI bound to **127.0.0.1 only**, at [http://127.0.0.1:8787/](http://127.0.0.1:8787/) by default. The page shows live server status, recent activity, usage reports, and analysis findings, and updates over server-sent events.
- Call events classify each tool as read, write, or unknown from MCP `readOnlyHint` and `destructiveHint`. Tools without those hints stay `unknown`. Names are not used to guess.
- Monitoring never records tokens, headers, argument values, or result bodies. Result size is a `tiktoken` `o200k_base` token count only. Recording failures are ignored so the proxy keeps serving `search_tools` and `call_tool`. Usage files use user-only permissions on POSIX. OAuth tokens remain in the OS keychain.

### Changed

- **Behavior change:** search-first mode and usage monitoring are now **on by default** for `serve`, `proxy`, `wrap`, and `enable_mcptidy()` ([#7](https://github.com/cargom98/mcptidy/pull/7)). `call_tool` rejects a tool until `search_tools` has returned it, and local usage events are recorded unless you opt out.
- Opt out with `--no-require-search` and `--no-monitor` on `serve`, `proxy`, and `wrap`. For FastMCP, pass `require_search=False` or `monitor=False` to `enable_mcptidy()`. `--require-search` and `--monitor` remain accepted as explicit enables, so existing configs that already include those flags keep working. `--monitor-no-query` still keeps monitoring on and omits search query text.
- Server `instructions` include the search-first rule whenever that mode is active.
- New wraps write the effective flags into `mcp.json` (`--require-search --monitor`, or the `--no-*` opt-outs).
- Compatibility: `serve` reads runtime flags from its CLI args, not from historical profile booleans. Older wraps stored `"require_search": false` / `"monitor": false` because those features were opt-in, and older `mcp.json` entries typically look like `mcptidy serve --profile default` with no extra flags. After upgrade, those configs pick up the new defaults. A stored profile `false` from an earlier wrap is not treated as an opt-out. To keep the old behavior, add `--no-require-search` and/or `--no-monitor` to the `serve` args, or wrap again with those flags.
- The proxy still exposes exactly two tools: `search_tools` and `call_tool`.

### Fixed

- Dashboard live-session checks on Windows use `OpenProcess` instead of `os.kill(pid, 0)`, which terminates the process on Windows ([#6](https://github.com/cargom98/mcptidy/pull/6)).

## [0.1.3] - 2026-12-21

### Added

- Optional `--require-search` on `serve` and `proxy`. When it is on, `call_tool` rejects a tool until `search_tools` has returned that tool in the session, and the upstream server is not called ([#5](https://github.com/cargom98/mcptidy/pull/5)).
- `mcptidy wrap --require-search` writes `--require-search` into the generated `mcptidy serve` args in `mcp.json`. `unwrap` still restores the original config.
- `enable_mcptidy(mcp, require_search=True)` applies the same search-first rule and appends it to the server instructions. Tools passed as `always_visible` stay callable without a search. The default is off.
- With `--require-search`, server `instructions` say that `call_tool` needs a prior `search_tools` result. An empty `search_tools()` still only lists wrapped servers and does not authorize a call.

## [0.1.2] - 2026-12-21

### Added

- MCP server `instructions` now list each wrapped server with its tool count and whether it is connected or unavailable, so clients see the catalog as soon as they connect ([#4](https://github.com/cargom98/mcptidy/pull/4)).
- `search_tools` accepts an empty or omitted `query`. With no `server`, it returns that catalog and a short hint. With `server="<name>"`, it lists up to `limit` tools from that server.
- Unknown and unavailable server names return a clear message.
- Tests cover the instructions catalog, empty-query search with and without a server filter, and a `tools/list` payload that still contains exactly `search_tools` and `call_tool`.

### Changed

- The proxy still exposes exactly two tools: `search_tools` and `call_tool`.
- README section "What the proxy exposes" describes empty-query discovery and the instructions catalog.

## [0.1.1] - 2026-12-21

### Added

- README Installation section for the PyPI package: on-demand `uvx`, permanent `uv tool install` and `pip install`, plus extras `mcptidy[fastmcp]` and `mcptidy[embeddings]` ([#3](https://github.com/cargom98/mcptidy/pull/3)).

### Changed

- The PyPI publish workflow runs only on `release: [published]`. A tag push no longer starts a second publish. `workflow_dispatch` remains for manual TestPyPI and PyPI runs.

## [0.1.0] - 2026-12-21

### Added

- Initial PyPI release of the Python 3.11+ CLI: `audit`, `wrap`, `unwrap`, `serve`, `proxy`, and `auth status` / `auth logout` ([#1](https://github.com/cargom98/mcptidy/pull/1)).
- BM25 search with `snake_case` / `camelCase` splitting, fuzzy fallback, and optional `--mode hybrid`.
- Fail-closed OS keychain OAuth (authorization code + PKCE, with Dynamic Client Registration when the server supports it). Tokens are not written to a plaintext `tokens.json`.
- FastMCP 4.x helper `enable_mcptidy(mcp)`.
- Token benchmark using `tiktoken/o200k_base`.

### Fixed

- Wrapped HTTP 401 detection for `mcp` 2.x Streamable HTTP. `proxy`, `serve`, and `audit` start OAuth when the client wraps a 401/403 in `ExceptionGroup` or `MCPError` ([#2](https://github.com/cargom98/mcptidy/pull/2)).

[Unreleased]: https://github.com/cargom98/mcptidy/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/cargom98/mcptidy/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/cargom98/mcptidy/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/cargom98/mcptidy/compare/v0.3.2...v0.4.0
[0.3.2]: https://github.com/cargom98/mcptidy/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/cargom98/mcptidy/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/cargom98/mcptidy/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/cargom98/mcptidy/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/cargom98/mcptidy/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/cargom98/mcptidy/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/cargom98/mcptidy/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/cargom98/mcptidy/releases/tag/v0.1.0
