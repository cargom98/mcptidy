# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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

[0.1.2]: https://github.com/cargom98/mcptidy/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/cargom98/mcptidy/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/cargom98/mcptidy/releases/tag/v0.1.0
