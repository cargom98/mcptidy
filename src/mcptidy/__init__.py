"""mcptidy: audit MCP tool-list token cost and collapse noisy servers behind two tools."""

from __future__ import annotations

__version__ = "0.1.2"

__all__ = ["__version__", "enable_mcptidy"]


def __getattr__(name: str):
    if name == "enable_mcptidy":
        from mcptidy.fastmcp_helper import enable_mcptidy

        return enable_mcptidy
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
