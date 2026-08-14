"""Central browser visibility policy for Agent-owned Playwright processes."""

from __future__ import annotations

import os

from .safety import is_truthy


def force_headed_enabled() -> bool:
    """Return the legacy Agent-local default for requests without a mode."""

    return is_truthy(os.getenv("AGENT_FORCE_HEADED"))


def effective_browser_headless(requested: bool | None) -> bool | None:
    """Resolve browser visibility without overriding an explicit caller choice.

    The test platform owns an explicit ``browser_headless`` value. Agent-local
    defaults are consulted only for legacy/local callers that omit the field.
    """

    if requested is not None:
        return requested
    if force_headed_enabled():
        return False
    return None


def browser_visibility_snapshot(requested: bool | None) -> dict[str, bool | None]:
    """Return auditable requested/effective browser visibility state."""

    effective = effective_browser_headless(requested)
    return {
        "browser_headless_requested": requested,
        "browser_headless_effective": effective,
        "browser_headed_effective": None if effective is None else not effective,
        "browser_force_headed": requested is None and force_headed_enabled(),
    }
