"""Removed Smart Reuse Adapter compatibility entry point.

Saved-case adaptation was Agent-owned reuse.  The test platform now supplies
direct-parent versions through ``generation_context`` and the canonical
Planner -> Generator path must collect fresh evidence for the current target.
"""

from __future__ import annotations

from typing import Any

from .schemas import CaseAdaptResult


async def adapt_saved_case_with_llm(
    *,
    task: Any,
    source_instruction: str,
    source_plan_markdown: str,
    source_generated_code: str,
    provider_id: str,
    model_name: str,
) -> CaseAdaptResult:
    """Return a deterministic refusal; never invoke an LLM or read local assets."""

    return CaseAdaptResult(
        success=False,
        summary="Agent-side Smart Reuse Adapter is disabled; use platform generation_context.",
        error="CASE_REUSE_DISABLED: TEST_DATA_REQUIRED; run Planner to collect fresh evidence.",
        steps=[
            "Case Adapter was not run because Agent-owned case reuse is removed.",
            "Planner must collect fresh page evidence before Generator runs.",
        ],
    )
