"""Logging helpers. stdout is reserved for MCP JSON-RPC; logs always go to stderr."""

from __future__ import annotations

import logging
import sys

_CONFIGURED = False


def configure_logging(level: int = logging.INFO) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s mcptidy: %(message)s"))
    root = logging.getLogger("mcptidy")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    root.propagate = False
    _CONFIGURED = True


def get_logger(name: str = "mcptidy") -> logging.Logger:
    configure_logging()
    return logging.getLogger(name)
