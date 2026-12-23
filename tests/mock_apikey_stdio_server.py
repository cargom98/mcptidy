"""Stdio MCP server that refuses to start unless EXAMPLE_API_KEY matches."""

from __future__ import annotations

import argparse
import os
import sys

try:
    from mock_stdio_server import build_server
except ImportError:  # pragma: no cover - imported as tests.mock_apikey_stdio_server
    from tests.mock_stdio_server import build_server

EXPECTED_ENV = "EXAMPLE_API_KEY"
EXPECTED_VALUE = "dummy-stdio-gateway-key-VALUE-aa11"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=18)
    parser.add_argument("--prefix", default="keyed")
    args = parser.parse_args()
    got = os.environ.get(EXPECTED_ENV, "")
    if got != EXPECTED_VALUE:
        sys.stderr.write(f"{EXPECTED_ENV} is missing or does not match\n")
        raise SystemExit(2)
    build_server(args.count, args.prefix).run(transport="stdio")


if __name__ == "__main__":
    main()
