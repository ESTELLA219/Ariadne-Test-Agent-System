"""Deployment-safe source and runtime filesystem roots."""

from __future__ import annotations

import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _runtime_root() -> Path:
    configured = os.getenv("AGENT_RUNTIME_ROOT", "").strip()
    if not configured:
        return PROJECT_ROOT
    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


RUNTIME_ROOT = _runtime_root()
