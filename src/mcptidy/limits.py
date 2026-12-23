"""Hard caps for untrusted upstream MCP catalogs."""

from __future__ import annotations

# Typical MCP servers expose tens to low hundreds of tools. These caps sit well
# above that range so legitimate catalogs stay intact, while a broken or hostile
# server cannot grow memory without bound during audit or serve.
MAX_LIST_PAGES = 20
MAX_TOOLS_PER_SERVER = 512
MAX_TOTAL_TOOLS = 2048
MAX_TOOL_NAME_CHARS = 256
MAX_TITLE_CHARS = 256
MAX_DESCRIPTION_CHARS = 2048
MAX_SCHEMA_BYTES = 32_768
MAX_CURSOR_CHARS = 1024

# Usage logs are local and unbounded unless capped. The dashboard reads a recent
# window by default so a long-running proxy cannot grow the snapshot without bound.
USAGE_RETENTION_DAYS = 14
DASHBOARD_EVENT_LIMIT = 5000
