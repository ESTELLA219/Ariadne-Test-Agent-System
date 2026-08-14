"""Minimal Web testing agent package with lazy public graph exports."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .graph import AgentRunResult, run_web_test_agent

__all__ = ["AgentRunResult", "run_web_test_agent"]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import graph

    return getattr(graph, name)
