"""Logging helpers. stdout is reserved for MCP JSON-RPC; logs always go to stderr."""

from __future__ import annotations

import logging
import sys

_CONFIGURED = False


def configure_logging(level: int | None = None) -> None:
    global _CONFIGURED
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s mcptidy: %(message)s"))
    root = logging.getLogger("mcptidy")
    if not _CONFIGURED:
        root.handlers.clear()
        root.addHandler(handler)
        root.propagate = False
        _CONFIGURED = True
        if level is None:
            level = logging.INFO
    if level is not None:
        root.setLevel(level)
        for existing in root.handlers:
            existing.setLevel(level)


def get_logger(name: str = "mcptidy") -> logging.Logger:
    configure_logging()
    return logging.getLogger(name)
