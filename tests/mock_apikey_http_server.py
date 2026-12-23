"""HTTP MCP server that requires a configured API-key header."""

from __future__ import annotations

import argparse

import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

try:
    from mock_stdio_server import build_server
except ImportError:  # pragma: no cover - imported as tests.mock_apikey_http_server
    from tests.mock_stdio_server import build_server


class RequireHeader:
    def __init__(self, app: ASGIApp, header: str, expected: str) -> None:
        self.app = app
        self.header = header.lower().encode("latin-1")
        self.expected = expected

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = {key.lower(): value for key, value in scope.get("headers") or []}
            got = headers.get(self.header, b"").decode("latin-1")
            if got != self.expected:
                body = b'{"error":"missing api key"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode("ascii")),
                            (b"www-authenticate", b"Bearer"),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=18)
    parser.add_argument("--prefix", default="httpkey")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--header", default="Authorization")
    parser.add_argument("--expect", required=True)
    args = parser.parse_args()
    mcp = build_server(args.count, args.prefix)
    app = RequireHeader(mcp.streamable_http_app(), args.header, args.expect)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
