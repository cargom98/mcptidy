# mcptidy

See how many tokens your MCP servers cost, then collapse the noisy ones behind two tools.

`mcptidy` is a zero-infra Python 3.11+ CLI for macOS, Windows, and Linux. It reads the `mcp.json` you already have, measures `tools/list` token burn, and can wrap large servers behind a local stdio proxy that exposes only `search_tools` and `call_tool`. Remote OAuth tokens go in the OS keychain, never a plaintext `tokens.json`.

Read the full walkthrough and benchmark notes in [Cut MCP Token Bloat With mcptidy](https://www.gomezmera.io/blog/cut-mcp-token-bloat-with-mcptidy/) on gomezmera.io.

## Installation

`mcptidy` is on [PyPI](https://pypi.org/project/mcptidy/). Python 3.11+ is required.

Run it on demand with `uvx` (no permanent install):

```bash
uvx mcptidy setup
uvx mcptidy audit
uvx mcptidy wrap --dry-run
uvx mcptidy wrap
uvx mcptidy unwrap
```

Install the CLI permanently:

```bash
uv tool install mcptidy
pip install mcptidy
```

The default install includes hybrid search: the bundled `minishlab/potion-base-4M` model and the `model2vec` runtime. Hybrid never downloads weights at runtime.

Optional extras:

- `mcptidy[fastmcp]` — FastMCP 4.x `enable_mcptidy` helper
- `mcptidy[embeddings]` — alias for the same `model2vec` runtime already required by the base install

```bash
pip install 'mcptidy[fastmcp]'
```

## Updating

`mcptidy wrap` and the localhost setup wrap write a pinned gateway into `mcp.json`:

```json
"args": ["mcptidy==0.6.0", "serve", "--profile", "default", "--mode", "hybrid", "--require-search", "--monitor"]
```

The pin is the version of the CLI that wrote the entry. Restarting the MCP client does not change it, and a later PyPI release is not picked up until you re-pin. That keeps the gateway on the release you wrapped with, including when a newer release is broken or should not run unattended.

To move to a new version:

1. Run the new CLI once so you know which release you are wrapping with:

```bash
uvx mcptidy@latest --version
```

If mcptidy was installed with `uv tool install mcptidy`, upgrade that copy first. `uvx mcptidy@latest` runs the new release for that one command, but later unpinned `uvx mcptidy` still uses the installed copy.

```bash
uv tool upgrade mcptidy
```

If the CLI was installed with pip:

```bash
pip install -U mcptidy
```

2. Re-pin `mcp.json` by wrapping again with the new CLI. Wrap rewrites the existing mcptidy entry and pins it to the running version. Adding newly listed servers does the same. You can also unwrap and wrap again.

```bash
uvx mcptidy@latest wrap
```

Pass `--pin VERSION` to pin a version other than the running CLI. Pass `--no-pin` to write the legacy unpinned `mcptidy` launcher.

3. Fully restart the MCP client. Check the version with `uvx mcptidy==0.6.0 --version` (use the pin in your `mcp.json`) or `mcptidy --version`.

Older wrapped configs that still use unpinned `uvx mcptidy serve` keep working. Re-run wrap to pin them. Those unpinned launchers can stay on a cached release, or switch when the uv cache refreshes.

The gateway does not need the `mcptidy[fastmcp]` extra. That extra is only for `enable_mcptidy` on a FastMCP server. Wrap still recognizes a gateway launched as `mcptidy[fastmcp]`, `mcptidy@VERSION`, or `uvx --from 'mcptidy==VERSION' mcptidy serve`.

Older wrapped configs whose `serve` args omit `--mode` pick up the hybrid default after upgrade, the same way omitted `--require-search` and `--monitor` pick up those defaults. Opt out with `--mode bm25`.

## First-run setup

Use this flow the first time you put the servers in `mcp.json` behind mcptidy. It covers stdio, localhost HTTP, and remote HTTP servers, and the three login cases: no login, API key, and OAuth.

Setup needs a working OS keychain: macOS Keychain, Windows Credential Manager, or a Linux Secret Service such as GNOME Keyring or KWallet. If the keychain is missing or locked, `mcptidy setup` stops and writes no secret file.

### 1. Run mcptidy against `mcp.json`

```bash
uvx mcptidy setup
```

`setup` finds the first existing client config, in this order: Cursor, VS Code, Claude, Kiro, Windsurf. Pass the file when you want a specific config:

```bash
uvx mcptidy setup --config ~/.cursor/mcp.json
uvx mcptidy setup --client cursor
uvx mcptidy setup --profile default --port 8788 --no-browser
```

The command prints `mcptidy setup: http://127.0.0.1:8788/` and opens that page. The page binds to localhost only. Leave the command running until wrap finishes, then stop it with Ctrl+C.

### 2. The localhost page lists the servers found

The page lists each server from the config, with its transport and login type. A `fastmcp-apikey-oauth` `stdio` or `proxy` launcher is listed as the inner server behind that launcher. mcptidy reads the inner command or URL and does not start the launcher.

stdio servers with no secret-like `env` values are listed as no login. HTTP servers with a secret-like header, and launcher entries that name an env var or header, are listed as API key. Other HTTP servers are probed: an auth challenge is listed as OAuth, and a server that answers without a challenge is listed as no login.

### 3. Connect each server

Click **Connect** for each server.

- **No login.** stdio servers and HTTP servers that do not challenge connect directly.
- **OAuth.** mcptidy opens the system browser for authorization code + PKCE. Dynamic Client Registration is used when the server supports it. Tokens are stored in the OS keychain under service `mcptidy`. A token already saved by mcptidy for that URL is reused.
- **API key.** The page asks for the key, stores it in the OS keychain under service `mcptidy`, and then connects. A key already saved by mcptidy for that profile and server is reused. If `mcp.json` already contains the key in `env` or `headers`, Connect can use that value; wrap later moves it into the keychain.

A key saved only by `fastmcp-apikey-oauth` is not reused. That package has no supported public keychain read API. Enter the key on the setup page so mcptidy can store it under its own keychain reference. The page and the setup command both print this limitation.

After Connect, the page lists that server's real tools.

### 4. Select which servers and tools to enable

Check the servers and tools you want. An enabled server with fewer than 15 tools stays in the wrap. Click **Save selection**. The choice is stored in the profile and survives a setup restart.

Once a selection has been saved, a tool that appears later stays disabled until you enable it. `serve` re-lists a wrapped server after `notifications/tools/list_changed` or a successful `call_tool`, and keeps applying the saved selection. Enable the new tool on the setup page, save the selection, then restart the MCP client so `serve` reloads the profile.

### 5. Wrap, then restart the client

Click **Wrap enabled servers**. The page saves the current selection, then wraps. Setup wrap follows that selection, including small servers, and rewrites `mcp.json` so the client keeps one `mcptidy` entry. The host then sees only `search_tools` and `call_tool`.

Servers you did not enable are removed from `mcp.json`. The original config, including those servers, stays in the wrap backup under `~/.mcptidy/backups/` and in the profile. Secret values are stored in the OS keychain. The profile, backup, and rewritten `mcp.json` keep keychain references, not the secret values.

Restart the MCP client so it picks up the new `mcp.json`. Then stop `mcptidy setup`.

To change which servers are wrapped later, unwrap first, then run setup again:

```bash
uvx mcptidy unwrap
uvx mcptidy setup
```

Default unwrap writes keychain references. Direct clients that start servers themselves need the original secret values; pass `--restore-secrets` in that case.

Setup wrap refuses a second wrap while `mcp.json` already contains the mcptidy entry.

`mcptidy wrap` on the command line is a separate path. It still uses `--min-tools` (default 15) and can leave smaller servers in `mcp.json`. Use the setup page when you want the single-entry result from the selection.

### After unwrap

`unwrap` restores the original server entries, including any `fastmcp-apikey-oauth` launcher entries. By default it writes keychain references in place of secret values. Direct clients and launchers do not resolve `mcptidy-keychain:` references, so a restored API-key server may not authenticate until the original secret is put back. The secret itself stays in the OS keychain under service `mcptidy`.

Pass `--restore-secrets` when a direct client needs the original values in `mcp.json`:

```bash
uvx mcptidy unwrap --restore-secrets
```

That option reads each stored value from the OS keychain and writes it back into the restored config. Profiles and backups still keep keychain references. If the keychain is unavailable, or a referenced secret is missing, unwrap stops, leaves the current config unchanged, and does not print secret values.

`unwrap` can be run again from the saved profile after a default unwrap. If `mcp.json` already contains keychain references and `~/.mcptidy/profiles/default.json` is still present, `uvx mcptidy unwrap --restore-secrets` restores the original secret values into that already-unwrapped config. Pass `--config PATH` when the file is not the path stored in the profile. Recovery needs the saved profile and the matching keychain entries.

### Transports and servers you own

stdio servers start from the `command`, `args`, `cwd`, and `env` in the config, or from the inner server behind a recognized launcher.

Remote MCP URLs must use `https://`. Plain `http://` is accepted only for loopback hosts such as `127.0.0.1`, `localhost`, and `::1`.

HTTP entries marked `type: sse` or `transport: sse` use legacy SSE. Unmarked HTTP URLs use Streamable HTTP first. If that first attempt fails and the URL is not an auth challenge, mcptidy tries the other HTTP transport.

A localhost FastMCP server that uses `fastmcp-apikey-oauth` as its OAuth facade can sit behind the local mcptidy gateway as a normal HTTP upstream. Point `mcp.json` at that server's URL. The facade handles login. The client still talks only to mcptidy.

### mcptidy and fastmcp-apikey-oauth stay separate

`fastmcp-apikey-oauth` remains the OAuth facade for HTTP servers you own. Its `stdio` and `proxy` launchers remain usable on their own, facing the MCP client directly.

mcptidy does not import `fastmcp-apikey-oauth`, does not depend on it, and does not run those launchers underneath itself. `enable_mcptidy(mcp)` can still sit on a FastMCP server you own: authentication stays on `FastMCP(auth=...)`, and discovery stays on the transform.

### Migration from launcher entries

If `mcp.json` already starts servers through `fastmcp-apikey-oauth stdio` or `fastmcp-apikey-oauth proxy`:

1. Leave those launcher entries in place and run `uvx mcptidy setup --config PATH`.
2. Connect each launcher-backed server and enter the API key on the setup page. A key the launcher already saved is not reused.
3. Enable the servers and tools you want, then wrap from the page.
4. Restart the MCP client. The client config now has the single mcptidy entry. The original launcher entries remain in the wrap backup and profile.

To go back to the launchers, run `uvx mcptidy unwrap`. The restored launcher entries are the original commands. The key you entered on the mcptidy setup page stays in the mcptidy keychain service, so the launcher may ask for the key again unless it already has its own stored key.

Keep using the launchers on their own when you want the client to talk to each launcher directly. In that case, do not wrap those entries.

## 60-second quickstart

The first-run path is `uvx mcptidy setup`, then Connect, select, and wrap on the localhost page. The commands below measure a config and wrap from the terminal.

```bash
# 1. Measure the config you already use (read-only)
uvx mcptidy audit
#    server      transport   tools   tokens   status
#    github      stdio         ..      ..     ok
#    notion      http          ..      ..     ok
#    total tools / upfront tokens / after wrap: 2 tools

# 2. Preview the collapsed mcp.json
uvx mcptidy wrap --dry-run

# 3. Apply (writes a private profile + timestamped backup) or undo
uvx mcptidy wrap
uvx mcptidy unwrap
```

Single remote server, without rewriting a multi-server file:

```bash
uvx mcptidy proxy https://mcp.example.com/mcp
uvx mcptidy auth status
uvx mcptidy auth logout mcp-example-com
uvx mcptidy secrets list
```

Remote MCP URLs must use `https://`. Plain `http://` is accepted only for loopback hosts such as `127.0.0.1`, `localhost`, and `::1`. `file:`, `ftp:`, and other schemes are rejected.

HTTP entries use Streamable HTTP unless `type` or `transport` is `sse`, in which case mcptidy opens the legacy SSE transport. If that first attempt fails and the URL is not an OAuth challenge, mcptidy tries the other HTTP transport. A server that only speaks one of the two can still connect when the config is unmarked or mislabeled.

On first OAuth run, `proxy` opens the system browser (authorization code + PKCE, with Dynamic Client Registration when the server supports it). stderr prints the local start URL. Pass `--verbose` to print the full authorize URL, including `state`. Tokens are stored with `keyring` under service `mcptidy`. `mcptidy auth logout TARGET` deletes only that target's stored OAuth secrets.

## Stored secrets

mcptidy stores API keys and OAuth sessions in the OS keychain under service `mcptidy`. List, delete, and replace those secrets by reference. Commands and the setup page never print the secret value.

```bash
uvx mcptidy secrets list
uvx mcptidy secrets list --json
uvx mcptidy secrets delete mcptidy-keychain:mcptidy:apikey:default:github:env:GITHUB_PERSONAL_ACCESS_TOKEN
uvx mcptidy secrets delete notion
uvx mcptidy secrets update mcptidy-keychain:mcptidy:apikey:default:github:env:GITHUB_PERSONAL_ACCESS_TOKEN
uvx mcptidy secrets delete --all --yes
```

`secrets list` shows the kind and reference only. Pass `--json` for a machine-readable list. `--config PATH` and `--profile NAME` help reconstruct API-key references from a config or wrap profile.

`secrets delete REF` removes one stored API key, or one OAuth target when `REF` is the target name used by `auth status`. `mcp.json` and profiles keep their keychain references. The server cannot authenticate until that secret is stored again.

`secrets update REF` replaces one stored API-key secret. The command reads the new value from a hidden prompt, or from stdin with `--stdin`. The value is not printed and is not written to a profile, backup, or `mcp.json`. OAuth sessions are replaced by deleting the target and connecting again.

`secrets delete --all` is the reset-all path for API keys and OAuth sessions. It refuses to run unless `--yes` is also passed.

The localhost setup page has the same controls under **Stored secrets**: list references, replace an API key, delete one secret, and delete all after the confirmation checkbox. Those setup endpoints stay loopback-only and keep the existing Host, CSRF, and cross-site checks.

Keys saved only by `fastmcp-apikey-oauth` stay out of scope. mcptidy does not read or delete that package's private keychain entries.

## Before / after `mcp.json`

Before:

```json
{
  "mcpServers": {
    "github": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"] },
    "tiny": { "command": "uvx", "args": ["some-small-server"] }
  }
}
```

After `uvx mcptidy wrap` (servers under `--min-tools`, default 15, stay put):

```json
{
  "mcpServers": {
    "tiny": { "command": "uvx", "args": ["some-small-server"] },
    "mcptidy": {
      "command": "uvx",
      "args": ["mcptidy==0.6.0", "serve", "--profile", "default", "--mode", "hybrid", "--require-search", "--monitor"]
    }
  }
}
```

The `mcptidy==0.6.0` pin matches the CLI that wrote the file. Setup wrap writes the same pinned entry. After wrap from the setup page, the saved selection decides the wrapped set. Servers you did not enable leave `mcp.json`, and the client keeps the single mcptidy entry:

```json
{
  "mcpServers": {
    "mcptidy": {
      "command": "uvx",
      "args": ["mcptidy==0.6.0", "serve", "--profile", "default", "--mode", "hybrid", "--require-search", "--monitor"]
    }
  }
}
```

The wrapped server definitions live in `~/.mcptidy/profiles/default.json` (mode `0600` on POSIX). Secret-like `env` and `headers` values are stored in the OS keychain; the profile and backup keep keychain references only. Default `unwrap` restores the original server entries from that profile and its backup, and writes those same references instead of putting secret values back into `mcp.json`. `unwrap --restore-secrets` writes the original secret values from the OS keychain into the restored `mcp.json`.

## What the proxy exposes

The host sees two flat-argument tools:

- `search_tools(query="", limit=5, server=None)` returns compact lines: qualified name, short signature, one-line summary. An empty or omitted query lists the wrapped servers with tool counts and status; pass `server="<name>"` to list tools from one server.
- `call_tool(tool_name, arguments=None)` validates the flat argument object and dispatches to the upstream server. Prefer the `server/tool` name from `search_tools`. A bare tool name is accepted only when exactly one enabled server exposes it. The proxy returns the upstream content blocks, including images and structured content, and reports upstream tool errors and mcptidy's own failures as MCP tool errors (`isError: true`).

The MCP server `instructions` also name each wrapped server, its tool count, and whether it connected or is unavailable, so clients see the wrapped catalog as soon as they connect.

`serve` keeps each upstream connection open. Connect, initialize, and `tools/list` use a 25s timeout. `tools/call` has no timeout by default, so a slow upstream tool can finish. Pass `--call-timeout SECONDS` on `serve` or `proxy` to bound each call. When a server sends `notifications/tools/list_changed`, or after a `call_tool` that returned a result, mcptidy re-lists that server and rebuilds search. If a tool selection was saved, newly listed tools stay disabled until they are enabled on the setup page.

Search-first mode is **on by default**. `call_tool` rejects any tool this session has not already seen from `search_tools`. An empty `search_tools()` still only lists server names. A keyword `query` and/or a `server` name returns matches and authorizes those tools. `serve`, `proxy`, and `wrap` all enable it unless you pass `--no-require-search`. `--require-search` remains accepted as an explicit enable.

```bash
uvx mcptidy wrap --min-tools 1
uvx mcptidy serve --profile default --no-require-search
```

Older wrapped configs whose `serve` args omit `--require-search` pick up the new default after upgrade. Opt out by adding `--no-require-search` to those args, or by wrapping again with `--no-require-search`.

## Usage monitoring

Monitoring is **on by default**. `serve`, `proxy`, and `wrap` record local usage unless you pass `--no-monitor`. `wrap` writes the effective flags into the generated `mcptidy serve` args; `unwrap` still restores the original `mcp.json`. `--monitor` remains accepted as an explicit enable. `--monitor-no-query` keeps monitoring on and omits search query text from stored events.

```bash
uvx mcptidy wrap --min-tools 1
uvx mcptidy dashboard --no-browser
# open http://127.0.0.1:8787/
uvx mcptidy serve --profile default --no-monitor
```

Older wrapped configs whose `serve` args omit `--monitor` also start recording after upgrade. Pass `--no-monitor` to keep monitoring off.

When monitoring is on, mcptidy appends one JSON line per event under `~/.mcptidy/usage/` (`MCPTIDY_HOME` overrides the directory). Files use user-only permissions on POSIX. A live session snapshot is written beside those files so the dashboard can show which servers are connected. Usage files older than 14 days are deleted when monitoring records an event or the dashboard starts.

Stored fields:

- connections: server, outcome (`connected`, `failed`, `oauth_required`), duration, tool count
- `search_tools`: query text (unless `--monitor-no-query`), server filter, result count, latency, search kind. Query text is stored by default and can include sensitive text typed by the model or the user.
- `call_tool`: server, tool, outcome (`success`, `upstream_error`, `unknown_tool`, `ambiguous_tool`, `disabled_tool`, `blocked_require_search`, `invalid_arguments`, `server_unavailable`), latency, result size in `tiktoken` `o200k_base` tokens, whether the tool had already been returned by `search_tools`, and read/write/unknown from MCP annotations

Read vs write uses `readOnlyHint` and `destructiveHint` when the upstream tool publishes them. Read-only is read. Not read-only or destructive is write. Tools without those hints stay `unknown`. mcptidy does not guess from tool names.

`mcptidy dashboard [--port N] [--no-browser]` serves a local web UI bound to **127.0.0.1 only**. It answers only loopback `Host` values (`127.0.0.1`, `localhost`, and `[::1]`) for the bound port. The page shows current server status, recent activity, usage reports (calls per server and tool, read/write/unknown split, error rates, latency, search-before-call rate), and analysis findings: searches with no results, tools called without a prior search hit, frequently failing or slow tools, servers that repeatedly fail to connect, and wrapped servers never used. Reports use the last 14 days of events, capped at 5,000 lines. The page notes that search queries are stored unless `--monitor-no-query` is set. The page updates over server-sent events as new usage lines are appended. Displayed names are escaped in the browser.

Privacy: monitoring never records tokens, headers, argument values, or result bodies. Result size is a token count only. Recording failures are ignored so the proxy keeps serving `search_tools` and `call_tool`. stdout stays MCP JSON-RPC. OAuth tokens remain in the OS keychain.

`--min-tools 1` routes every server through mcptidy. Pair that with a client rule telling the model to call `search_tools` before `call_tool` and to copy the tool name and signature from the search result. `unwrap` restores the original config.

Default ranking is **hybrid**. BM25 still uses `snake_case` / `camelCase` splitting, a modest boost for tool-name matches, typo matching blended into every query, and a bidirectional synonym map. Hybrid fuses that BM25 ranking with the bundled `minishlab/potion-base-4M` static embedder via Reciprocal Rank Fusion. The model files ship inside the package (revision `9b3cff412d30be9ae8603fe10224c224f3401869`) and load offline. Hybrid checks the bundled file SHA-256 hashes before loading. If the model, the `model2vec` runtime, or a hash check is unavailable or fails, search falls back to BM25 with a warning and does not download anything. Opt out with `--mode bm25`.

`serve` and `proxy` write logs to stderr only. stdout is MCP JSON-RPC.

## Commands

| Command | Purpose |
| --- | --- |
| `mcptidy audit [--config PATH] [--client cursor\|vscode\|claude\|kiro\|windsurf] [--json]` | Per-server tool counts, token estimates, wrap projection. One failed server does not abort the rest. |
| `mcptidy wrap [--profile NAME] [--min-tools N] [--only s1,s2] [--exclude s1,s2] [--dry-run] [--mode bm25\|hybrid] [--require-search\|--no-require-search] [--monitor\|--no-monitor] [--monitor-no-query] [--pin VERSION\|--no-pin]` | Collapse selected servers behind one `mcptidy` entry. Hybrid search, search-first mode, and monitoring are on by default and written into the generated `serve` args. The `uvx` launcher is pinned to the running version unless you pass `--no-pin`. `--dry-run` prints a redacted diff and does not write files or the keychain. |
| `mcptidy unwrap [--profile NAME] [--restore-secrets]` | Restore the original config. Default unwrap keeps secret values in the OS keychain and writes keychain references. `--restore-secrets` writes the original secret values back into `mcp.json`. |
| `mcptidy serve --profile NAME [--mode bm25\|hybrid] [--require-search\|--no-require-search] [--monitor\|--no-monitor] [--monitor-no-query] [--call-timeout SECONDS]` | Stdio proxy used by the rewritten `mcp.json`. Hybrid ranking, search-first mode, and monitoring are on by default. Search-first mode rejects undiscovered `call_tool` names. Monitoring records local usage events. Tool calls have no timeout unless `--call-timeout` is set. |
| `mcptidy proxy URL [--client-id ID] [--redirect-port PORT] [--name SLUG] [--mode bm25\|hybrid] [--require-search\|--no-require-search] [--monitor\|--no-monitor] [--monitor-no-query] [--call-timeout SECONDS]` | One remote HTTP/OAuth server over stdio. Hybrid ranking, search-first mode, and monitoring are on by default. Tool calls have no timeout unless `--call-timeout` is set. |
| `mcptidy setup [--config PATH] [--client cursor\|vscode\|claude\|kiro\|windsurf] [--profile NAME] [--port N] [--timeout SECONDS] [--no-browser]` | Localhost setup page at `http://127.0.0.1:8788/` by default. Lists servers from the user's config, connects each one, and lets the user enable servers and tools before wrap. |
| `mcptidy dashboard [--port N] [--no-browser]` | Localhost usage dashboard at `http://127.0.0.1:8787/` by default. |
| `mcptidy auth status` / `mcptidy auth logout TARGET` | Inspect stored OAuth targets, or delete one target's keychain secrets. Other targets stay signed in. |
| `mcptidy secrets list [--json] [--config PATH] [--profile NAME]` | List stored API-key and OAuth secret references. Secret values are never printed. |
| `mcptidy secrets delete REF` | Delete one stored secret. `mcp.json` and profiles keep keychain references. |
| `mcptidy secrets delete --all --yes` | Delete every secret mcptidy stored, including API keys and OAuth sessions. `--yes` is required. |
| `mcptidy secrets update REF [--stdin]` | Replace one stored API-key secret from a hidden prompt or stdin. The value is never printed. |
| `mcptidy --verbose` / `-v` | Debug logging. OAuth may then print the full authorize URL, including `state`. |

Token counts use `tiktoken` `o200k_base`. If that encoding cannot be loaded, output labels a `chars/4` fallback. On a machine without a local tiktoken cache, the first `o200k_base` load may download that encoding. Later runs reuse the cache.

Cursor and Claude Code can already defer tool definitions. The audit still reports the measured `tools/list` size, which is the number that matters for clients that load every tool up front and for hard caps such as VS Code's 128-tool limit.

## Security model

- OAuth access and refresh tokens are stored in the OS keychain: macOS Keychain, Windows Credential Manager, or Linux Secret Service (`keyring` service `mcptidy`).
- If no secure keyring backend is available, mcptidy fails closed. It does not write `tokens.json` or any other plaintext token file. Fail-closed checks always run; environment variables cannot select a plaintext or null keyring.
- Concurrent OAuth store updates are serialized with a lock file under the mcptidy home directory. The lock file holds no token data.
- Wrap profiles, backups, and usage logs are written under `~/.mcptidy/` with user-only permissions on POSIX.
- Secret-like `env` and `headers` values found at wrap time are stored in the OS keychain under service `mcptidy`. Wrap also vaults secret-like `args` (`--api-key=`, `--token`, `--header` authorization values, and token-shaped values such as `ghp_` or `sk-`) and secret-like URL query parameters (`api_key`, `token`, `access_token`, `key`, and similar). Profiles, backups, and default unwrap output keep keychain references, not the secret values. Ordinary flags such as `--count` and `--prefix`, filesystem paths, and non-secret query parameters are left unchanged. `wrap --dry-run` prints a redacted diff and resulting config; secret values are shown as keychain references, never in plaintext. `unwrap --restore-secrets` is the opt-in path that writes those original values back into `mcp.json`. If the keychain is unavailable, wrap and unwrap fail closed and do not write a plaintext secret file. A missing referenced secret also stops `--restore-secrets` and leaves the current config unchanged. URL validation errors and CLI errors hide query values.
- `mcptidy setup` stores API keys entered on the local page in the OS keychain under service `mcptidy`. The page shows connection state without secret values. A previously saved mcptidy key or OAuth token is reused. A key saved only by fastmcp-apikey-oauth is not reused yet, because that package has no supported public keychain read API; enter the key on the setup page so mcptidy can store it under its own reference. Setup binds to loopback only, rejects foreign `Host` headers, and rejects cross-site state-changing requests. A missing keychain stops setup and writes no secret file.
- Usage monitoring is on by default. Event files never store tokens, headers, argument values, or result bodies. Search query text is stored unless you pass `--monitor-no-query`. The dashboard shows that query-storage note. Pass `--no-monitor` to turn recording off. Usage files older than 14 days are deleted; the dashboard serves that recent window, capped at 5,000 events.
- OAuth browser login prints the local start URL. The full authorize URL, including `state`, is printed only with `--verbose`.
- `mcptidy auth logout TARGET` deletes only that target's OAuth secrets.
- `mcptidy secrets list` shows stored secret references only. `secrets delete`, `secrets delete --all --yes`, and `secrets update` change keychain entries without printing values and without writing secrets into `mcp.json`, profiles, or backups. Delete-all requires `--yes`. After a delete, existing keychain references remain, and the server cannot authenticate until the secret is stored again. The setup page exposes the same list, delete, delete-all, and update actions behind the existing loopback Host and cross-site checks.
- Static `Authorization: Bearer` headers in `mcp.json` are passed through to the upstream server, along with any other configured headers. Other headers do not disable OAuth: a 401 still starts browser login unless a bearer token is configured.
- `mcptidy proxy --client-id` uses that pre-registered client with the authorization server issuer discovered for the MCP URL. Without `--client-id`, login still uses Dynamic Client Registration.
- Collapsing `tools/list` changes discovery, not authorization. Search-first mode is on by default, so `call_tool` rejects tools this session has not discovered via `search_tools`. Pass `--no-require-search` to allow direct calls by name. Keep real access control on the upstream server.
- Tool descriptions from third-party servers are untrusted model input.
- Upstream catalogs are capped: 20 `tools/list` pages, 512 tools per server, 2048 tools total, 256-character tool names and titles, 2048-character descriptions, and 32 KiB input schemas. Oversized catalogs are truncated or skipped rather than loaded without bound.
- Connection and call errors shown to the model, written to stderr, or stored in usage logs have URLs and credential-like values redacted. Stdio child stderr is redacted the same way, including `--flag` secrets a server echoes.

## FastMCP helper

For a FastMCP 4.x server you own:

```python
from fastmcp import FastMCP
from mcptidy import enable_mcptidy

mcp = FastMCP("billing")

@mcp.tool
def list_invoices(limit: int = 10) -> list[str]:
    """List recent invoices."""
    return ["inv_1"]

enable_mcptidy(mcp)
mcp.run()
```

Install the extra with `pip install 'mcptidy[fastmcp]'`. `enable_mcptidy` subclasses FastMCP's `BaseSearchTransform` and uses mcptidy's default hybrid ranking (BM25 fused with the bundled potion-base-4M model) and compact result lines. Pass `mode="bm25"` to opt out. It composes with `fastmcp-apikey-oauth`: authentication stays on `FastMCP(auth=...)`, discovery stays on the transform. mcptidy does not import or depend on `fastmcp-apikey-oauth`.

A localhost FastMCP server that uses `fastmcp-apikey-oauth` as its OAuth facade can sit behind the local mcptidy gateway as a normal HTTP upstream. The client still talks only to mcptidy. `enable_mcptidy` on that same upstream is optional: the facade handles login, and the gateway handles discovery. If the upstream also runs `enable_mcptidy`, the gateway indexes that server's `search_tools` and `call_tool`. Do not put a fastmcp-apikey-oauth `stdio` or `proxy` launcher between mcptidy and the real server.

`enable_mcptidy(mcp)` applies the same search-first rule by default and appends it to the server instructions. Tools passed as `always_visible` stay callable without a search. Pass `require_search=False` to opt out. `call_tool` also runs the same argument schema checks as the stdio proxy before dispatch.

`enable_mcptidy(mcp)` also records the same local usage events by default. Pass `monitor=False` to opt out. `monitor_no_query=True` keeps monitoring on and omits search query text.

## Comparison

| | mcptidy | lazy-mcp | mcptrim |
| --- | --- | --- | --- |
| Reads existing `mcp.json` | Yes | Own `servers.json` | Config / wrap helpers |
| Token audit | `audit` | No dedicated audit command | `inspect` (Go install) |
| Meta-tools | 2, flat `call_tool` arguments | 4, nested `parameters` | 3 |
| Remote OAuth | Yes, OS keychain | Yes, `tokens.json` | Not documented |
| Install | `uvx mcptidy` | Multiple ecosystems | `go install` |
| Undo | `unwrap` | Manual config edit | Manual |

Hiding tools is not a permission system. Hosts that already search tools on the client side will see a smaller win than clients that load every definition up front.

## Benchmark

```bash
python benchmarks/token_benchmark.py
```

The script starts realistic mock MCP servers, counts exact `tools/list` tokens with `tiktoken/o200k_base`, wraps them with mcptidy, and counts again. A local run of `python benchmarks/token_benchmark.py` measured:

| advertised tools | before wrap | after wrap (`search_tools` + `call_tool`) | saved |
| --- | ---: | ---: | ---: |
| 62 | 5976 | 185 | 5791 (96.9%) |
| 102 | 9872 | 185 | 9687 (98.1%) |

Those catalogs are the generated 60- and 100-tool servers plus two extra lookup tools on each mock. Re-run the script before citing numbers in another environment.

Search ranking hit-rate:

```bash
python benchmarks/hit_rate/harness.py
```

The headline metric is the realistic catalogs (98 labeled queries). See `benchmarks/hit_rate/README.md`.

## Development

```bash
python -m pip install -e ".[dev]"
pytest
python -m build
twine check --strict dist/*
```

The bundled potion-base-4M weights are MIT-licensed; see `src/mcptidy/models/potion-base-4M/LICENSE`. Python 3.11+. MIT License. Copyright 2026 Carlos Gomez.
