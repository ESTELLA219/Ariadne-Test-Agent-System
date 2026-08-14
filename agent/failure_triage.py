"""Deterministic failure triage for Runner evidence."""

from __future__ import annotations

import re

from .detail_contract import detail_presentation_evidence
from .post_login_contract import post_login_intermediate_failure
from .safety import redact_sensitive_text
from .schemas import FailureTriageResult, NormalizedFailureCategory, RunnerResult, UnknownFailurePolicy


MAX_TRIAGE_TEXT_CHARS = 60000
MAX_EVIDENCE_ITEMS = 6

_PLANNER_RECOVERY_CATEGORIES = frozenset(
    {
        "business_test_data_discovery",
        "planner_observation_gap",
        "auth_or_session",
    }
)
_GENERATOR_RECOVERY_CATEGORIES = frozenset(
    {
        "generated_spec_invalid",
        "post_login_intermediate_state",
        "detail_presentation_mismatch",
        "modal_oracle_or_helper_gap",
        "generator_contract_gap",
        "postcondition_oracle_gap",
        "action_outcome_oracle_gap",
        "assertion_or_oracle_gap",
        "dsl_capability_gap",
        "search_result_selection_gap",
    }
)
_STOP_RECOVERY_CATEGORIES = frozenset(
    {
        "passed",
        "auth_environment_blocker",
        "environment_or_dependency",
    }
)


def single_recovery_owner(
    *,
    category: str,
    recommended_owner: str,
    should_rerun_planner: bool,
    should_rerun_generator: bool,
    is_environment_blocker: bool,
) -> str:
    """Collapse historical multi-stage recommendations to one recovery owner.

    Generator may compile a refreshed Planner plan, but that compilation is not
    a second recovery decision.  The returned value is therefore always one of
    ``planner``, ``generator``, ``healer``, or ``stop``.
    """

    normalized_category = (category or "unknown").strip().lower()
    if is_environment_blocker or normalized_category in _STOP_RECOVERY_CATEGORIES:
        return "stop"
    if normalized_category in _PLANNER_RECOVERY_CATEGORIES:
        return "planner"
    if normalized_category in _GENERATOR_RECOVERY_CATEGORIES:
        return "generator"
    if normalized_category == "execution_context_recovery":
        return "planner" if should_rerun_planner else "healer"
    owner = (recommended_owner or "").strip().lower()
    if owner in {"planner", "generator", "healer", "stop"}:
        return owner
    if should_rerun_planner:
        return "planner"
    if should_rerun_generator:
        return "generator"
    return "healer"


def normalized_failure_category(
    category: str,
    *,
    terminal_status: str = "",
    is_environment_blocker: bool = False,
) -> NormalizedFailureCategory:
    """Map operational triage to the stable reporting taxonomy without replacing it."""

    normalized = (category or "unknown").strip().lower()
    terminal = (terminal_status or "").strip().upper()
    if terminal == "SUT_DEFECT":
        return "APPLICATION_BUG"
    if normalized in {"auth_environment_blocker", "auth_or_session"}:
        return "AUTH_OR_PERMISSION_BLOCKED"
    if normalized in {"business_test_data_discovery"}:
        return "TEST_DATA_REQUIRED"
    if is_environment_blocker or normalized in {"environment_or_dependency"}:
        return "ENVIRONMENT_BLOCKED"
    if normalized in {"unknown", ""}:
        return "UNKNOWN"
    return "TEST_IMPLEMENTATION_ERROR"


def apply_unknown_failure_policy(
    triage: FailureTriageResult,
    policy: UnknownFailurePolicy,
) -> FailureTriageResult:
    if triage.category != "unknown" or policy == "single_diagnostic_heal":
        return triage
    return triage.model_copy(
        update={
            "recommended_action": "stop_and_record_internal_capability_gap",
            "recommended_owner": "stop",
            "healer_allowed": False,
            "reasons": [
                *triage.reasons,
                "Unknown-failure policy is stop; no unbounded or speculative Healer mutation is allowed.",
            ],
            "steps": [
                *triage.steps,
                "Harness stopped the unknown branch and kept it internal for capability learning.",
            ],
        }
    )


def _combined_failure_text(
    result: RunnerResult,
    *,
    generated_code: str = "",
    action_dsl: str = "",
    approved_plan: str = "",
    failure_context: str = "",
) -> str:
    parts = [
        result.summary,
        result.error or "",
        result.stdout,
        result.stderr,
        "\n".join(result.error_context_texts),
        "\n".join(result.steps),
        failure_context,
    ]
    return redact_sensitive_text("\n\n".join(part for part in parts if str(part).strip()))[-MAX_TRIAGE_TEXT_CHARS:]


def _matching_evidence(text: str, patterns: tuple[str, ...]) -> list[str]:
    evidence: list[str] = []
    for line in text.splitlines():
        cleaned = re.sub(r"\s+", " ", line).strip()
        if not cleaned:
            continue
        lower = cleaned.lower()
        if any(pattern in lower for pattern in patterns):
            evidence.append(cleaned[:300])
        if len(evidence) >= MAX_EVIDENCE_ITEMS:
            break
    return evidence


def _contains(text: str, patterns: tuple[str, ...]) -> bool:
    lower = text.lower()
    return any(pattern in lower for pattern in patterns)


_STRUCTURED_LOCATOR_FAILURE_TYPES = frozenset(
    {
        "LOCATOR_NOT_FOUND",
        "LOCATOR_HIDDEN",
        "LOCATOR_AMBIGUOUS",
        "LOCATOR_WRONG_CANDIDATE",
        "TEXT_ALIAS_MISMATCH",
        "ELEMENT_DISABLED",
        "STALE_ELEMENT",
    }
)
_STRUCTURED_POSTCONDITION_FAILURE_TYPES = frozenset({"POSTCONDITION_FAILED"})
_STRUCTURED_FAILURE_TYPE_PATTERN = re.compile(
    r"[\"']failure_type[\"']\s*:\s*[\"'](?P<failure_type>[A-Z_]+)[\"']",
    flags=re.I,
)

def _structured_locator_failure_types(result: RunnerResult, text: str) -> list[str]:
    """Prefer Runner's first-class locator diagnosis over incidental log vocabulary."""

    values = [
        str(getattr(diagnostic, "failure_type", "") or "").upper()
        for diagnostic in result.failure_diagnostics
    ]
    values.extend(match.group("failure_type").upper() for match in _STRUCTURED_FAILURE_TYPE_PATTERN.finditer(text))
    return list(dict.fromkeys(value for value in values if value in _STRUCTURED_LOCATOR_FAILURE_TYPES))


def _structured_postcondition_failure_types(result: RunnerResult, text: str) -> list[str]:
    """Return explicit assertion-oracle failures before scanning incidental page text.

    Accessibility snapshots contain arbitrary element refs such as ``e401`` and
    historical login text.  Neither is allowed to turn a structured assertion
    failure on an authenticated target page into an authentication failure.
    """

    values = [
        str(getattr(diagnostic, "failure_type", "") or "").upper()
        for diagnostic in result.failure_diagnostics
    ]
    values.extend(match.group("failure_type").upper() for match in _STRUCTURED_FAILURE_TYPE_PATTERN.finditer(text))
    return list(
        dict.fromkeys(value for value in values if value in _STRUCTURED_POSTCONDITION_FAILURE_TYPES)
    )


def _contains_auth_http_status(text: str) -> bool:
    """Match real HTTP 401/403 evidence without matching ARIA refs like e401."""

    return bool(
        re.search(
            r"(?i)(?:"
            r"\bhttp(?:/\d(?:\.\d)?)?\s*(?:status|error)?\s*[:=-]?\s*(?:401|403)\b"
            r"|\bstatus(?:\s+code)?\s*[:=]\s*(?:401|403)\b"
            r"|\bresponse\s+(?:status\s*)?(?:401|403)\b"
            r")",
            text,
        )
    )


def _without_static_generated_guards(text: str) -> str:
    ignored_fragments = (
        "502 bad gateway|503 service unavailable|504 gateway timeout|500 internal server error|404 not found",
        "/502 bad gateway",
        "not.tocontaintext",
    )
    lines = []
    for line in text.splitlines():
        lower = line.lower()
        if any(fragment in lower for fragment in ignored_fragments):
            continue
        lines.append(line)
    return "\n".join(lines)


def _without_test_source_sections(text: str) -> str:
    return re.sub(r"(?ms)^# Test source\s*$.*", "", text)


def _generated_captcha_fill_after_login(generated_code: str) -> bool:
    lower = generated_code.lower()
    login_index = lower.find("loginwithfields(")
    if login_index < 0:
        return False
    after_login = generated_code[login_index:]
    captcha_fill = re.search(
        r"getBy(?:Label|Placeholder)\(\s*([\"']).{0,40}(?:captcha|verification|verify|code|\u9a8c\u8bc1\u7801|\u6821\u9a8c\u7801).{0,40}\1\s*\)",
        after_login,
        flags=re.I,
    )
    return captcha_fill is not None


def _result(
    *,
    category: str,
    confidence: float,
    summary: str,
    recommended_action: str,
    recommended_owner: str,
    healer_allowed: bool,
    reasons: list[str],
    evidence: list[str],
    should_rerun_planner: bool = False,
    should_rerun_generator: bool = False,
    requires_codebase_change: bool = False,
    is_environment_blocker: bool = False,
) -> FailureTriageResult:
    recovery_owner = single_recovery_owner(
        category=category,
        recommended_owner=recommended_owner,
        should_rerun_planner=should_rerun_planner,
        should_rerun_generator=should_rerun_generator,
        is_environment_blocker=is_environment_blocker,
    )
    should_rerun_planner = recovery_owner == "planner"
    should_rerun_generator = recovery_owner == "generator"
    healer_allowed = recovery_owner == "healer"
    steps = [
        "Failure triage read Runner summary, error, stdout/stderr, Playwright error contexts, and generated artifacts.",
        f"Classified failure as {category} with confidence {confidence:.2f}.",
        f"Recommended next action: {recommended_action}.",
    ]
    if not healer_allowed:
        steps.append("Healer is not the primary repair path for this category.")
    return FailureTriageResult(
        category=category,
        normalized_category=normalized_failure_category(
            category,
            is_environment_blocker=is_environment_blocker,
        ),
        confidence=confidence,
        summary=summary,
        recommended_action=recommended_action,
        recommended_owner=recovery_owner,
        healer_allowed=healer_allowed,
        should_rerun_planner=should_rerun_planner,
        should_rerun_generator=should_rerun_generator,
        requires_codebase_change=requires_codebase_change,
        is_environment_blocker=is_environment_blocker,
        reasons=reasons,
        evidence=evidence,
        steps=steps,
    )


def triage_runner_failure(
    result: RunnerResult,
    *,
    generated_code: str = "",
    action_dsl: str = "",
    approved_plan: str = "",
    failure_context: str = "",
) -> FailureTriageResult:
    """Classify a failed Runner result and recommend the next automated route."""

    if result.success:
        return _result(
            category="passed",
            confidence=1.0,
            summary="Runner passed; no failure triage is needed.",
            recommended_action="none",
            recommended_owner="stop",
            healer_allowed=False,
            reasons=["Runner returned success=True."],
            evidence=[],
        )

    text = _combined_failure_text(
        result,
        generated_code=generated_code,
        action_dsl=action_dsl,
        approved_plan=approved_plan,
        failure_context=failure_context,
    )
    text = _without_test_source_sections(text)
    lower = text.lower()

    human_blocked = re.search(
        r"human_blocked:(?P<reason>credentials_invalid|account_locked|captcha_or_mfa|permission_denied)",
        lower,
    )
    if human_blocked:
        reason = human_blocked.group("reason").upper()
        return _result(
            category="auth_environment_blocker",
            confidence=1.0,
            summary=f"Authentication recovery reached an explicit human-only blocker: {reason}.",
            recommended_action="resolve_explicit_auth_blocker_then_resume_failed_step",
            recommended_owner="stop",
            healer_allowed=False,
            should_rerun_planner=False,
            should_rerun_generator=False,
            is_environment_blocker=True,
            reasons=[
                "The execution-context guard attempted only supported automatic recovery.",
                "The page explicitly reported invalid credentials, account lock, CAPTCHA/MFA, or permission denial.",
            ],
            evidence=_matching_evidence(text, ("human_blocked:",)),
        )

    login_stage_failure = next(
        (
            diagnostic
            for diagnostic in result.failure_diagnostics
            if str(getattr(diagnostic, "failure_stage", "") or "").casefold() == "loginwithfields"
            and str(getattr(diagnostic, "failure_type", "") or "").upper()
            in {"AUTH_STATE_NOT_READY", "PORTAL_SELECTION_REQUIRED"}
        ),
        None,
    )
    if login_stage_failure is not None:
        failure_type = str(login_stage_failure.failure_type or "").upper()
        if failure_type == "PORTAL_SELECTION_REQUIRED":
            return _result(
                category="post_login_intermediate_state",
                confidence=1.0,
                summary=(
                    "Runner evidence proves that login exposed a visible destination chooser; the helper or generated "
                    "flow must continue from that authenticated intermediate state."
                ),
                recommended_action="regenerate_candidate_with_visible_destination",
                recommended_owner="generator",
                healer_allowed=False,
                should_rerun_generator=True,
                reasons=[
                    "The login failure occurred inside loginWithFields, not a downstream business locator.",
                    "The current snapshot contains an explicit chooser prompt and visible choices.",
                ],
                evidence=[str(login_stage_failure.message or "")],
            )
        return _result(
            category="auth_or_session",
            confidence=0.99,
            summary="The login helper timed out before reaching a supported authenticated state.",
            recommended_action="refresh_planner_observation_for_login_transition",
            recommended_owner="planner",
            healer_allowed=False,
            should_rerun_planner=True,
            reasons=[
                "The failure stage is loginWithFields; generic locator wording from generated source is not authoritative.",
                "Planner must use the latest login/post-login evidence before Generator compiles a new candidate.",
            ],
            evidence=[str(login_stage_failure.message or "")],
        )

    locator_failure_types = _structured_locator_failure_types(result, text)
    if locator_failure_types:
        failure_type = locator_failure_types[0]
        return _result(
            category="locator_resolution",
            confidence=0.99,
            summary=(
                "Runner produced a structured locator failure on the active page. "
                "Healer must repair the target scope, role, alias, or current-step DSL before any broader "
                "authentication/planner retry."
            ),
            recommended_action="run_healer_once",
            recommended_owner="healer",
            healer_allowed=True,
            should_rerun_planner=False,
            should_rerun_generator=False,
            reasons=[
                f"Runner classified the failed interaction as {failure_type} with structured candidate evidence.",
                "Login/session words elsewhere in the dossier are historical context and must not override the failed locator action.",
            ],
            evidence=_matching_evidence(
                text,
                ("agent_runner_diagnostic:", '"failure_type"', failure_type.lower()),
            ),
        )

    business_context_missing = any(
        str(getattr(diagnostic, "failure_type", "") or "").upper() == "BUSINESS_CONTEXT_MISSING"
        for diagnostic in result.failure_diagnostics
    ) or any(
        marker in lower
        for marker in (
            '"failure_type":"business_context_missing"',
            '"failure_type": "business_context_missing"',
            "g013",
            "existing-business-value",
            "existing business value",
        )
    )
    if business_context_missing:
        return _result(
            category="business_test_data_discovery",
            confidence=0.99,
            summary=(
                "The case requires a real existing business value, but the generated artifact has no verified "
                "non-empty value, source evidence, or same-value result assertion."
            ),
            recommended_action="reexplore_existing_business_value_then_regenerate",
            recommended_owner="planner",
            healer_allowed=False,
            should_rerun_planner=True,
            should_rerun_generator=False,
            reasons=[
                "Planner must read the value from the current list, table, read-only detail, or controlled context.",
                "Healer cannot safely invent a name, ID, number, code, environment variable, or fixed row as replacement data.",
                "A same-field explicit empty/clear requirement remains valid and is not classified here.",
            ],
            evidence=_matching_evidence(
                text,
                ("business_context_missing", "g013", "existing business value", "test_data_required"),
            ),
        )

    execution_context_types = (
        "portal_selection_required",
        "auth_state_not_ready",
        "navigation_not_completed",
        "precondition_not_met",
    )
    matched_execution_context = next(
        (value.upper() for value in execution_context_types if value in lower),
        "",
    )
    if matched_execution_context:
        requires_live_reexploration = matched_execution_context in {
            "NAVIGATION_NOT_COMPLETED",
            "PRECONDITION_NOT_MET",
        }
        return _result(
            category="execution_context_recovery",
            confidence=0.98,
            summary=(
                "The requested business action ran before authentication, portal selection, navigation, or the "
                "required workbench surface was ready."
            ),
            recommended_action=(
                "reexplore_active_page_then_restore_precondition_and_replay_failed_action"
                if requires_live_reexploration
                else "restore_execution_context_then_replay_failed_action"
            ),
            recommended_owner="planner" if requires_live_reexploration else "healer",
            healer_allowed=True,
            should_rerun_planner=requires_live_reexploration,
            should_rerun_generator=True,
            requires_codebase_change=False,
            reasons=[
                f"Runner classified the active page state as {matched_execution_context}.",
                (
                    "The current activePage must be re-explored before repairing the failed action; an earlier workbench recovery path must not be replayed blindly from a deep business page."
                    if requires_live_reexploration
                    else "Automatic recovery must restore the supported precondition and replay the original failed action without weakening its locator."
                ),
            ],
            evidence=_matching_evidence(text, tuple(value for value in execution_context_types)),
        )

    if post_login_intermediate_failure(text):
        return _result(
            category="post_login_intermediate_state",
            confidence=0.99,
            summary=(
                "Login reached a portal/tenant/workspace choice screen, but the generated flow checked the login URL "
                "or started a business action before selecting the next destination."
            ),
            recommended_action="regenerate_candidate_with_visible_destination",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_planner=False,
            should_rerun_generator=True,
            requires_codebase_change=False,
            reasons=[
                "The Runner snapshot contains a visible authenticated choice surface.",
                "A login URL is not a reliable authentication oracle while that intermediate surface is visible.",
                "The next candidate must select the intended visible destination before checking URL or running downstream business actions.",
            ],
            evidence=[
                "Visible portal/tenant/workspace choice detected in Runner evidence.",
                "The first failure occurred before the selected workbench was ready.",
            ],
        )

    unexpected_blocker_patterns = (
        "页面出现“重置密码”阻断窗口",
        "runner unexpected blocking condition",
        '"category": "forced_password_reset"',
        '"category": "account_locked_or_disabled"',
        '"category": "required_identity_verification"',
    )
    if _contains(text, unexpected_blocker_patterns):
        return _result(
            category="auth_environment_blocker",
            confidence=0.99,
            summary=(
                "The Runner captured a high-confidence account or identity blocker that was not declared "
                "by the Test Goal, so generated-code repair cannot continue the business flow safely."
            ),
            recommended_action="resolve_account_blocker_then_rerun_auto",
            recommended_owner="stop",
            healer_allowed=False,
            should_rerun_planner=False,
            should_rerun_generator=False,
            is_environment_blocker=True,
            reasons=[
                "The Runner already converted visible page evidence into a structured unexpected-blocker diagnosis.",
                "Planner, Generator, and Healer must not dismiss a forced password-change or invent new account credentials.",
            ],
            evidence=_matching_evidence(text, unexpected_blocker_patterns),
        )

    environment_patterns = (
        "net::err_",
        "econnrefused",
        "enotfound",
        "dns",
        "502 bad gateway",
        "503 service unavailable",
        "504 gateway timeout",
        "500 internal server error",
        "browser executable doesn't exist",
        "please run the following command to download new browsers",
        "runner could not find npx",
        "dependency",
    )
    environment_text = _without_static_generated_guards(text)
    if _contains(environment_text, environment_patterns):
        return _result(
            category="environment_or_dependency",
            confidence=0.9,
            summary="Runner failed before the test logic could be trusted because the target environment or local Playwright dependency is unavailable.",
            recommended_action="fix_environment_then_rerun_runner",
            recommended_owner="stop",
            healer_allowed=False,
            is_environment_blocker=True,
            reasons=[
                "The failure evidence points to network/server/dependency availability, not generated test logic.",
                "Retrying Healer would only rewrite code around an external blocker.",
            ],
            evidence=_matching_evidence(environment_text, environment_patterns),
        )

    missing_generated_code_patterns = (
        "runner requires generated playwright test code",
    )
    if _contains(text, missing_generated_code_patterns):
        return _result(
            category="generated_spec_invalid",
            confidence=0.96,
            summary="Runner did not receive executable generated Playwright code, so the test never started.",
            recommended_action="regenerate_candidate_from_latest_failure",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_generator=True,
            reasons=[
                "The Runner failed during input validation before Playwright launched.",
                "Healer cannot repair an empty Runner input; the generated code must be restored from Generator or Action DSL.",
            ],
            evidence=_matching_evidence(text, missing_generated_code_patterns),
        )

    immutable_manifest_patterns = (
        "immutable_intent_validation_rejected",
        "immutable requirement hash changed",
        "immutable_intent_manifest_conflict",
    )
    if _contains(text, immutable_manifest_patterns):
        return _result(
            category="generated_spec_invalid",
            confidence=1.0,
            summary=(
                "Runner rejected the candidate because Generator omitted or changed frozen business intent. "
                "Regenerate the structured Action DSL with the exact Manifest rejection evidence before Playwright starts."
            ),
            recommended_action="rerun_generator_preserving_immutable_manifest",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_planner=False,
            should_rerun_generator=True,
            reasons=[
                "The immutable Manifest gate stopped execution before Playwright launched.",
                "The rejected protected value and expectation remain available in the original requirement and can be restored at the Action DSL layer without changing business intent.",
            ],
            evidence=_matching_evidence(text, immutable_manifest_patterns),
        )

    forbidden_generated_code_patterns = (
        "browser-side evaluate is not allowed",
        "browser-side init scripts are not allowed",
        "dynamic code execution is not allowed",
        "process execution is not allowed",
        "child_process is not allowed",
        "commonjs require is not allowed",
    )
    if _contains(text, forbidden_generated_code_patterns):
        return _result(
            category="generated_spec_invalid",
            confidence=0.94,
            summary="Runner rejected generated code because it contains forbidden browser-side script execution or unsafe runtime APIs.",
            recommended_action="regenerate_candidate_from_latest_failure",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_generator=True,
            reasons=[
                "The Runner failed during input validation before Playwright launched.",
                "Generator must rebuild the spec with audited helpers; the resulting candidate returns directly to Runner.",
            ],
            evidence=_matching_evidence(text, forbidden_generated_code_patterns),
        )

    preflight_patterns = (
        "runner rejected",
        "preflight",
        "syntaxerror",
        "no tests found",
        "cannot find module",
        "module not found",
        "not a complete executable playwright test spec",
        "playwright/spec",
        "from 'playwright/test'",
        'from "playwright/test"',
    )
    if _contains(text, preflight_patterns):
        return _result(
            category="generated_spec_invalid",
            confidence=0.88,
            summary="The generated TypeScript spec is invalid before or during Playwright discovery.",
            recommended_action="regenerate_candidate_from_latest_failure",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_generator=True,
            reasons=[
                "The failure is in executable spec shape, imports, syntax, or redacted placeholders.",
                "Generator must rebuild the spec from Action DSL; Runner alone performs live verification.",
            ],
            evidence=_matching_evidence(text, preflight_patterns),
        )

    evidence_helper_patterns = (
        "evidence full-page screenshot failed",
        "evidence screenshot skipped",
        "evidence screenshot failed",
        "screenshot timed out",
        "unsupported mime type \"null\"",
        "unsupported mime type 'null'",
        "path: unsupported mime type",
        "takeevidencescreenshot",
        "helpers\\evidence.ts",
        "helpers/evidence.ts",
        "page.screenshot",
    )
    if _contains(text, evidence_helper_patterns):
        return _result(
            category="helper_gap",
            confidence=0.9,
            summary="The run reached evidence collection, but the generated spec or shared screenshot capability needs an automatic repair and rerun.",
            recommended_action="run_healer_once",
            recommended_owner="healer",
            healer_allowed=True,
            requires_codebase_change=False,
            reasons=[
                "The failure occurred at an evidence helper boundary, so Healer can rebuild the generated spec and Runner can verify the result without tester code changes.",
                "The current shared helper already has bounded timeout and viewport fallback behavior; stale generated code must not be treated as a permanent capability gap.",
            ],
            evidence=_matching_evidence(text, evidence_helper_patterns),
        )

    detail_evidence = detail_presentation_evidence(text)
    if detail_evidence.mismatch:
        return _result(
            category="detail_presentation_mismatch",
            confidence=0.97,
            summary=(
                "The detail action reached the requested detail surface, but the generated oracle used a "
                "modal-only shape or the clicked view-control label instead of observed detail evidence."
            ),
            recommended_action="regenerate_candidate_with_shape_agnostic_detail_evidence",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_generator=True,
            requires_codebase_change=False,
            reasons=[
                "The failure is in presentation-shape detection, not in the click or business navigation.",
                "The next candidate must verify an observed detail title/body or observed detail URL across page/tab/modal/drawer shapes.",
                "A view-control label such as 查看详情 is not detail content and must not be part of an all-of assertion.",
                "If the flow asks to leave details, it must use return_from_detail instead of a modal-only close.",
            ],
            evidence=list(detail_evidence.reasons),
        )
    modal_interaction_patterns = (
        "closemodal failed",
        "close modal failed",
        "close drawer failed",
        "could not close modal",
        "could not close drawer",
        "modal close button",
        "drawer close button",
    )
    modal_oracle_patterns = (
        "expectmodalopen",
        "expectmodalclosed",
        "expected modal",
        "expected dialog",
        "modal title",
        "dialog title",
    )
    if _contains(text, modal_interaction_patterns) and not _contains(text, modal_oracle_patterns):
        return _result(
            category="helper_gap",
            confidence=0.88,
            summary="The requested dialog/drawer was reached, but its local close interaction did not complete.",
            recommended_action="run_healer_once_with_latest_dialog_evidence",
            recommended_owner="healer",
            healer_allowed=True,
            reasons=[
                "The failure is in a local dialog/drawer interaction rather than target understanding or generated business coverage.",
                "Healer should repair scope, close control, or wait behavior using the latest active-page evidence.",
            ],
            evidence=_matching_evidence(text, modal_interaction_patterns),
        )
    modal_patterns = (
        "expectmodalopen",
        "expectmodalclosed",
        "closemodal",
        "modal or drawer",
        "\u5f39\u7a97",
        "\u5bf9\u8bdd\u6846",
        "\u62bd\u5c49",
    )
    if _contains(text, modal_patterns):
        return _result(
            category="modal_oracle_or_helper_gap",
            confidence=0.86,
            summary="The run reached a dialog/drawer assertion or close step, but the modal title/container oracle did not match the real UI.",
            recommended_action="regenerate_candidate_with_modal_evidence",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_generator=True,
            requires_codebase_change=False,
            reasons=[
                "The failure evidence points at expectModalOpen/closeModal/expectModalClosed, not authentication.",
                "Generator should rebuild the modal title/container oracle from evidence and return one new candidate to Runner.",
            ],
            evidence=_matching_evidence(text, modal_patterns),
        )

    captcha_order_patterns = (
        "captcha",
        "\u9a8c\u8bc1\u7801",
        "\u6821\u9a8c\u7801",
        "\u8be5\u9879\u4e3a\u5fc5\u586b\u9879",
        "required",
    )
    if _generated_captcha_fill_after_login(generated_code) and _contains(text, captcha_order_patterns):
        return _result(
            category="generator_contract_gap",
            confidence=0.9,
            summary="The generated spec submitted login before filling the fixed captcha/verification field.",
            recommended_action="rerender_with_captcha_inside_login_with_fields",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_generator=True,
            requires_codebase_change=False,
            reasons=[
                "The generated code calls loginWithFields before a separate captcha fill, so the login attempt is submitted with an empty captcha.",
                "Fixed captcha values belong inside login_with_fields; Generator owns the next candidate and Runner validates it.",
            ],
            evidence=_matching_evidence(text, captcha_order_patterns),
        )

    login_helper_gap_patterns = (
        "loginwithfields",
        "login did not reach a post-login state",
        "post-login state",
    )
    if _contains(text, login_helper_gap_patterns) and not _contains(
        text,
        (
            "captcha",
            "\u9a8c\u8bc1\u7801",
            "mfa",
            "sms",
            "\u77ed\u4fe1",
            "\u4e8c\u6b21\u9a8c\u8bc1",
        ),
    ):
        return _result(
            category="helper_gap",
            confidence=0.86,
            summary="The shared login helper did not recognize the target site's real post-login state; Healer will repair and Runner will verify it automatically.",
            recommended_action="run_healer_once",
            recommended_owner="healer",
            healer_allowed=True,
            requires_codebase_change=False,
            reasons=[
                "The failure happened inside the reusable login capability, after Generator had already emitted login_with_fields.",
                "The platform should first use the failure snapshot to produce a complete repaired spec and rerun it; no tester-side helper edit is required.",
            ],
            evidence=_matching_evidence(text, login_helper_gap_patterns),
        )

    auth_environment_blocker_patterns = (
        "selected platform account is disabled",
        "selected platform account was not found",
        "selected platform environment was not found",
        "selected platform environment has no base url",
        "account password not fully configured",
        "password login is not fully configured",
        "account password could not be revealed",
        "stored account password is corrupt",
        "cannot be decrypted",
        "protectedsecretstorageerror",
        "workspace_secret_protection_key",
        "no platform http target is configured",
        "remote platform callbacks must use https",
        "remote agent mcp",
        "auth token",
        "bearer token",
        "credential is missing",
        "credentials are missing",
        "missing credential",
        "invalid credential",
        "invalid username",
        "invalid password",
    )
    if _contains(text, auth_environment_blocker_patterns):
        return _result(
            category="auth_environment_blocker",
            confidence=0.9,
            summary="The run is blocked by account, credential, platform target, or auth configuration state outside the generated spec.",
            recommended_action="fix_auth_configuration_then_rerun_auto",
            recommended_owner="stop",
            healer_allowed=False,
            should_rerun_planner=False,
            should_rerun_generator=False,
            is_environment_blocker=True,
            reasons=[
                "The failure evidence points to missing, invalid, disabled, or undecryptable runtime credentials or platform auth configuration.",
                "Planner, Generator, and Healer cannot repair server-side account configuration or corrupted protected values.",
            ],
            evidence=_matching_evidence(text, auth_environment_blocker_patterns),
        )

    postcondition_failure_types = _structured_postcondition_failure_types(result, text)
    if postcondition_failure_types:
        failure_type = postcondition_failure_types[0]
        return _result(
            category="postcondition_oracle_gap",
            confidence=0.99,
            summary=(
                "Runner reached an explicit business assertion, but its expected intermediate or final oracle did "
                "not match the active page. Generator must reconcile that assertion with current-page "
                "evidence and rerun the complete spec; Planner exploration is not restarted by this failure alone."
            ),
            recommended_action="regenerate_candidate_with_active_page_postcondition",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_planner=False,
            should_rerun_generator=True,
            requires_codebase_change=False,
            reasons=[
                f"Runner classified the concrete failing operation as {failure_type}.",
                "A failed assertion after reaching the active page is not evidence that credentials or the session failed.",
                "Recovery must preserve the business assertion, accept an evidence-proven downstream target as an alternative only when appropriate, and obtain a fresh Runner pass.",
            ],
            evidence=_matching_evidence(
                text,
                ("agent_runner_diagnostic:", '"failure_type"', "postcondition_failed", "expected page"),
            ),
        )

    auth_patterns = (
        "username/account field",
        "password field",
        "login did not",
        "login form",
        "please login",
        "sign in",
        "signin",
        "log in",
        "not authenticated",
        "unauthorized",
        "forbidden",
        "session expired",
        "storage state expired",
        "storage state invalid",
        "test_username",
        "test_password",
        "\u767b\u5f55\u5931\u8d25",
        "\u767b\u9646\u5931\u8d25",
        "\u8bf7\u767b\u5f55",
        "\u672a\u767b\u5f55",
        "\u4f1a\u8bdd\u8fc7\u671f",
        "\u8eab\u4efd\u8ba4\u8bc1",
    )
    if _contains(text, auth_patterns) or _contains_auth_http_status(text):
        return _result(
            category="auth_or_session",
            confidence=0.82,
            summary="The run is blocked at authentication or session state, and the generated login flow may still be repairable from Runner evidence.",
            recommended_action="refresh_planner_auth_evidence",
            recommended_owner="planner",
            healer_allowed=False,
            should_rerun_planner=True,
            should_rerun_generator=False,
            reasons=[
                "The failure evidence mentions login/session/captcha fields or authentication state, but it does not prove a server-side credential/configuration blocker.",
                "Planner owns the next decision by refreshing the login/session observation; Generator only compiles the refreshed plan before Runner.",
            ],
            evidence=_matching_evidence(text, auth_patterns),
        )

    action_outcome_patterns = (
        "expect(locator).tobevisible",
        "getbytext(/",
        "\u4fdd\u5b58\u6210\u529f",
        "\u5df2\u4fdd\u5b58",
        "\u5b58\u8349\u7a3f\u6210\u529f",
        "saved",
        "success",
    )
    if _contains(text, ("expect(locator).tobevisible", "to be visible")) and _contains(text, action_outcome_patterns):
        return _result(
            category="action_outcome_oracle_gap",
            confidence=0.84,
            summary="The run reached the requested save/submit action, but the generated assertion only looked for a transient or site-specific success message.",
            recommended_action="regenerate_candidate_with_action_evidence",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_generator=True,
            requires_codebase_change=False,
            reasons=[
                "The failure is after the action click and at a success-message assertion, not at navigation or authentication.",
                "Generator should select an evidence-backed completion oracle and return exactly one new candidate to Runner.",
            ],
            evidence=_matching_evidence(text, action_outcome_patterns),
        )

    click_timeout_patterns = (
        "locator.click",
        "timeout",
        "timed out",
        "exceeded",
    )
    if _contains(text, ("locator.click",)) and _contains(text, ("timeout", "timed out", "exceeded")):
        return _result(
            category="timing_or_page_state",
            confidence=0.76,
            summary=(
                "The generated scenario timed out while clicking a target. The helper stack is evidence, "
                "but the next automated repair should adjust the generated action or waits."
            ),
            recommended_action="run_healer_once_with_latest_click_evidence",
            recommended_owner="healer",
            healer_allowed=True,
            should_rerun_generator=False,
            reasons=[
                "Playwright timed out inside locator.click, which commonly means the generated action chose the wrong target kind or fired too early.",
                "A helper stack frame alone is not enough reason to stop automatic repair or ask test users for a codebase change.",
            ],
            evidence=_matching_evidence(text, click_timeout_patterns),
        )

    missing_visible_target_patterns = (
        "no visible candidate locator found",
        "could not find visible element",
        "locator resolved to 0 elements",
        "locator resolved to 0",
        "text not found on the current page",
        "waiting for getbytext",
        "waiting for getbyrole",
    )
    if _contains(text, missing_visible_target_patterns):
        return _result(
            category="planner_observation_gap",
            confidence=0.9,
            summary=(
                "The generated route targeted an element that is not present in the live page state. "
                "Planner must refresh the route observation; Generator only compiles the refreshed plan into the next Runner candidate."
            ),
            recommended_action="refresh_planner_observation",
            recommended_owner="planner",
            healer_allowed=False,
            should_rerun_planner=True,
            should_rerun_generator=False,
            reasons=[
                "The first failing action had no visible candidate, so increasing a timeout or replaying the same locator cannot make it valid.",
                "Planner Explorer must inspect the current UI and Generator must rebuild the Action DSL from that evidence.",
                "The compiled candidate returns directly to Runner and is re-triaged from its own latest evidence if it fails.",
            ],
            evidence=_matching_evidence(text, missing_visible_target_patterns),
        )

    helper_patterns = (
        "tests/helpers",
        "helpers\\",
        "helpers/",
        "clicktablerowaction",
        "clickmenuitem",
        "clicksidebaritem",
        "loginwithfields",
        "dismissobstructiveoverlays",
        "could not find visible element",
        "strict mode violation",
    )
    if _contains(text, helper_patterns):
        return _result(
            category="helper_gap",
            confidence=0.7,
            summary=(
                "The generated scenario reached a shared helper boundary. The platform will attempt an automatic "
                "generated-code repair before treating it as an internal capability gap."
            ),
            recommended_action="run_healer_once",
            recommended_owner="healer",
            healer_allowed=True,
            reasons=[
                "The stack or error text mentions shared helper behavior, but the failing generated step may still be repairable.",
                "Do not surface helper/DSL extension as a tester-facing recovery path before automatic repair has been tried.",
            ],
            evidence=_matching_evidence(text, helper_patterns),
        )

    dsl_patterns = (
        "unsupported action",
        "contenteditable",
        "rich text",
        "shadow",
        "datepicker",
        "file chooser",
        "download",
        "upload",
        "drag",
        "canvas",
    )
    if _contains(text, dsl_patterns):
        return _result(
            category="dsl_capability_gap",
            confidence=0.78,
            summary="The requested interaction is outside the current Action DSL capability and must be regenerated as a supported candidate or stopped.",
            recommended_action="regenerate_supported_action_dsl_candidate",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_generator=True,
            requires_codebase_change=False,
            reasons=[
                "The evidence mentions an interaction family that should be modeled as a reusable DSL action/helper.",
                "Generator receives the failure dossier and must either emit a supported complete candidate or return a bounded, diagnosable failure.",
            ],
            evidence=_matching_evidence(text, dsl_patterns),
        )

    planner_patterns = (
        "menu item",
        "sidebar",
        "portal",
        "table",
        "row action",
        "text not found",
        "locator resolved to 0",
        "expected locator",
        "to be visible",
        "waiting for getbytext",
        "waiting for locator",
    )
    if _contains(text, planner_patterns):
        return _result(
            category="planner_observation_gap",
            confidence=0.72,
            summary="The generated route likely does not match the real post-login UI state or page structure.",
            recommended_action="refresh_planner_observation",
            recommended_owner="planner",
            healer_allowed=False,
            should_rerun_planner=True,
            should_rerun_generator=False,
            reasons=[
                "The failure is about missing visible business UI, navigation, table, or route state.",
                "Planner Explorer should observe the actual page path; Generator then only compiles that refreshed plan into the next Runner candidate.",
            ],
            evidence=_matching_evidence(text, planner_patterns),
        )

    assertion_patterns = (
        "expect(",
        "tohaveurl",
        "tocontaintext",
        "tobevisible",
        "received string",
        "expected:",
        "actual:",
        "assertion",
    )
    if _contains(text, assertion_patterns):
        return _result(
            category="assertion_or_oracle_gap",
            confidence=0.68,
            summary=(
                "The run reached an assertion whose generated page-state oracle is incomplete or mismatched; "
                "the original expected business result remains immutable."
            ),
            recommended_action="regenerate_candidate_with_latest_oracle_evidence",
            recommended_owner="generator",
            healer_allowed=False,
            should_rerun_generator=True,
            reasons=[
                "Generator owns the emitted assertion and can select an evidence-backed multi-signal oracle without changing the approved plan.",
                "Generator must not change expected status, amount, API result, requested record, or requested business action.",
                "If stable target/action/network/refresh evidence repeatedly contradicts the immutable expectation, classify SUT_DEFECT instead of rewriting it.",
            ],
            evidence=_matching_evidence(text, assertion_patterns),
        )

    timeout_patterns = ("timeout", "timed out", "exceeded")
    if _contains(text, timeout_patterns):
        return _result(
            category="timing_or_page_state",
            confidence=0.62,
            summary="The failure looks like a timing or page-state synchronization issue.",
            recommended_action="run_healer_once",
            recommended_owner="healer",
            healer_allowed=True,
            reasons=[
                "Timeouts may be repairable with better waits, less brittle assertions, or corrected page switching.",
                "If the same timeout repeats, the next route should be Planner Explorer or helper/DSL extension.",
            ],
            evidence=_matching_evidence(text, timeout_patterns),
        )

    return _result(
        category="unknown",
        confidence=0.4,
        summary="The failure does not match a known automatic category yet.",
        recommended_action="run_healer_once",
        recommended_owner="healer",
        healer_allowed=True,
        reasons=[
            "No stronger deterministic triage rule matched.",
            "Allow one Healer attempt, then stop on repeated failure fingerprint.",
        ],
        evidence=_matching_evidence(lower, ("error", "failed", "timeout", "locator")),
    )
