"""Contracts for search-result selection and recovery progress detection."""

from __future__ import annotations

import hashlib
import json
import re

from .schemas import FailureTriageResult


def search_result_selection_stalled(text: str) -> bool:
    """Return whether Runner evidence shows search results but no selected entry."""

    if not text:
        return False
    lower = text.lower()
    if "search result selection stalled" in lower or "页面仍无可验证变化" in text:
        return True
    snapshot_pattern = re.compile(
        r"textbox[^\n]*:\s*(?P<query>[^\n]{2,80})\n(?:(?!```)[\s\S]){0,700}?"
        r"\[cursor=pointer\]:\s*(?P=query)(?:\s|$)",
        flags=re.I,
    )
    return snapshot_pattern.search(text) is not None


def search_selection_failure_triage(text: str) -> FailureTriageResult:
    evidence = []
    for line in text.splitlines():
        cleaned = re.sub(r"\s+", " ", line).strip()
        if not cleaned:
            continue
        lower = cleaned.lower()
        if any(
            marker in lower
            for marker in (
                "cursor=pointer",
                "search result selection stalled",
                "页面仍无可验证变化",
                "输入关键字进行搜索",
            )
        ):
            evidence.append(cleaned[:300])
        if len(evidence) >= 6:
            break
    return FailureTriageResult(
        category="search_result_selection_gap",
        confidence=0.98,
        summary=(
            "The search completed and the requested result is visibly available, but the executable flow did not "
            "select a real result entry and verify navigation/content change before continuing."
        ),
        recommended_action="regenerate_with_verified_search_result_selection",
        recommended_owner="generator",
        healer_allowed=False,
        should_rerun_planner=False,
        should_rerun_generator=True,
        requires_codebase_change=False,
        is_environment_blocker=False,
        reasons=[
            "Runner evidence shows the query remains in the search field and a same-name cursor/pointer result is visible.",
            "Downstream assertions ran while the browser was still on the search-result surface.",
            "The next candidate must use search_and_select/searchAndSelectResult and prove page, tab, or content state changed.",
        ],
        evidence=evidence,
        steps=[
            "Search contract guard inspected the first failing Runner snapshot.",
            "Classified failure as search_result_selection_gap with confidence 0.98.",
            "Generator owns the next candidate and must add a verified search-result selection.",
        ],
    )


def recovery_behavior_fingerprint(code: str) -> str:
    """Hash executable interaction behavior while ignoring assertion-only edits."""

    behavior = code or ""
    assertion_patterns = (
        r"await\s+expect\s*\([\s\S]*?\)\s*(?:\.[A-Za-z][A-Za-z0-9_]*\s*\([^;]*?\))+\s*;",
        r"await\s+(?:expectPageOrPanelContains|expectModalOpen|expectModalClosed|expectActionCompleted|"
        r"expectTodoCount|takeEvidenceScreenshot)\s*\([\s\S]*?\)\s*;",
    )
    for pattern in assertion_patterns:
        behavior = re.sub(pattern, "", behavior, flags=re.I)
    behavior = re.sub(r"(?m)^\s*import\s+.*?;\s*$", "", behavior)
    behavior = re.sub(r"(?m)^\s*//.*$", "", behavior)
    behavior = re.sub(r"\s+", " ", behavior).strip().lower()
    return hashlib.sha256(behavior.encode("utf-8")).hexdigest()[:16]


_ORACLE_PROGRESS_CATEGORIES = frozenset(
    {
        "postcondition_oracle_gap",
        "action_outcome_oracle_gap",
        "assertion_or_oracle_gap",
        "modal_oracle_or_helper_gap",
    }
)
_PLANNER_PROGRESS_CATEGORIES = frozenset(
    {
        "business_test_data_discovery",
        "planner_observation_gap",
        "auth_or_session",
    }
)
_GENERATOR_SPEC_PROGRESS_CATEGORIES = frozenset(
    {
        "generated_spec_invalid",
        "generator_contract_gap",
        "dsl_capability_gap",
    }
)


def _normalized_progress_text(value: str) -> str:
    value = re.sub(r"(?m)^\s*//.*$", "", value or "")
    return re.sub(r"\s+", " ", value).strip().lower()


def _interaction_action_dsl(action_dsl: str) -> str:
    """Return executable DSL behavior without assertion-only actions.

    Recovery proposals are allowed to change an assertion for an oracle failure,
    but a locator/interation failure must demonstrate an interaction delta.  A
    small JSON projection is more stable than comparing generated TypeScript
    formatting and deliberately falls back to the original text on malformed
    input so the guard never weakens validation.
    """

    try:
        payload = json.loads(action_dsl or "")
    except (json.JSONDecodeError, TypeError, ValueError):
        return _normalized_progress_text(action_dsl)
    if isinstance(payload, list):
        steps = payload
    elif isinstance(payload, dict):
        steps = payload.get("steps") if isinstance(payload.get("steps"), list) else []
    else:
        steps = []
    interactions = []
    for step in steps:
        if not isinstance(step, dict):
            interactions.append(step)
            continue
        action = str(step.get("action") or "").strip().lower()
        if action.startswith("expect_") or action in {"take_evidence_screenshot"}:
            continue
        interactions.append(step)
    return json.dumps(interactions, ensure_ascii=False, sort_keys=True, default=str)


def recovery_progress_fingerprint(
    code: str,
    *,
    action_dsl: str = "",
    category: str = "",
    plan_markdown: str = "",
) -> str:
    """Hash the kind of progress required by the current failure category.

    A single assertion-stripped fingerprint incorrectly rejects valid Oracle
    repairs.  The success-first loop therefore compares category-specific
    semantics: interaction failures require changed executable behavior,
    Oracle failures include assertions/DSL, and Planner failures include the
    refreshed observation/plan checkpoint.  Exact source deduplication remains
    a separate, stricter guard at the service boundary.
    """

    normalized_category = (category or "unknown").strip().lower()
    if normalized_category in _ORACLE_PROGRESS_CATEGORIES | _GENERATOR_SPEC_PROGRESS_CATEGORIES:
        material = "\n".join(
            (
                _normalized_progress_text(action_dsl),
                _normalized_progress_text(code),
            )
        )
    elif normalized_category in _PLANNER_PROGRESS_CATEGORIES:
        material = "\n".join(
            (
                _normalized_progress_text(plan_markdown),
                _interaction_action_dsl(action_dsl),
                recovery_behavior_fingerprint(code),
            )
        )
    elif normalized_category in {"execution_context_recovery"}:
        context_lines = "\n".join(
            line
            for line in (code or "").splitlines()
            if any(
                marker in line.lower()
                for marker in ("page", "popup", "dialog", "drawer", "opener", "context", "url")
            )
        )
        material = "\n".join(
            (
                _interaction_action_dsl(action_dsl),
                _normalized_progress_text(context_lines),
            )
        )
    else:
        material = "\n".join(
            (
                _interaction_action_dsl(action_dsl),
                recovery_behavior_fingerprint(code),
            )
        )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def recovery_requires_interaction_progress(category: str) -> bool:
    return category in {
        "search_result_selection_gap",
        "planner_observation_gap",
        "post_login_intermediate_state",
    }
